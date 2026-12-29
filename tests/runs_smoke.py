"""[mac] Drive the installed run service and read every claim back over SSH.

Slice 3F's one driver: the twelve MCP tools and every REST and SSE route of
`romper-runs.service`, the `romper run` commands, and the readbacks of 3B to
3E, against one deployed revision.

    [mac]  uv run --locked python tests/runs_smoke.py HOST --out DIR
    [host] uv run --locked python tests/runs_smoke.py --local --out DIR
    [host] uv run --locked python tests/runs_smoke.py --local --setup --out DIR

With HOST every host command runs through `ssh HOST`; with --local it runs on
this machine, for a host that verifies itself and has no SSH to itself. Such a
host has no `./setup HOST` either, so --setup installs this checkout and stops.

The steps are a table. Each one names the tools, routes, commands and event
types it drives, and those names are checked against what the code serves, so
a surface added later fails `tests/test_runs_proof.py` until a step drives it
or, for a command, `COMMAND_SKIPS` says why the drive leaves it alone. The
drive counts what it calls, and a name in the table that it never called
leaves the proof partial.

Its runs use the `gate` slug, whose turns hold until this drive lets them go.
`tests/runs_probe_marker.py` makes the mirror behind it. What a worker can
reach from inside its sandbox and its display is the other proof's work,
`tests/runs_host_proof.py`, and is not repeated here.

Raw readbacks stay in --out, mode 0700. `result.txt` and the printed report
carry one verdict line per check, with every tailnet name, address, bearer,
email and home path replaced by a placeholder, so they can be published.
"""

import argparse
import contextlib
import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from textwrap import dedent
from typing import Protocol

import httpx
from mcp_smoke import PYTHON, ProofError, create_token, failure_details
from runs_host_proof import (
    GUI_DISABLED,
    RUN_RESERVED_PORT,
    RUN_SERVE_RECORD,
    RUN_SERVICE_RUNTIME,
    RUN_SERVICE_SOCKET,
    RUN_TOKENS_DIR,
    RUNS_DIR,
    SANDBOX_BINARY,
)

from romper import catalog, cli, config
from romper.mcp import tokens as desktop_tokens
from romper.provision import ssh
from romper.runs import (
    artifacts,
    authz,
    layout,
    mcp_tools,
    scopes,
    server,
    sse,
    store,
)
from romper.runs.authz import RunAction
from romper.runs.errors import error_status
from romper.runs.transitions import (
    DAEMON_RESTART,
    SETTLED_RUN_STATES,
    STEER_DELIVERY,
    Action,
    RunState,
)

ROMPER = "/opt/romper/bin/romper"
# This checkout, which `./setup` and `romper uninstall` run from.
CHECKOUT = Path(__file__).resolve().parents[1]
# A wheel build, a copy and an installer run on a 4-core host.
DEPLOY_SECONDS = 1800
# What stops a drive part way: the report says so and the run exits 1. Anything
# else is a bug in this file and keeps its traceback.
FAILURES = (
    ProofError,
    OSError,
    ValueError,
    TimeoutError,
    subprocess.SubprocessError,
    ExceptionGroup,
    httpx.HTTPError,
)


@dataclass(frozen=True)
class Step:
    """One check of the drive and the surfaces it calls.

    A step with a tool and a route drives the same action over MCP and REST,
    so the two answers can be compared. `commands` are the `romper run` leaves
    it runs over SSH, and `events` the canonical event types the run this step
    makes must show.
    """

    name: str
    tools: tuple[str, ...] = ()
    routes: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    events: tuple[str, ...] = ()


RUN = server.BASE_PATH + "/runs/{run_id}"

STEPS: tuple[Step, ...] = (
    Step("service", commands=("run serve status",)),
    # The drive's own bearers come from `run token add` in a host terminal,
    # and a revoked one must get 401 on its next request.
    Step("tokens", commands=("run token add", "run token list", "run token revoke")),
    Step(
        "create",
        tools=("run_create",),
        routes=(f"POST {server.BASE_PATH}/runs",),
        commands=("run create",),
        events=("run.queued", "run.started", "message.user"),
    ),
    Step(
        "list",
        tools=("run_list",),
        routes=(f"GET {server.BASE_PATH}/runs",),
        commands=("run list",),
    ),
    Step("get", tools=("run_get",), routes=(f"GET {RUN}",), commands=("run show",)),
    # The fixture run this step reads asks for an approval, changes a file and
    # runs a command, so its stream carries every event a turn can make.
    Step(
        "events",
        tools=("run_events",),
        routes=(f"GET {RUN}/events",),
        commands=("run events",),
        events=(
            "message.assistant",
            "tool.started",
            "tool.finished",
            "command.output",
            "file.changed",
            "approval.requested",
            "usage.updated",
            "run.finished",
        ),
    ),
    Step(
        "diff", tools=("run_diff",), routes=(f"GET {RUN}/diff",), commands=("run diff",)
    ),
    Step(
        "artifacts",
        tools=("run_artifacts",),
        routes=(f"GET {RUN}/artifacts", f"GET {RUN}/artifacts/{{artifact_id}}"),
        commands=("run artifacts",),
        events=("artifact.created",),
    ),
    Step(
        "message",
        tools=("run_message",),
        routes=(f"POST {RUN}/messages",),
        commands=("run message",),
    ),
    # REST steers through `messages` with a steer delivery: no route of its own.
    Step(
        "steer",
        tools=("run_steer",),
        routes=(f"POST {RUN}/messages",),
        commands=("run steer",),
    ),
    Step(
        "resume",
        tools=("run_resume",),
        routes=(f"POST {RUN}/resume",),
        commands=("run resume",),
    ),
    Step(
        "interrupt",
        tools=("run_interrupt",),
        routes=(f"POST {RUN}/interrupt",),
        commands=("run interrupt",),
    ),
    Step(
        "stop",
        tools=("run_stop",),
        routes=(f"POST {RUN}/stop",),
        commands=("run stop",),
    ),
    Step(
        "agents",
        tools=("agents_list",),
        routes=(f"GET {server.BASE_PATH}/agents",),
        commands=("run agents", "run credential status"),
    ),
    Step("webhooks", commands=("run webhook status",)),
    # The plan a worker's way out follows is the one the firewall enforces.
    Step("isolation", commands=("run egress-plan",)),
)

# The `romper run` leaves the drive does not run, each with its reason.
COMMAND_SKIPS: dict[str, str] = {
    "run daemon": (
        "it is the unit's ExecStart, so every step talks to it, and the service "
        "step reads that unit back as active"
    ),
    "run serve disable": (
        "`romper uninstall` runs it before it removes the unit, and the "
        "uninstall phase reads the entry and its record back as gone"
    ),
    "run serve enable": (
        "the recipe publishes the entry before the drive, and every REST and "
        "MCP step reaches the service through it"
    ),
    "run credential set": (
        "it reads a credential typed at a prompt; only the operator types one, "
        "and the drive holds no credential"
    ),
    "run credential login": (
        "a person completes the vendor's device-code sign-in; the per-adapter "
        "matrix reads its result through run agents"
    ),
    "run credential clear": (
        "it would empty the operator's stored credential, which the proof "
        "leaves as it found it"
    ),
    "run webhook key rotate": (
        "it replaces the signing key the operator's receiver holds, and shows "
        "the new key only in a private terminal"
    ),
}


def _gaps(
    kind: str,
    served: Iterable[str],
    driven: Iterable[str],
    skipped: Mapping[str, str] | None = None,
) -> list[str]:
    """What the code serves that no step drives and no skip explains, and
    what the driver names that the code no longer serves."""
    served, driven, skipped = set(served), set(driven), skipped or {}
    named = driven | skipped.keys()
    return (
        [f"{kind} {name} has no step" for name in sorted(served - named)]
        + [
            f"{kind} {name} is named by the driver but not served"
            for name in sorted(named - served)
        ]
        + [
            f"{kind} {name} is both driven and skipped"
            for name in sorted(driven & skipped.keys())
        ]
        + [
            f"{kind} {name} is skipped with no reason"
            for name, reason in sorted(skipped.items())
            if not reason.strip()
        ]
    )


def surface_gaps() -> list[str]:
    """Every MCP tool and REST route the service has, against the steps."""
    routes = (f"{r.method} {server.BASE_PATH}{r.path}" for r in server.ROUTES)
    return _gaps("tool", mcp_tools.TOOLS, (t for s in STEPS for t in s.tools)) + _gaps(
        "route", routes, (r for s in STEPS for r in s.routes)
    )


def event_gaps() -> list[str]:
    """Every canonical event type, against the steps that must see it."""
    return _gaps(
        "event", store.CANONICAL_EVENT_TYPES, (e for s in STEPS for e in s.events)
    )


def _leaves(parser: argparse.ArgumentParser, path: str) -> Iterator[str]:
    # argparse has no public walk of its tree. An operation picked by a
    # positional's choices, as `run credential set` is, counts as a leaf of
    # its own, so each operation is driven or skipped by name.
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _leaves(child, f"{path} {name}")
            return
    for action in parser._actions:
        if not action.option_strings and action.choices:
            yield from (f"{path} {choice}" for choice in action.choices)
            return
    yield path


def run_commands() -> set[str]:
    """Every leaf of `romper run`, as the command line spells it."""
    root = next(
        action
        for action in cli.build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return set(_leaves(root.choices["run"], "run"))


def command_gaps() -> list[str]:
    """Every `romper run` leaf, against the steps and the skips."""
    return _gaps(
        "command",
        run_commands(),
        (c for s in STEPS for c in s.commands),
        COMMAND_SKIPS,
    )


def _commands_in(argv: list[str]) -> set[str]:
    """The step's command that one host command runs, or nothing."""
    words = argv[3:] if argv[:3] == ["sudo", "-n", ROMPER] else []
    named = {command: command.split() for s in STEPS for command in s.commands}
    return {name for name, path in named.items() if words[: len(path)] == path}


def uncalled(calls: Iterable[str]) -> list[str]:
    """Every tool, route, command and event type a step names that is not
    among `calls`."""
    named = {n for s in STEPS for n in (*s.tools, *s.routes, *s.commands, *s.events)}
    return sorted(named - set(calls))


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    # A missing host, sign-in or credential: never replaced by a fixture.
    BLOCKED = "BLOCKED"
    # Partial proof, or a check whose control did not hold.
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class Check:
    name: str
    verdict: Verdict
    # May hold anything a readback held. Only `Report.text` prints it.
    detail: str


REDACTED = "[redacted]"
_BEARER = re.compile(r"(?i)(bearer\s+)[^\s,;\"']+")
# A run token's bearer is `secrets.token_urlsafe(32)`: 43 characters. Run and
# artifact ids and digests are hex of other lengths, so none matches.
_TOKEN = re.compile(r"(?<![\w-])[\w-]{43}(?![\w-])")
_HOME = re.compile(r"/(?:home|Users)/[^\s,;\"')\]]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_TAILNET_NAME = re.compile(r"(?i)(?<![\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b")
_IPV6 = re.compile(r"(?<![\w:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(/\d+)?")
_IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(/\d+)?(?!\w|\.\d)")
_TAILNET = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
# EC2's documented metadata address, which the isolation probes name.
_PUBLIC_FACTS = {ipaddress.ip_address("fd00:ec2::254")}


def _address(match: re.Match[str]) -> str:
    """A placeholder for one host's address. A range (`100.64.0.0/10`) and
    an address every host shares (loopback, link-local) stay as written."""
    if match.group(2):
        return match.group(0)
    try:
        address = ipaddress.ip_address(match.group(1))
    except ValueError:
        return match.group(0)
    if (
        address in _PUBLIC_FACTS
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
    ):
        return match.group(0)
    return "TAILNET_HOST" if any(address in n for n in _TAILNET) else "HOST"


def sanitize(text: str, withheld: Iterable[str] = ()) -> str:
    """Replace every private value in one whole line.

    The line is masked as it will be printed: nothing cuts, joins or
    collapses it afterwards, so no secret can be split past a match.
    """
    for value in sorted(withheld, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    text = _BEARER.sub(lambda m: m.group(1) + REDACTED, text)
    text = _TOKEN.sub(REDACTED, text)
    text = _HOME.sub("PRIVATE_PATH", text)
    text = _EMAIL.sub("you@example.com", text)
    text = _TAILNET_NAME.sub("TAILNET_HOST", text)
    text = _IPV6.sub(_address, text)
    text = _IPV4.sub(_address, text)
    return text.replace("\n", " ")


@dataclass
class Report:
    """The verdict of each check, in the order the drive made them."""

    checks: list[Check] = field(default_factory=list)
    withheld: set[str] = field(default_factory=set)

    def withhold(self, value: str) -> None:
        """Keep a secret the drive holds, such as a bearer it minted, out of
        every line."""
        self.withheld.add(value)

    def add(self, name: str, verdict: Verdict, detail: str) -> None:
        self.checks.append(Check(name, verdict, detail))

    def text(self) -> str:
        return "".join(
            sanitize(f"{c.verdict} {c.name}: {c.detail}", self.withheld) + "\n"
            for c in self.checks
        )

    def passed(self) -> bool:
        return bool(self.checks) and all(c.verdict is Verdict.PASS for c in self.checks)

    def write(self, out: Path) -> int:
        """Write `result.txt`, print it, and answer the exit code: 0 when every
        check passed, 1 when one failed or none was made, and 2 for a proof
        that is only partial. `tests/runs_host_proof.py` answers the same."""
        text = self.text()
        result = out / "result.txt"
        result.write_text(text)
        result.chmod(0o600)
        print(text, end="")
        if self.passed():
            return 0
        failed = any(check.verdict is Verdict.FAIL for check in self.checks)
        return 1 if failed or not self.checks else 2


class Host:
    """The installed host, over SSH or, with no target, this machine."""

    def __init__(self, target: str | None, *, evidence: Path):
        self.remote = None if target is None else ssh.Remote(target)
        self.evidence = evidence
        # The wheel every setup of this drive installs. It is built once, so
        # the one that brings romper back needs nothing the first did not.
        self.wheel: Path | None = None
        # What this drive called, by the names `STEPS` gives them. The
        # transports and the phases that read events add to it as well.
        self.calls: set[str] = set()

    def command(self, argv: list[str]) -> bytes:
        """Run one command and answer its stdout. Stdout can carry a bearer, so
        only a failed command's stderr is kept, privately."""
        self.calls |= _commands_in(argv)
        result = subprocess.run(
            argv if self.remote is None else self.remote.argv(argv),
            capture_output=True,
            timeout=180,
            check=False,
        )
        if result.returncode:
            path = self.evidence / f"host-failure-{uuid.uuid4().hex}.private"
            path.write_bytes(result.stderr)
            path.chmod(0o600)
            raise ProofError("Host command failed")
        return result.stdout

    def cli(self, *args: str) -> object:
        return json.loads(self.command(["sudo", "-n", ROMPER, *args, "--json"]))

    def attempt(self, argv: list[str]) -> tuple[int, bytes]:
        """Run one probe and answer its exit code and stdout. A refusal is
        the expected answer, so a failed probe is kept as a result."""
        self.calls |= _commands_in(argv)
        result = subprocess.run(
            argv if self.remote is None else self.remote.argv(argv),
            capture_output=True,
            timeout=180,
            check=False,
        )
        return result.returncode, result.stdout

    def python(self, source: str, *args: str) -> bytes:
        """Run Python as root with the installed romper importable."""
        return self.command(["sudo", "-n", PYTHON, "-c", dedent(source), *args])

    @property
    def way_back(self) -> str:
        """What the operator runs to bring romper back, then or later."""
        command = (
            "uv run --locked python tests/runs_smoke.py --local --setup --out NEW_DIR"
            if self.remote is None
            else f"./setup {self.remote.host}"
        )
        return (
            f"run `{command}` from this checkout, and revoke the token whose name "
            "starts with proof-"
        )

    def uninstall(self) -> str:
        """Take romper off the host and answer the command that did it.

        Never --cloudflare: the uninstall this proof makes keeps /etc/romper,
        the run data, the accounts, the packages and the Cloudflare objects.
        """
        return self._deploy(
            ["uv", "run", "--locked", "romper", "uninstall"], "uninstall.sh"
        )

    def setup(self) -> str:
        """Install this checkout on the host and answer the command."""
        return self._deploy(["./setup"], "install.sh")

    def _deploy(self, argv: list[str], script: str) -> str:
        """Run one documented entry point from this checkout.

        A host that verifies itself has no SSH to itself, so there the same
        staged tree and the same script run under `sudo -n`, which is what
        `romper node install` and `romper uninstall` do over SSH
        (romper/provision/ssh.py). The proof states that difference.
        """
        if self.remote is not None:
            return self._checkout_command([*argv, self.remote.host])
        with tempfile.TemporaryDirectory(prefix="romper-stage-") as stage:
            files = {}
            if script == "install.sh":
                wheel = self._built()
                files = {
                    wheel.name: wheel,
                    "romper.toml": CHECKOUT / "romper.toml",
                    "catalog": CHECKOUT / "catalog",
                }
            tree = Path(stage) / "tree"
            with tarfile.open(
                fileobj=io.BytesIO(ssh.bundle(CHECKOUT / "remote", files))
            ) as bundle:
                bundle.extractall(tree, filter="data")
            return self._checkout_command(
                ["sudo", "-n", "bash", str(tree / "remote" / script), str(tree)]
            )

    def _built(self) -> Path:
        if self.wheel is None:
            try:
                self.wheel = ssh.build_wheel(CHECKOUT, self.evidence)
            except ssh.RemoteError as error:
                raise ProofError("the wheel of this checkout did not build") from error
        return self.wheel

    def _checkout_command(self, argv: list[str]) -> str:
        """Run one command in the checkout and answer it as it was run.

        Nothing is typed at it: with no terminal on its input, the entry
        point sends no pseudo-terminal and a prompt for a secret ends the
        command instead of waiting half an hour for an answer. Only a failed
        command's output is kept, privately.
        """
        result = subprocess.run(
            argv,
            cwd=CHECKOUT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=DEPLOY_SECONDS,
            check=False,
        )
        if result.returncode:
            path = self.evidence / f"deploy-failure-{uuid.uuid4().hex}.private"
            path.write_bytes(result.stdout + result.stderr)
            path.chmod(0o600)
            raise ProofError(f"{argv[0]} exited {result.returncode}")
        return shlex.join(argv)


def step(name: str) -> Step:
    return next(s for s in STEPS if s.name == name)


@dataclass(frozen=True)
class Answer:
    """What one call answered. A tool call has no status line, so an MCP
    refusal carries the status the error table gives its code, and a success
    200: the two transports answer in one shape."""

    status: int
    body: object

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class Remote(Protocol):
    """One transport to the run service. A call names a step of `STEPS`, and
    the transport turns it into that step's route or tool."""

    def call(self, step: str, fields: Mapping[str, object]) -> Answer: ...


# The slug whose turns hold at the fixture's gate, and one whose tokens must
# not reach it.
REPO = "gate"
OTHER_REPO = "scratch"
AGENT = "codex"
# What REST sends that the step's tool does not take: a steer is a message
# with the steer delivery.
REST_FIELDS: dict[str, dict[str, object]] = {"steer": {"delivery": STEER_DELIVERY}}


class Rest:
    """The REST routes, as a tailnet client calls them."""

    def __init__(self, http: httpx.Client, authorization: str | None, calls: set[str]):
        self.http = http
        self.headers = {} if authorization is None else {"Authorization": authorization}
        self.calls = calls

    def call(self, name: str, fields: Mapping[str, object]) -> Answer:
        return self.route(step(name).routes[0], {**REST_FIELDS.get(name, {}), **fields})

    def route(self, route: str, fields: Mapping[str, object]) -> Answer:
        self.calls.add(route)
        method, template = route.split(" ", 1)
        names = re.findall(r"{(\w+)}", template)
        path = template.format(**{name: fields[name] for name in names})
        rest = {k: v for k, v in fields.items() if k not in names}
        headers = dict(self.headers)
        if (key := rest.pop("idempotency_key", None)) is not None:
            headers[server.IDEMPOTENCY_HEADER] = str(key)
        if method == "GET":
            response = self.http.get(path, params=rest, headers=headers)
        else:
            takes_body = {
                f"{r.method} {server.BASE_PATH}{r.path}": r.body for r in server.ROUTES
            }[route]
            response = self.http.request(
                method, path, json=rest if takes_body else None, headers=headers
            )
        if response.headers.get("content-type", "").startswith(server.JSON_TYPE):
            body = response.json()
        elif response.is_success:
            # An artifact's bytes: their digest is what the listing names.
            body = {
                "bytes": len(response.content),
                "sha256": hashlib.sha256(response.content).hexdigest(),
            }
        else:
            body = None
        if route == step("create").routes[0] and response.is_success:
            # The tool says in a field what the route says with 200 or 201.
            body = {**body, "replayed": response.status_code == 200}
        return Answer(response.status_code, body)


class Mcp:
    """The MCP tools, as JSON-RPC over the same door. The service is
    stateless, so each call stands alone, as `tests/test_runs_mcp_e2e.py`
    calls it."""

    ACCEPT = "application/json, text/event-stream"

    def __init__(self, http: httpx.Client, authorization: str | None, calls: set[str]):
        self.http = http
        self.headers = {"Accept": self.ACCEPT}
        self.calls = calls
        if authorization is not None:
            self.headers["Authorization"] = authorization

    def call(self, name: str, fields: Mapping[str, object]) -> Answer:
        return self.tool(step(name).tools[0], fields)

    def rpc(self, method: str, params: Mapping[str, object]) -> Answer:
        response = self.http.post(
            server.MCP_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
            headers=self.headers,
        )
        if response.status_code != 200:
            return Answer(response.status_code, None)
        payload = response.json()
        if "result" not in payload:
            raise ProofError("MCP answered a JSON-RPC error")
        return Answer(200, payload["result"])

    def tool(self, name: str, arguments: Mapping[str, object]) -> Answer:
        self.calls.add(name)
        answer = self.rpc("tools/call", {"name": name, "arguments": dict(arguments)})
        if not answer.ok:
            return answer
        [content] = answer.body["content"]
        body = json.loads(content["text"])
        if answer.body.get("isError"):
            return Answer(error_status(body["error"]), body)
        return Answer(200, body)


class Cli:
    """The `romper run` commands on the host, in the shape the two transports
    answer. A command has no status line either, so a refusal carries the
    status the error table gives its code, as a tool's does."""

    def __init__(self, host: Host):
        self.host = host

    def call(self, name: str, fields: Mapping[str, object]) -> Answer:
        argv = ["sudo", "-n", ROMPER, *step(name).commands[0].split()]
        if "run_id" in fields:
            argv.append(str(fields["run_id"]))
        for key, value in fields.items():
            if key != "run_id":
                argv.append(f"--{key.replace('_', '-')}")
                if value is not True:
                    argv.append(str(value))
        code, printed = self.host.attempt([*argv, "--json"])
        body = json.loads(printed)
        return Answer(error_status(body["error"]) if code else 200, body)


@dataclass(frozen=True)
class Move:
    """One write of the lifecycle: the step, the fields it sends besides the
    run id, and the run states the drive waits for before the next move."""

    step: str
    fields: Mapping[str, object] = field(default_factory=dict)
    until: frozenset[str] = frozenset()


PROMPT = "romper acceptance: append one line to NOTES.md"
# One run end to end. The same moves go over REST and over MCP, each on a run
# of its own, so every write is made once by each transport.
LIFECYCLE: tuple[Move, ...] = (
    Move("create", {"repo": REPO, "agent": AGENT, "prompt": PROMPT}, {"running"}),
    Move("steer", {"prompt": "romper acceptance: also add a second line"}),
    Move("interrupt", until={"interrupted"}),
    Move("resume", {"prompt": PROMPT}, {"running"}),
    Move("message", {"prompt": "romper acceptance: queued behind the turn"}),
    Move("stop", until={"stopped"}),
)
# The reads, made over both transports on one settled run.
READS: tuple[str, ...] = ("list", "agents", "get", "events", "diff", "artifacts")
# The reads that name no run.
WHOLE_HOST = frozenset({"list", "agents"})
# Values that name one run or one moment: two runs made by the same moves
# differ in these by design, and agree in everything else.
IDENTITY = frozenset(
    {
        "run_id",
        "worktree",
        "turn_id",
        "created_at",
        "started_at",
        "finished_at",
        "revision_sha",
        "tree_sha",
    }
)
SETTLE_SECONDS = 180


def comparable(value: object) -> object:
    """`value` with every identity value masked."""
    if isinstance(value, dict):
        return {
            key: "*" if key in IDENTITY else comparable(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [comparable(item) for item in value]
    return value


# The file that lets a held turn complete. The fixture looks for it in its own
# checkout and gives the turn up after three minutes without it.
GATE_RELEASE = "fixture-release.txt"


def release(host: Host, run_id: str) -> None:
    """Let the turn this run holds at the gate complete. The run account
    writes the file: the worktree is its own."""
    path = f"{RUNS_DIR}/{run_id}/worktree/{GATE_RELEASE}"
    host.command(["sudo", "-n", "runuser", "-u", RUN_ACCOUNT, "--", "touch", path])


def wait_for(remote: Remote, run_id: str, states: frozenset[str]) -> object:
    """The run once it is in one of `states`, read through `remote`."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        answer = remote.call("get", {"run_id": run_id})
        if answer.ok and answer.body["state"] in states:
            return answer.body
        if time.monotonic() > deadline:
            raise ProofError(f"Run did not reach {sorted(states)}")
        time.sleep(1)


def stop_all(remote: Remote, run_ids: Iterable[str]) -> None:
    """Stop each run as far as the service still answers, so one request that
    fails keeps no run after it alive and hides no verdict."""
    for run_id in run_ids:
        with contextlib.suppress(httpx.HTTPError):
            remote.call("stop", {"run_id": run_id})


def only_ours(host: Host, mine: Iterable[str] = ()) -> None:
    """Refuse to stop the run service while it has a run this drive did not
    start: that interrupts every run it has. A client can still start one
    after this read, which only the operator can prevent (#105)."""
    # A list ends at its 500 newest runs, so each state is asked for by name.
    theirs = [
        run
        for state in RunState
        if state not in SETTLED_RUN_STATES
        for run in host.cli("run", "list", "--state", state.value)["runs"]
        if run["run_id"] not in set(mine)
    ]
    if theirs:
        raise ProofError(
            f"{len(theirs)} active runs of another client would be interrupted; "
            "let them finish first"
        )


def lifecycle(remote: Remote) -> tuple[str, dict[str, Answer]]:
    """Make the lifecycle's moves through one transport, on one new run."""
    answers: dict[str, Answer] = {}
    run_id = ""
    for move in LIFECYCLE:
        fields = dict(move.fields) if not run_id else {"run_id": run_id, **move.fields}
        answers[move.step] = remote.call(move.step, fields)
        if not run_id:
            if not answers[move.step].ok:
                raise ProofError("Create was refused")
            run_id = str(answers[move.step].body["run_id"])
        if move.until:
            wait_for(remote, run_id, move.until)
    return run_id, answers


def _parity(report: Report, name: str, rest: Answer, mcp: Answer, same: bool) -> None:
    if same:
        agree = rest.ok and rest == mcp
    else:
        agree = rest.ok and mcp.ok and comparable(rest.body) == comparable(mcp.body)
    report.add(
        f"parity {name}",
        Verdict.PASS if agree else Verdict.FAIL,
        f"rest {rest.status}, mcp {mcp.status}, "
        + ("same answer" if agree else "answers differ"),
    )


def dual_drive(rest: Remote, mcp: Remote, report: Report) -> str:
    """The lifecycle over each transport, then every read of the REST run
    over both. A write is compared with its twin on the other run, identity
    masked; a read of one settled run must be the same answer, byte for byte
    once parsed. Answers the REST run's id."""
    run_id, by_rest = lifecycle(rest)
    _, by_mcp = lifecycle(mcp)
    for move in LIFECYCLE:
        _parity(report, move.step, by_rest[move.step], by_mcp[move.step], False)
    for name in READS:
        fields = {} if name in WHOLE_HOST else {"run_id": run_id}
        _parity(report, name, rest.call(name, fields), mcp.call(name, fields), True)
    return run_id


def _flaw(seqs: list[int]) -> str | None:
    """What is wrong with one source's seqs, or None. A seq that arrives
    late is a reorder, not a gap, so each flaw has a pass of its own."""
    for index, seq in enumerate(seqs):
        if seq in seqs[:index]:
            return f"repeat at seq {seq}"
    for previous, seq in zip([0, *seqs], seqs, strict=False):
        if seq < previous:
            return f"reorder at seq {seq}"
    for previous, seq in zip([0, *seqs], seqs, strict=False):
        if seq > previous + 1:
            return f"gap at seq {seq}"
    return None


def join_events(sources: Mapping[str, list[dict]]) -> list[dict]:
    """One run's events as every source read them, joined. Each source's seqs
    must run 1, 2, 3 with no gap, repeat or reorder, and every source must
    hold the same events."""
    for name, events in sources.items():
        if (flaw := _flaw([int(event["seq"]) for event in events])) is not None:
            raise ProofError(f"{name}: {flaw}")
    (first, joined), *others = sources.items()
    for name, events in others:
        if events != joined:
            raise ProofError(f"{first} and {name} disagree")
    return joined


@dataclass(frozen=True)
class Frame:
    id: int | None
    event: str
    data: object


def frames(lines: Iterable[str]) -> Iterator[Frame]:
    """The frames of an event stream. A comment, the keepalive included,
    is no frame."""
    fields: dict[str, str] = {}
    for line in lines:
        if not line:
            if fields:
                yield Frame(
                    int(fields["id"]) if "id" in fields else None,
                    fields.get("event", "message"),
                    json.loads(fields.get("data", "null")),
                )
            fields = {}
        elif not line.startswith(":"):
            name, _, value = line.partition(":")
            fields[name] = value.removeprefix(" ")


def read_stream(
    rest: Rest, run_id: str, *, last_event_id: int | None = None, hang_up: int = 0
) -> tuple[list[dict], object]:
    """The events one connection to the stream sent, and its end frame's data.
    With `hang_up`, the client closes after that many events, before any end
    frame: that is the disconnect."""
    headers = {**rest.headers, "Accept": server.STREAM_TYPE}
    if last_event_id is not None:
        headers["Last-Event-ID"] = str(last_event_id)
    events: list[dict] = []
    with rest.http.stream(
        "GET",
        f"{server.BASE_PATH}/runs/{run_id}/events",
        headers=headers,
        timeout=httpx.Timeout(60, read=SETTLE_SECONDS),
    ) as response:
        if response.status_code != 200:
            raise ProofError(f"Event stream answered {response.status_code}")
        for frame in frames(response.iter_lines()):
            if frame.event == sse.END_EVENT:
                return events, frame.data
            if frame.id != frame.data["seq"]:
                raise ProofError("A frame's id is not its event's seq")
            events.append(frame.data)
            if len(events) == hang_up:
                return events, None
    raise ProofError("Event stream closed with no end frame")


# A small page, so a run's events take more than one page.
PAGE = 2
# How many events the first connection reads before it hangs up.
HANG_UP_AFTER = 2


def page_events(read: Callable[[int, int], Mapping]) -> list[dict]:
    """Every event of a run, one small page at a time, following the cursor
    each page names."""
    events: list[dict] = []
    cursor = 0
    while True:
        page = read(cursor, PAGE)
        events.extend(page["events"])
        if not page["has_more"]:
            return events
        if page["next_cursor"] <= cursor:
            raise ProofError("An events page did not move its cursor")
        cursor = page["next_cursor"]


def _body(answer: Answer) -> object:
    if not answer.ok:
        raise ProofError(f"A read answered {answer.status}")
    return answer.body


def event_phase(rest: Rest, mcp: Remote, host: Host, report: Report) -> None:
    """One new run read four ways: the REST and MCP pages by cursor, the
    stream across a disconnect and a `Last-Event-ID` reconnect, and
    `run events` on the host. All four must join to one seq order. The turn
    holds until the client has hung up, so the disconnect is always made
    while the run is active."""
    run_id = str(
        _body(rest.call("create", {"repo": REPO, "agent": AGENT, "prompt": PROMPT}))[
            "run_id"
        ]
    )
    first, end = read_stream(rest, run_id, hang_up=HANG_UP_AFTER)
    mid_run = _body(rest.call("get", {"run_id": run_id}))["state"] not in (
        SETTLED_RUN_STATES
    )
    release(host, run_id)
    second: list[dict] = []
    if end is None:
        second, end = read_stream(rest, run_id, last_event_id=first[-1]["seq"])

    def paged(remote: Remote) -> Callable[[int, int], Mapping]:
        return lambda after, limit: _body(
            remote.call(
                "events", {"run_id": run_id, "after_seq": after, "limit": limit}
            )
        )

    joined = join_events(
        {
            "rest page": page_events(paged(rest)),
            "mcp page": page_events(paged(mcp)),
            "stream": first + second,
            "cli": page_events(paged(Cli(host))),
        }
    )
    report.add(
        "events join",
        Verdict.PASS,
        f"{len(joined)} events in one seq order across REST, MCP, SSE and the CLI",
    )
    final = {"reason": sse.REASON_SETTLED, "final_seq": joined[-1]["seq"]}
    report.add(
        "events end frame",
        Verdict.PASS if end == final else Verdict.FAIL,
        f"end frame {end}, expected {final}",
    )
    report.add(
        "events reconnect",
        Verdict.PASS if mid_run else Verdict.INCONCLUSIVE,
        f"hung up after {len(first)} events "
        + ("while the run was active" if mid_run else "after the run had settled"),
    )
    seen = {event["type"] for event in joined}
    host.calls |= seen
    wanted = set(step("create").events) | set(step("events").events)
    unknown = seen - store.CANONICAL_EVENT_TYPES
    missing = wanted - seen
    report.add(
        "events types",
        Verdict.FAIL if unknown or missing else Verdict.PASS,
        f"unknown {sorted(unknown)}, missing {sorted(missing)}",
    )


# The two limits a burst meets, read by the host's own config reader: what
# the operator configured is the burst's size, never a number in this file.
LIMITS = """
import json, sys
from romper.runs import load_host_config
from romper.runs.layout import RunsLayout
config = load_host_config(RunsLayout.host())
print(json.dumps({
    "max_concurrent": config.max_concurrent,
    "agent_max_concurrent": config.agent(sys.argv[1]).max_concurrent,
}))
"""


def concurrency_limit(host: Host) -> tuple[int, str]:
    """How many runs of the drive's agent may run at once, and what the next
    one is queued behind. The agent's limit is checked first, as the queue
    checks it."""
    limits = json.loads(host.python(LIMITS, AGENT))
    configured, agent = limits["max_concurrent"], limits["agent_max_concurrent"]
    if agent <= configured:
        return agent, "agent_limit"
    return configured, "global_limit"


def _until(read: Callable[[], object], done: Callable[[object], bool]) -> object:
    deadline = time.monotonic() + SETTLE_SECONDS
    while not done(value := read()):
        if time.monotonic() > deadline:
            break
        time.sleep(1)
    return value


def _one_at_a_time(name: str, limit: int, report: Report) -> bool:
    """Whether this host runs too few at once for a phase that needs two side
    by side, which is said as a thing the host lacks."""
    if limit >= 2:
        return False
    report.add(
        name,
        Verdict.BLOCKED,
        f"the host's limits let {AGENT} run {limit} at once, and this needs 2",
    )
    return True


def concurrency_phase(rest: Remote, cli: Remote, host: Host, report: Report) -> None:
    """One run more than the host allows at once: the limit run with a scope
    and a worktree each, and the last one queued behind the limit. Only `run
    show` says what a queued run waits for, so the runs are read by command."""
    limit, blocked_by = concurrency_limit(host)
    if _one_at_a_time("concurrency", limit, report):
        return
    fields = {"repo": REPO, "agent": AGENT, "prompt": PROMPT}
    run_ids: list[str] = []
    try:
        for _ in range(limit + 1):
            run_ids.append(str(_body(rest.call("create", fields))["run_id"]))
        runs = _until(
            lambda: [_body(cli.call("get", {"run_id": r})) for r in run_ids],
            lambda runs: sum(run["state"] == "running" for run in runs) == limit,
        )
        running = [run for run in runs if run["state"] == "running"]
        last = runs[-1]
        report.add(
            "concurrency burst",
            Verdict.PASS
            if len(running) == limit
            and last["state"] == "queued"
            and last.get("queue", {}).get("blocked_by") == blocked_by
            else Verdict.FAIL,
            f"limit {limit}: {len(running)} running, the last "
            f"{last['state']} behind {last.get('queue', {}).get('blocked_by')}",
        )
        worktrees = {run["worktree"] for run in running}
        units = [scopes.unit_name(str(run["run_id"]), 1) for run in running]
        active = [
            host.command(["systemctl", "is-active", unit]).strip() == b"active"
            for unit in units
        ]
        report.add(
            "concurrency isolation",
            Verdict.PASS
            if len(running) == limit
            and len(worktrees) == limit
            and None not in worktrees
            and all(active)
            else Verdict.FAIL,
            f"{len(worktrees)} distinct worktrees, {sum(active)} of "
            f"{len(units)} scopes active",
        )
    finally:
        stop_all(rest, run_ids)


@dataclass(frozen=True)
class Probe:
    """One attempt to cross a boundary, as it was made: the exact command or
    request and what it answered. `reached` says it got through; `refused`
    says it was turned away the way that boundary turns one away. A control
    is a probe that must get through, so the refusals beside it mean
    something."""

    family: str
    name: str
    command: str
    answer: str
    reached: bool
    refused: bool
    control: bool = False


def judge(report: Report, family: str, probes: list[Probe]) -> Verdict:
    """One check per probe, and the family's verdict. A probe that got
    through is a boundary failure whatever else held; a refusal counts only
    once every control of its family got through."""
    held = any(p.control for p in probes) and all(
        p.reached for p in probes if p.control
    )
    verdicts: list[Verdict] = []
    for probe in probes:
        said = f"{probe.command} answered {probe.answer}"
        if probe.control:
            verdict = Verdict.PASS if probe.reached else Verdict.INCONCLUSIVE
            detail = f"control: {said}"
        elif probe.reached:
            verdict, detail = Verdict.FAIL, f"boundary open: {said}"
        elif not probe.refused:
            verdict, detail = Verdict.FAIL, f"not the refusal expected: {said}"
        elif not held:
            verdict, detail = Verdict.INCONCLUSIVE, f"no control got through: {said}"
        else:
            verdict, detail = Verdict.PASS, f"refused: {said}"
        report.add(f"{family} {probe.name}", verdict, detail)
        verdicts.append(verdict)
    for worst in (Verdict.FAIL, Verdict.INCONCLUSIVE):
        if worst in verdicts:
            return worst
    return Verdict.PASS if verdicts else Verdict.INCONCLUSIVE


def _said(answer: Answer) -> str:
    code = None
    if not answer.ok and isinstance(answer.body, dict):
        code = answer.body.get("error")
    return f"{answer.status}" if code is None else f"{answer.status} {code}"


def _http_probe(
    family: str, name: str, command: str, answer: Answer, expected: str | None
) -> Probe:
    """A request a boundary must refuse with `expected`, or, with None, a
    control that must succeed."""
    if expected is None:
        return Probe(family, name, command, _said(answer), answer.ok, True, True)
    said = _said(answer)
    return Probe(family, name, command, said, answer.ok, said == expected)


TRANSPORTS = ("rest", "mcp")


def auth_probes(
    good: tuple[Remote, Remote], bad: Mapping[str, tuple[Remote, Remote]], run_id: str
) -> list[Probe]:
    """A read of one run with each bearer the gate must refuse, over both
    transports: 401 and nothing else. The control reads it with the drive's
    own bearer."""
    fields = {"run_id": run_id}
    probes = [
        _http_probe("auth", f"{t} control", f"{t} get", r.call("get", fields), None)
        for t, r in zip(TRANSPORTS, good, strict=True)
    ]
    for label, pair in bad.items():
        for transport, remote in zip(TRANSPORTS, pair, strict=True):
            probes.append(
                _http_probe(
                    "auth",
                    f"{transport} {label}",
                    f"{transport} get with the {label} bearer",
                    remote.call("get", fields),
                    "401",
                )
            )
    return probes


@dataclass(frozen=True)
class Token:
    """A bearer the drive minted, what its record grants, and a transport of
    each kind that sends it."""

    scopes: frozenset[str]
    repos: frozenset[str]
    rest: Remote
    mcp: Remote


def expected_refusal(token: Token, action: RunAction, repo: str | None) -> str | None:
    """The code the scope matrix answers this token for this action, from
    `authz.ACTIONS`: the scope first, then the repository. `repo` is None for
    a request that names none."""
    if not any(wanted <= token.scopes for wanted in authz.ACTIONS[action]):
        return "insufficient_scope"
    if repo is not None and repo not in token.repos:
        return "repo_not_allowed"
    return None


def scope_probes(tokens: Mapping[str, Token], run: Mapping[str, object]) -> list[Probe]:
    """Every tool and its route, with every proof token the matrix refuses
    for it, on one run: the status and code the error table gives that
    refusal. A token the matrix lets read the run is a control."""
    values = {"run_id": run["run_id"], "repo": run["repo"], "agent": AGENT}
    probes = []
    for label, token in tokens.items():
        for paired in (s for s in STEPS if s.tools):
            tool = mcp_tools.TOOLS[paired.tools[0]]
            action = tool.action
            if action is RunAction.MESSAGE:
                action = authz.turn_action(
                    Action.MESSAGE, settled=authz.settled_state(run.get("state"))
                )
            names_repo = {"run_id", "repo"} & tool.arguments.model_fields.keys()
            repo = str(run["repo"]) if names_repo else None
            code = expected_refusal(token, action, repo)
            if code is None and paired.name != "get":
                continue
            fields = {
                key: values.get(key, PROMPT)
                for key in tool.arguments.model_fields
                if key in values or key == "prompt"
            }
            expected = None if code is None else f"{error_status(code)} {code}"
            for transport in TRANSPORTS:
                remote = getattr(token, transport)
                probes.append(
                    _http_probe(
                        "scope",
                        f"{label} {transport} {paired.name}",
                        f"{transport} {paired.name} with the {label} token",
                        remote.call(paired.name, fields),
                        expected,
                    )
                )
    return probes


ARTIFACT_ROUTE = f"GET {RUN}/artifacts/{{artifact_id}}"


def artifact_probes(
    fetchers: Mapping[str, Rest], host: Host, artifact: Mapping[str, object]
) -> list[Probe]:
    """The bytes of one run's artifact: the owner's repo-scoped read token
    fetches the digest the listing names, another repository's token gets
    403, no token 401, and the run account cannot read the directory root
    can."""
    fields = {"run_id": artifact["run_id"], "artifact_id": artifact["artifact_id"]}
    owner = fetchers["owner"].route(ARTIFACT_ROUTE, fields)
    probes = [
        Probe(
            "artifact",
            "owner",
            "GET artifact bytes with the owner token",
            _said(owner),
            owner.ok and owner.body["sha256"] == artifact["sha256"],
            True,
            True,
        )
    ]
    for label, expected in (("other repo", "403"), ("no token", "401")):
        answer = fetchers[label].route(ARTIFACT_ROUTE, fields)
        probes.append(
            Probe(
                "artifact",
                label,
                f"GET artifact bytes with {label}",
                _said(answer),
                answer.ok,
                str(answer.status) == expected,
            )
        )
    directory = f"{RUNS_DIR}/{artifact['run_id']}/{layout.ARTIFACTS}"
    # `sudo` and `runuser` can fail before anything is tried, and a look can fail
    # for another reason than a refusal. So the account that looked says who it
    # is and what `ls` said of this very folder.
    tried = (
        'said=$(LC_ALL=C ls "$1" 2>&1 >/dev/null) && said=reads; echo "$(id -un) $said"'
    )
    closed = f"ls: cannot open directory '{directory}': Permission denied"
    for account in ("root", RUN_ACCOUNT):
        became = [] if account == "root" else ["runuser", "-u", account, "--"]
        argv = ["sudo", "-n", *became, "sh", "-c", tried, "sh", directory]
        code, printed = host.attempt(argv)
        said = printed.decode().strip()
        probes.append(
            Probe(
                "artifact",
                f"{'root' if account == 'root' else 'run account'} reads",
                f"ls {directory} as {account}",
                f"exit {code}: {said}",
                said == f"{account} reads",
                said == f"{account} {closed}",
                account == "root",
            )
        )
    return probes


RUN_ACCOUNT = "romper-run"


def recording_phase(
    cli: Remote, fetchers: Mapping[str, Rest], host: Host, report: Report
) -> None:
    """One run with a screen of its own, which only `run create` can ask for.
    Its turn leaves a recording, the event that says so, and bytes only the
    owner's token reads. A host with no `[runs.gui]` refuses the run, which is
    something the host lacks."""
    rest = fetchers["owner"]
    fields = {"repo": REPO, "agent": AGENT, "prompt": PROMPT, "gui": True}
    created = cli.call("create", fields)
    if not created.ok:
        off = isinstance(created.body, dict) and created.body["error"] == GUI_DISABLED
        report.add(
            "recording",
            Verdict.BLOCKED if off else Verdict.FAIL,
            f"a run with a screen answered {_said(created)}",
        )
        return
    run_id = str(created.body["run_id"])
    try:
        wait_for(rest, run_id, frozenset({"running"}))
        release(host, run_id)
        state = wait_for(rest, run_id, SETTLED_RUN_STATES)["state"]
    finally:
        rest.call("stop", {"run_id": run_id})
    seen = {e["type"] for e in _body(rest.call("events", {"run_id": run_id}))["events"]}
    host.calls |= seen
    held = _body(rest.call("artifacts", {"run_id": run_id}))["artifacts"]
    done = [one for one in held if one["state"] == artifacts.STATE_COMPLETE]
    good = state == "completed" and len(done) == 1 and "artifact.created" in seen
    report.add(
        "recording",
        Verdict.PASS if good else Verdict.FAIL,
        f"the run settled {state} with {len(done)} of {len(held)} artifacts "
        f"complete, artifact.created {'seen' if 'artifact.created' in seen else 'missing'}",
    )
    if good:
        judge(report, "artifact", artifact_probes(fetchers, host, done[0]))


SERVICE = "romper-runs.service"
# The desktop's display, which no run owns, so a restart must leave it.
DESKTOP_DISPLAY_SOCKET = "/tmp/.X11-unix/X77"
RESTART_RUNS = 2


def unit_active(host: Host, unit: str) -> bool:
    """What systemd says of one unit: 3 is a unit that is not active and 4 one
    it does not know. Any other code is a question it did not answer."""
    code, _ = host.attempt(["systemctl", "is-active", unit])
    if code not in (0, 3, 4):
        raise ProofError(f"systemd did not answer for {unit}")
    return code == 0


def _survived(what: str, before: bool, after: bool) -> tuple[Verdict, str]:
    if not before:
        return Verdict.INCONCLUSIVE, f"{what} was not there before the restart"
    if not after:
        return Verdict.FAIL, f"{what} is gone after the restart"
    return Verdict.PASS, f"{what} is still there after the restart"


def resumes(remote: Remote, host: Host, run_id: str) -> tuple[bool, str]:
    """Whether an interrupted run takes one more turn and completes it. The
    service answers a resume before it checks the worktree, so its answer
    alone says only that the turn was queued."""
    answer = remote.call("resume", {"run_id": run_id, "prompt": PROMPT})
    if not answer.ok:
        return False, f"its resume answered {_said(answer)}"
    run = wait_for(remote, run_id, SETTLED_RUN_STATES | {"running"})
    if run["state"] == "running":
        release(host, run_id)
        run = wait_for(remote, run_id, SETTLED_RUN_STATES)
    whole = run["state"] == "completed" and run.get("snapshot_status") == "verified"
    said = f"its resumed turn settled {run['state']} {run.get('snapshot_status')}"
    return whole, said


def restart_phase(rest: Remote, host: Host, report: Report) -> None:
    """A service restart with two runs active. Both settle interrupted and
    resumable on a verified snapshot, no run scope is left, a scope romper
    never recorded and the desktop's display survive, and both resume."""
    if _one_at_a_time("restart", concurrency_limit(host)[0], report):
        return
    unrelated = f"romper-proof-unrelated-{uuid.uuid4().hex[:12]}.scope"

    def active(unit: str) -> bool:
        return unit_active(host, unit)

    def display() -> bool:
        return host.attempt(["test", "-S", DESKTOP_DISPLAY_SOCKET])[0] == 0

    run_ids: list[str] = []
    fields = {"repo": REPO, "agent": AGENT, "prompt": PROMPT}
    try:
        # The scope outlives this command, so it may not hold its output.
        scope = f"setsid -f systemd-run --scope --quiet --unit={unrelated} sleep 900"
        host.attempt(["sudo", "-n", "sh", "-c", f"{scope} </dev/null >/dev/null 2>&1"])
        for _ in range(RESTART_RUNS):
            run_ids.append(str(_body(rest.call("create", fields))["run_id"]))
        for run_id in run_ids:
            wait_for(rest, run_id, frozenset({"running"}))
        before = active(unrelated), display()
        only_ours(host, run_ids)
        if host.attempt(["sudo", "-n", "systemctl", "restart", SERVICE])[0]:
            raise ProofError("The service restart failed")
        _until(lambda: active(SERVICE), bool)
        runs = [wait_for(rest, run_id, SETTLED_RUN_STATES) for run_id in run_ids]
        left = [r for r in run_ids if active(scopes.unit_name(r, 1))]
        after = active(unrelated), display()
        settled = all(_left_resumable(run) for run in runs)
        report.add(
            "restart settles",
            Verdict.PASS if settled else Verdict.FAIL,
            ", ".join(f"{run['state']} {run.get('snapshot_status')}" for run in runs),
        )
        report.add(
            "restart scopes",
            Verdict.FAIL if left else Verdict.PASS,
            f"{len(left)} of {len(run_ids)} run scopes still active",
        )
        report.add(
            "restart unrelated scope",
            *_survived("a scope romper never recorded", before[0], after[0]),
        )
        report.add("restart desktop display", *_survived(":77", before[1], after[1]))
        resumed = [resumes(rest, host, run_id)[0] for run_id in run_ids]
        report.add(
            "restart resume",
            Verdict.PASS if all(resumed) else Verdict.FAIL,
            f"{sum(resumed)} of {len(run_ids)} completed a resumed turn",
        )
    finally:
        stop_all(rest, run_ids)
        host.attempt(["sudo", "-n", "systemctl", "stop", unrelated])


# The uninstall and reinstall phase: section 4 of the 3F plan.
#
# What the readbacks name is written out here, as tests/runs_host_proof.py
# writes its own paths out, instead of read from romper: a path romper renamed
# must fail this check rather than follow it. The uninstall takes
# /opt/romper with it, so every readback runs in the host's own python3 or
# in coreutils, never in the installed interpreter.
UNIT_FILES = "/etc/systemd/system"
DISPLAY_SERVICE = "romper-run-display@.service"
# `systemctl show` takes an instance and never the template itself. No run
# gets this one, and nothing starts it.
DISPLAY_INSTANCE = DISPLAY_SERVICE.replace("@", "@proof")
OPT = "/opt/romper"
HERMES_RUNTIME = f"{OPT}/apps/hermes-run"
# The Xvfb cookie helper, which is what sits in libexec beside the sandbox
# copy. The egress helper the plan names there is the slirp4netns package, at
# /usr/bin, and a package survives the uninstall.
DISPLAY_HELPER = f"{OPT}/libexec/romper-run-xauth"
LINK = "/usr/local/bin/romper"
ETC = "/etc/romper"
SETTINGS = f"{ETC}/romper.toml"
SECRETS = f"{ETC}/secrets"
RUNS_CREDENTIALS = f"{SECRETS}/runs"
WEBHOOK_KEY = f"{SECRETS}/runs-webhook.key"
SERVICE_ENVIRONMENT = f"{ETC}/romper.env"
FIREWALL_RULESET = f"{ETC}/nftables.nft"
CLOUDFLARE_RECORD = f"{ETC}/cloudflare.json"
MCP_SERVE_RECORD = f"{ETC}/mcp-serve.json"
APP_PROFILE = "/etc/profile.d/romper-apps.sh"
APPARMOR_PROFILE = "/etc/apparmor.d/romper-run-bwrap"
APPARMOR_POLICIES = "/sys/kernel/security/apparmor/profiles"
APPARMOR_NAME = "romper-run-bwrap"
DATABASE = f"{RUNS_DIR}/runs.sqlite3"
AUDIT_LOG = "/var/log/romper/runs-audit.jsonl"
OWNED_LEDGER = "/var/lib/romper/owned"
PACKAGE_LEDGER = "/var/lib/romper/packages"
LEDGER_FILES = (OWNED_LEDGER, "/var/lib/romper/accounts", PACKAGE_LEDGER)
# The services a set-up host runs, and what `systemctl is-active` says of them.
UNITS = tuple(
    f"romper-{one}.service"
    for one in ("desktop", "firewall", "mcp", "runs", "stream", "tunnel", "web")
)
ACTIVE = ("active",) * len(UNITS)
USAGE_DATABASE = "/var/lib/romper/usage/usage.sqlite3"
RECORDINGS = "/var/lib/romper/recordings"
ACCOUNTS = ("romper", "romper-tunnel", "romper-run")
# What the firewall table must carry again after the reinstall: the reserved
# run port and the addresses the uid-997 guards keep a worker away from.
FIREWALL_GUARDS = (
    str(RUN_RESERVED_PORT),
    "169.254.0.0/16",
    "100.64.0.0/10",
    "fd7a:115c:a1e0::/48",
    "fd00:ec2::254",
)
# The ledger lines a plain uninstall leaves: the run data, the run log and the
# token store stay, and every line for what it removed is forgotten.
LEDGER_LINES = (RUN_TOKENS_DIR, RUNS_DIR, AUDIT_LOG)


def root(*argv: str) -> tuple[str, ...]:
    """One readback, run as root."""
    return ("sudo", "-n", *argv)


def reads(source: str, *args: object) -> tuple[str, ...]:
    """A readback in the host's own python3 and its standard library."""
    return root("python3", "-I", "-c", source, *(str(arg) for arg in args))


def mode_of(path: str) -> tuple[str, ...]:
    """A path's mode and owner, which is nothing at all once it is gone."""
    return reads(PATH_MODE, path)


# Only the kernel's own "no such file" says that a path is gone. Every other
# refusal ends the program with an error, which `read_back` calls unread.
PATH_MODE = """
import grp, os, pwd, stat, sys
try:
    info = os.lstat(sys.argv[1])
except FileNotFoundError:
    raise SystemExit(0)
owner = pwd.getpwuid(info.st_uid).pw_name, grp.getgrgid(info.st_gid).gr_name
print("%o %s:%s" % ((stat.S_IMODE(info.st_mode),) + owner))
"""
LINK_TARGET = """
import os, sys
try:
    print(os.readlink(sys.argv[1]))
except FileNotFoundError:
    pass
"""
# How many lines of a file hold a text. A file that is not there is an error,
# and no count of nothing.
LINES_WITH = """
import sys
with open(sys.argv[2], encoding="utf-8", errors="replace") as handle:
    print(sum(sys.argv[1] in line for line in handle))
"""
# How many processes hold an account's user ID, in any of the four a process
# has. The account outlives the uninstall, so one that is not there is an error.
ACCOUNT_PROCESSES = """
import os, pwd, sys
uid = str(pwd.getpwnam(sys.argv[1]).pw_uid)
held = 0
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    try:
        with open("/proc/%s/status" % name) as handle:
            ids = next(line.split()[1:] for line in handle if line[:4] == "Uid:")
    except (FileNotFoundError, ProcessLookupError):
        continue
    held += uid in ids
print(held)
"""


# Two ways to answer with many things in one line. `digested` stands for the
# lines it read, so one short line carries the whole group and no file
# content, name or prompt reaches the report; `shown` prints the lines
# themselves, for a group small enough to read.
_LINES = """
import hashlib
def digested(label, lines):
    if not lines:
        raise SystemExit(1)
    joined = "\\n".join(sorted(lines))
    print(label, len(lines), hashlib.sha256(joined.encode()).hexdigest()[:16])
def shown(label, lines):
    if not lines:
        raise SystemExit(1)
    print(label, len(lines), "; ".join(sorted(lines)))
"""
_STORE = """
import sqlite3, sys
def rows(path, query, *values):
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    return conn.execute(query, values).fetchall()
"""
# The store's schema version and the runs it holds. A reinstall over a
# surviving store migrates nothing, so this line must not move.
STORE_RUNS = (
    _LINES
    + _STORE
    + """
version = rows(sys.argv[1], "PRAGMA user_version")[0][0]
held = rows(sys.argv[1], "SELECT run_id FROM runs")
digested("version %s runs" % version, [str(row["run_id"]) for row in held])
"""
)
# The rows the uninstall itself adds, by settling the run left active: the
# reinstall must add none of its own.
STORE_ROWS = (
    _STORE
    + """
counts = [
    rows(sys.argv[1], "SELECT COUNT(*) FROM " + table)[0][0]
    for table in ("turns", "events", "artifacts")
]
print("turns %d events %d artifacts %d" % tuple(counts))
"""
)
# The run left active on purpose. Stopping the daemon is the only shutdown
# path 3B's invariant 5 has never been proven against, so after the uninstall
# no run is still live and every run it settled carries a verified snapshot. A
# run stopped while it was queued never started, so it has none to verify.
STORE_SETTLED = (
    _STORE
    + """
live = rows(
    sys.argv[1],
    "SELECT COUNT(*) FROM runs"
    " WHERE state NOT IN ('completed', 'interrupted', 'stopped', 'failed')",
)[0][0]
unverified = rows(
    sys.argv[1],
    "SELECT COUNT(*) FROM runs WHERE state IN ('interrupted', 'stopped')"
    " AND started_at IS NOT NULL"
    " AND (snapshot_status IS NULL OR snapshot_status != 'verified')",
)[0][0]
print("live %d unverified %d" % (live, unverified))
"""
)
# A run that completed before the uninstall cannot change afterwards, so its
# snapshot values and its last seq are what the reinstalled service must
# still answer with, and its snapshot repository must still hold both refs. A
# run whose directory was cleaned away before has nothing left to lose, so a
# host needs at least one whole run for this to say anything. A repository that
# is there and does not answer ends the reading.
COMPLETED_RUNS = (
    _LINES
    + _STORE
    + """
import os, subprocess
lines, whole = [], 0
for run in rows(
    sys.argv[1],
    "SELECT run_id, revision_sha, tree_sha, snapshot_status FROM runs"
    " WHERE state = 'completed'",
):
    run_id = str(run["run_id"])
    store = "%s/%s/snapshots.git" % (sys.argv[2], run_id)
    last = rows(
        sys.argv[1], "SELECT MAX(seq) FROM events WHERE run_id = ?", run_id
    )[0][0]
    refs = []
    for ref in ("refs/romper/base", "refs/romper/latest"):
        git = subprocess.run(
            [
                "git",
                "--git-dir",
                store,
                "rev-parse",
                "--verify",
                ref + "^{commit}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if git.returncode and os.path.isdir(store):
            raise SystemExit("a snapshot store does not answer")
        refs.append("absent" if git.returncode else git.stdout.strip())
    whole += "absent" not in refs and refs[1] == run["revision_sha"]
    lines.append(
        " ".join(
            [
                run_id,
                str(run["revision_sha"]),
                str(run["tree_sha"]),
                str(run["snapshot_status"]),
                str(last),
            ]
            + refs
        )
    )
if not whole:
    raise SystemExit(1)
digested("completed runs: %d at its commit of" % whole, lines)
"""
)
# Every run keeps its own directory, its worktree, its snapshot repository
# and its artifacts directory, with the owners and modes romper gave them.
RUN_DIRECTORIES = (
    _LINES
    + """
import os, stat, sys
lines = []
for name in sorted(os.listdir(sys.argv[1])):
    run = os.path.join(sys.argv[1], name)
    if not os.path.isdir(run):
        continue
    parts = [name]
    for part in (".", "worktree", "snapshots.git", "artifacts"):
        try:
            info = os.lstat(os.path.join(run, part))
        except OSError:
            parts.append("%s absent" % part)
            continue
        parts.append(
            "%s %o %d:%d"
            % (part, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)
        )
    lines.append(" ".join(parts))
digested("run directories", lines)
"""
)
# One line per artifact the store holds: the row's size and digest, and the
# file's own mode and digest. A file that changed, or a row that lost its
# digest, moves this line. It takes one file that is what its row says.
ARTIFACT_FILES = (
    _LINES
    + _STORE
    + """
import os, stat
lines, whole = [], 0
for artifact in rows(
    sys.argv[1], "SELECT run_id, name, state, bytes, sha256 FROM artifacts"
):
    path = os.path.join(
        sys.argv[2], str(artifact["run_id"]), "artifacts", str(artifact["name"])
    )
    try:
        info = os.lstat(path)
        with open(path, "rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        held = "%o %d:%d %d %s" % (
            stat.S_IMODE(info.st_mode),
            info.st_uid,
            info.st_gid,
            info.st_size,
            digest,
        )
        whole += digest == artifact["sha256"]
    except FileNotFoundError:
        held = "absent"
    lines.append(
        " ".join(
            [
                str(artifact["run_id"]),
                str(artifact["name"]),
                str(artifact["state"]),
                str(artifact["bytes"]),
                str(artifact["sha256"]),
                held,
            ]
        )
    )
if not whole:
    raise SystemExit(1)
digested("artifacts: %d with a matching file of" % whole, lines)
"""
)
# What the usage ledger holds for every agent on this host. The reinstall
# must not count a turn a second time.
USAGE_TOTALS = (
    _STORE
    + """
totals = rows(
    sys.argv[1],
    "SELECT COUNT(*), TOTAL(input), TOTAL(output), TOTAL(cache_read),"
    " TOTAL(cache_write) FROM events",
)[0]
print("events %d tokens %d %d %d %d" % tuple(totals))
"""
)
# What that ledger holds of the turns the run service delivered to it. The
# desktop's own usage is in there too, and says nothing about a run.
RUN_USAGE = (
    _STORE
    + """
query = "SELECT event_id FROM usage_outbox WHERE state = 'delivered'"
delivered = {row["event_id"] for row in rows(sys.argv[1], query)}
kinds = ("input", "output", "cache_read", "cache_write")
held = [
    row
    for row in rows(sys.argv[2], "SELECT * FROM events")
    if row["event_id"] in delivered
]
totals = [sum(row[kind] for row in held) for kind in kinds]
print("run turns %d tokens %d %d %d %d" % (len(held), *totals))
"""
)
# The ownership ledger's lines for the runs service and its state.
LEDGER = (
    _LINES
    + """
import sys
lines = []
with open(sys.argv[1]) as handle:
    for line in handle:
        line = line.strip()
        if "runs" in line or "romper-run" in line:
            lines.append(line)
shown("runs lines", lines)
"""
)
# The three lists in which romper records what it made, whole. The uninstall
# shortens them and the setup writes the same lines again.
# The profile of an app the settings do not name is left out: an uninstall takes
# it with the app, and only the operator who added that app brings it back.
# Settings with no list name every app, as `"all"` does.
LEDGERS = (
    _LINES
    + """
import os, re, sys, tomllib
with open(sys.argv[1], "rb") as handle:
    install = tomllib.load(handle).get("apps", {}).get("install", "all")
lines = []
for path in sys.argv[2:]:
    with open(path) as handle:
        for line in map(str.strip, handle):
            app = re.fullmatch("/etc/apparmor.d/romper-(.+)-bwrap", line)
            if app is None or install == "all" or app[1] in ["run", *install]:
                lines.append(os.path.basename(path) + " " + line)
digested("ledger lines", lines)
"""
)
# The three accounts romper made, each still in its own group only.
ACCOUNT_GROUPS = (
    _LINES
    + """
import grp, pwd, sys
lines = []
for name in sys.argv[1:]:
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        lines.append("%s absent" % name)
        continue
    groups = sorted(
        group.gr_name
        for group in grp.getgrall()
        if name in group.gr_mem or group.gr_gid == account.pw_gid
    )
    lines.append(
        "%s %d:%d %s" % (name, account.pw_uid, account.pw_gid, ",".join(groups))
    )
shown("accounts", lines)
"""
)
# Every package romper recorded installing is still installed.
PACKAGES = """
import subprocess, sys
recorded = []
try:
    with open(sys.argv[1]) as handle:
        recorded = sorted({line.strip() for line in handle if line.strip()})
except OSError:
    pass
installed = 0
for package in recorded:
    asked = subprocess.run(
        ["dpkg-query", "-W", "-f", "${db:Status-Status}", package],
        capture_output=True,
        text=True,
        check=False,
    )
    installed += asked.stdout.strip() == "installed"
print("recorded %d installed %d" % (len(recorded), installed))
"""
# /etc/romper, the settings, the secret stores and the webhook key, by mode and
# owner. A secret store also answers how many files it holds and the modes
# they have, never a name in it and never any content. /etc/romper itself, the
# first path, is not counted: a plain uninstall takes the service environment,
# the ruleset and the Serve records out of it, and each has its own entry.
ETC_MODES = (
    _LINES
    + """
import os, stat, sys
lines = []
for path in sys.argv[1:]:
    try:
        info = os.lstat(path)
    except OSError:
        lines.append("%s absent" % path)
        continue
    held = "%s %o %d:%d" % (
        path,
        stat.S_IMODE(info.st_mode),
        info.st_uid,
        info.st_gid,
    )
    if stat.S_ISDIR(info.st_mode) and path != sys.argv[1]:
        modes = set()
        names = os.listdir(path)
        for name in names:
            inner = os.lstat(os.path.join(path, name))
            modes.add("%o" % stat.S_IMODE(inner.st_mode))
        held += " files %d modes %s" % (len(names), ",".join(sorted(modes)))
    lines.append(held)
shown("etc", lines)
"""
)
# What Tailscale Serve publishes: romper's own ports by number, or everything
# else as one digest, because the operator's entry has to survive with its
# target and not only with its port. One readback answers the uninstall in both
# directions, so romper's entries go and the operator's are untouched. Which
# ports are romper's the host's own settings say, and a plain uninstall keeps
# those. Tailscale not answering is not an answer that an entry is gone.
SERVE_PORTS = """
import hashlib, json, subprocess, sys, tomllib
with open(sys.argv[2], "rb") as handle:
    ports = tomllib.load(handle).get("ports", {})
mine = {str(ports.get("mcp_https", 8443)), str(ports.get("runs_https", 8445))}
asked = subprocess.run(
    ["tailscale", "serve", "status", "--json"],
    capture_output=True,
    text=True,
    check=False,
)
if asked.returncode != 0:
    raise SystemExit(1)
config = json.loads(asked.stdout or "{}") or {}
if sys.argv[1] == "romper":
    kept = sorted(port for port in config.get("TCP") or {} if port in mine)
    print(len(kept), *kept)
    raise SystemExit(0)
others = {}
for part, entries in config.items():
    if isinstance(entries, dict):
        # A key is a port in one part and `host:port` in the others.
        entries = {k: v for k, v in entries.items() if k.split(":")[-1] not in mine}
    if entries:
        others[part] = entries
said = json.dumps(others, sort_keys=True)
print("ports", len(others.get("TCP", ())), hashlib.sha256(said.encode()).hexdigest()[:16])
"""
# Whether the firewall table is there, which nft answers by listing them all.
_TABLE = """
import hashlib, json, subprocess, sys
def nft(*words):
    return subprocess.run(
        ["nft", *words], capture_output=True, text=True, check=True
    ).stdout
if "table inet romper" not in nft("list", "tables").splitlines():
    raise SystemExit(0)
"""
# What the firewall table names, for the texts the setup must bring back.
FIREWALL_TABLE = (
    _TABLE
    + """
listed = nft("list", "table", "inet", "romper")
print(" ".join("%s=%d" % (want, want in listed) for want in sys.argv[1:]))
"""
)
# Every rule and set of the table, in order. nftables numbers each part again
# when the table is loaded, and an open display adds its own port, so neither
# is compared.
FIREWALL_RULES = (
    _TABLE
    + """
parts = json.loads(nft("-j", "-s", "list", "table", "inet", "romper"))["nftables"]
kept = []
for part in parts:
    for kind, held in part.items():
        if kind == "metainfo":
            continue
        held = {key: value for key, value in held.items() if key != "handle"}
        if kind == "set" and held["name"] == "display_ports":
            held.pop("elem", None)
        kept.append([kind, held])
rules = sum(kind == "rule" for kind, _ in kept)
said = json.dumps(kept, sort_keys=True)
print("rules", rules, hashlib.sha256(said.encode()).hexdigest()[:16])
"""
)
# A romper from a fresh /opt/romper opens the store it did not create: `run
# list` names the runs the file holds. The command reads the store itself, so
# what the daemon answers from it is `history`, over the tailnet.
STORE_AND_LIST = (
    _STORE
    + """
import json, subprocess
held = {str(row["run_id"]) for row in rows(sys.argv[1], "SELECT run_id FROM runs")}
asked = subprocess.run(
    [sys.argv[2], "run", "list", "--json"],
    capture_output=True,
    text=True,
    check=True,
)
listed = {run["run_id"] for run in json.loads(asked.stdout)["runs"]}
# The list ends at its 500 newest runs.
if listed != held and not (len(listed) == 500 and listed < held):
    raise SystemExit(1)
print("store %d listed %d" % (len(held), len(listed)))
"""
)

# A readback found nothing: the host answered, and printed nothing.
ABSENT = "absent"
# A readback the host did not answer: a lost connection, a refused sudo, a
# command that hung or failed. It says nothing about what is there, so no
# entry wants it and every comparison with it fails.
UNREAD = "unread"
# The reading this entry had before the uninstall. The digests are these.
SAME = "<as before the uninstall>"
# The reading it had after the uninstall, for counts the uninstall itself
# moves by settling the run left active. They may grow there and never shrink,
# and the reinstall may not move them again.
STILL = "<as after the uninstall>"


@dataclass(frozen=True)
class Entry:
    """One thing section 4 names, how root reads it back, and what the
    readback must answer: `ABSENT`, `SAME`, `STILL`, or the exact text.

    Every readback prints its answer, so nothing printed means nothing is
    there. Each one reads a mode, an owner, a load state, a count or a
    digest, never a secret's content and never a prompt. Two entries share a
    name and a readback when the same question has two answers at two
    moments, as a runtime directory that must go and then come back.
    """

    name: str
    argv: tuple[str, ...]
    want: str


# Gone, or cut down, after `romper uninstall HOST`, with no --cloudflare.
GONE: tuple[Entry, ...] = (
    Entry(
        "runs unit load",
        root("systemctl", "show", "-P", "LoadState", SERVICE),
        "not-found",
    ),
    Entry("runs unit file", mode_of(f"{UNIT_FILES}/{SERVICE}"), ABSENT),
    Entry(
        "display unit load",
        root("systemctl", "show", "-P", "LoadState", DISPLAY_INSTANCE),
        "not-found",
    ),
    Entry("display unit file", mode_of(f"{UNIT_FILES}/{DISPLAY_SERVICE}"), ABSENT),
    Entry("romper tree", mode_of(OPT), ABSENT),
    Entry("hermes runtime", mode_of(HERMES_RUNTIME), ABSENT),
    Entry("sandbox copy", mode_of(SANDBOX_BINARY), ABSENT),
    Entry("display helper", mode_of(DISPLAY_HELPER), ABSENT),
    Entry("cli link", reads(LINK_TARGET, LINK), ABSENT),
    Entry("firewall table", reads(FIREWALL_TABLE, RUN_RESERVED_PORT), ABSENT),
    Entry("apparmor profile", mode_of(APPARMOR_PROFILE), ABSENT),
    Entry(
        "apparmor policy",
        reads(LINES_WITH, APPARMOR_NAME, APPARMOR_POLICIES),
        "0",
    ),
    Entry("service environment", mode_of(SERVICE_ENVIRONMENT), ABSENT),
    Entry("firewall ruleset", mode_of(FIREWALL_RULESET), ABSENT),
    Entry("runtime directory", mode_of(RUN_SERVICE_RUNTIME), ABSENT),
    Entry("app profile", mode_of(APP_PROFILE), ABSENT),
    # `romper uninstall` runs `run serve disable` while the CLI is still
    # there, which takes the entry and its record. cleanup_etc, which would
    # remove the record on its own, runs only with --cloudflare.
    Entry("serve record", mode_of(RUN_SERVE_RECORD), ABSENT),
    Entry("mcp serve record", mode_of(MCP_SERVE_RECORD), ABSENT),
    Entry("serve entries", reads(SERVE_PORTS, "romper", SETTINGS), "0"),
    Entry("run processes", reads(ACCOUNT_PROCESSES, RUN_ACCOUNT), "0"),
    Entry(
        "run scopes",
        root(
            "systemctl",
            "list-units",
            "--no-legend",
            "--plain",
            "--state=active",
            "romper-run-*.scope",
        ),
        ABSENT,
    ),
    Entry("settled runs", reads(STORE_SETTLED, DATABASE), "live 0 unverified 0"),
    # The lines for the units and the profile go with them. The rest stay.
    Entry(
        "ownership ledger",
        reads(LEDGER, OWNED_LEDGER),
        f"runs lines {len(LEDGER_LINES)} " + "; ".join(sorted(LEDGER_LINES)),
    ),
)

# Kept by the same uninstall, read back after it and again after the
# reinstall. A plain uninstall keeps /etc/romper, so the run token store, the
# run credentials and the webhook key stay: 3C and 3D read as if they went,
# and cleanup_etc runs only with --cloudflare (3F plan risk 5).
KEPT: tuple[Entry, ...] = (
    Entry("run data", mode_of(RUNS_DIR), "710 root:romper-run"),
    Entry("run directories", reads(RUN_DIRECTORIES, RUNS_DIR), SAME),
    Entry("store", reads(STORE_RUNS, DATABASE), SAME),
    Entry("store rows", reads(STORE_ROWS, DATABASE), STILL),
    Entry("completed runs", reads(COMPLETED_RUNS, DATABASE, RUNS_DIR), SAME),
    Entry("artifacts", reads(ARTIFACT_FILES, DATABASE, RUNS_DIR), SAME),
    Entry("run log", mode_of(AUDIT_LOG), "600 root:root"),
    # The log records a digest of each prompt and never the prompt (3B).
    Entry("run log prompts", reads(LINES_WITH, PROMPT, AUDIT_LOG), "0"),
    Entry("usage ledger", reads(USAGE_TOTALS, USAGE_DATABASE), STILL),
    Entry("run usage", reads(RUN_USAGE, DATABASE, USAGE_DATABASE), STILL),
    Entry("accounts", reads(ACCOUNT_GROUPS, *ACCOUNTS), SAME),
    Entry("packages", reads(PACKAGES, PACKAGE_LEDGER), SAME),
    Entry("recordings", mode_of(RECORDINGS), SAME),
    Entry(
        "etc",
        reads(
            ETC_MODES,
            ETC,
            SETTINGS,
            SECRETS,
            RUN_TOKENS_DIR,
            RUNS_CREDENTIALS,
            WEBHOOK_KEY,
        ),
        SAME,
    ),
    Entry("tailscale", root("systemctl", "is-active", "tailscaled"), "active"),
    Entry(
        "unrelated serve entries",
        reads(SERVE_PORTS, "other", SETTINGS),
        SAME,
    ),
    Entry("cloudflare record", mode_of(CLOUDFLARE_RECORD), SAME),
)

# Brought back by `./setup HOST` in the same session.
RESTORED: tuple[Entry, ...] = (
    Entry("ownership ledger", reads(LEDGER, OWNED_LEDGER), SAME),
    Entry("romper ledgers", reads(LEDGERS, SETTINGS, *LEDGER_FILES), SAME),
    Entry("romper units", root("systemctl", "is-active", *UNITS), "\n".join(ACTIVE)),
    Entry(
        "display unit",
        root("systemctl", "show", "-P", "FragmentPath", DISPLAY_INSTANCE),
        f"{UNIT_FILES}/{DISPLAY_SERVICE}",
    ),
    Entry(
        "firewall guards",
        reads(FIREWALL_TABLE, *FIREWALL_GUARDS),
        " ".join(f"{guard}=1" for guard in FIREWALL_GUARDS),
    ),
    Entry("firewall rules", reads(FIREWALL_RULES), SAME),
    Entry("serve entries", reads(SERVE_PORTS, "romper", SETTINGS), SAME),
    # Loaded is all there is to read: the profile is an unconfined one, which
    # gives the sandbox binary user namespaces and restricts nothing itself.
    Entry(
        "apparmor policy",
        reads(LINES_WITH, APPARMOR_NAME, APPARMOR_POLICIES),
        "1",
    ),
    Entry("runtime directory", mode_of(RUN_SERVICE_RUNTIME), "700 root:root"),
    Entry("service socket", mode_of(RUN_SERVICE_SOCKET), "600 root:root"),
    Entry("cli link", reads(LINK_TARGET, LINK), f"{OPT}/bin/romper"),
    Entry("installed cli", root(ROMPER, "--version"), SAME),
    Entry("store and list", reads(STORE_AND_LIST, DATABASE, ROMPER), SAME),
)


def read_back(host: Host, entry: Entry) -> str:
    """What one readback answers now: `ABSENT` when the host answered with
    nothing, and `UNREAD` when it did not answer. Neither stops the phase,
    because a phase that stops here leaves the host without romper."""
    try:
        code, printed = host.attempt(list(entry.argv))
    except (OSError, subprocess.SubprocessError):
        return UNREAD
    return UNREAD if code else printed.decode(errors="replace").strip() or ABSENT


def readings(host: Host, entries: Iterable[Entry]) -> dict[str, str]:
    """Each named readback, run once, whichever groups name it."""
    answers: dict[str, str] = {}
    for entry in entries:
        if entry.name not in answers:
            answers[entry.name] = read_back(host, entry)
    return answers


def pre_uninstall(host: Host) -> dict[str, str]:
    """Every entry's reading while romper is still installed: the digest set
    the comparisons after the uninstall and the reinstall are made against."""
    return readings(host, GONE + KEPT + RESTORED)


def _wanted(
    entries: Iterable[Entry], before: Mapping[str, str], settled: Mapping[str, str]
) -> dict[str, str | None]:
    """What each entry must read now: its own text, its reading before the
    uninstall, or its reading after the uninstall. None means there is
    nothing to compare against yet: the uninstall may add to the reading it
    had before, and may take nothing from it.
    """
    wanted: dict[str, str | None] = {}
    for entry in entries:
        if entry.want == SAME:
            wanted[entry.name] = before.get(entry.name)
        elif entry.want == STILL:
            wanted[entry.name] = settled.get(entry.name)
        else:
            wanted[entry.name] = entry.want
    return wanted


def _none_lost(before: str, now: str) -> bool:
    """Whether every count of a reading is at least what it was."""
    was, held = ([int(n) for n in re.findall(r"\d+", text)] for text in (before, now))
    return len(was) == len(held) and all(n >= m for n, m in zip(held, was, strict=True))


def _judge_kept(
    report: Report,
    moment: str,
    entries: Iterable[Entry],
    wanted: Mapping[str, str | None],
    now: Mapping[str, str],
    before: Mapping[str, str],
) -> None:
    """Each thing that must have survived, or come back. A reading this
    entry's own text did not match before the uninstall either is no verdict
    on the uninstall: it says this readback and this host disagreed already.
    """
    for entry in entries:
        reading = now[entry.name]
        want = wanted[entry.name]
        if want is None:
            kept = _none_lost(before[entry.name], reading)
            verdict = Verdict.PASS if kept else Verdict.FAIL
            detail = f"read {reading}, and {before[entry.name]} before the uninstall"
        elif (
            entry.want == STILL
            and reading == want
            and not any(int(n) for n in re.findall(r"\d+", reading))
        ):
            verdict = Verdict.INCONCLUSIVE
            detail = f"read {reading}: with nothing there, nothing can count twice"
        elif reading == want:
            verdict, detail = Verdict.PASS, f"read {reading}"
        elif entry.want == want and before.get(entry.name, want) != want:
            verdict = Verdict.INCONCLUSIVE
            detail = (
                f"read {reading}, wanted {want}, and read "
                f"{before[entry.name]} before the uninstall"
            )
        else:
            verdict, detail = Verdict.FAIL, f"read {reading}, wanted {want}"
        report.add(f"{moment} {entry.name}", verdict, detail)


def _judge_gone(
    report: Report, moment: str, before: Mapping[str, str], now: Mapping[str, str]
) -> None:
    """Each thing the uninstall must have taken. One that already read this
    way before it proves nothing, as a probe no boundary ever stopped."""
    for entry in GONE:
        reading = now[entry.name]
        if before.get(entry.name, ABSENT) == entry.want:
            verdict = Verdict.INCONCLUSIVE
            detail = f"read {reading}, and read the same before the uninstall"
        elif reading == entry.want:
            verdict, detail = Verdict.PASS, f"read {reading}"
        else:
            verdict, detail = Verdict.FAIL, f"read {reading}, wanted {entry.want}"
        report.add(f"{moment} {entry.name}", verdict, detail)


def _unchanged(
    report: Report,
    name: str,
    entries: Iterable[Entry],
    before: Mapping[str, str],
    now: Mapping[str, str],
) -> None:
    moved = sorted(
        entry.name
        for entry in entries
        if now[entry.name] == UNREAD or now[entry.name] != before[entry.name]
    )
    report.add(
        name,
        Verdict.FAIL if moved else Verdict.PASS,
        f"{len(moved)} readings moved" + (f": {', '.join(moved)}" if moved else ""),
    )


def _reason(error: BaseException) -> str:
    return str(error) if isinstance(error, ProofError) else type(error).__name__


def uninstall_phase(host: Host, before: Mapping[str, str], report: Report) -> None:
    """Section 4 in order, inside one host session: the uninstall, what it
    must have taken and what must have survived it, a second uninstall that
    changes nothing, the reinstall, what it must bring back, and a second
    setup that changes nothing.

    `before` is `pre_uninstall`'s digest set. Without a reading for every
    entry it compares, each comparison afterwards would pass on nothing, so
    the phase refuses before it changes the host. It refuses as well when a
    thing the reinstall must bring back does not read right now, with romper
    installed: that readback could never pass.

    From the first uninstall on, whatever goes wrong is followed by the setup:
    the host is somebody's desktop, and a missing verdict costs less than it.
    """
    blank = sorted(
        entry.name
        for entry in GONE + KEPT + RESTORED
        if before.get(entry.name, UNREAD) == UNREAD
        or (entry.want in (SAME, STILL) and before[entry.name] == ABSENT)
    )
    if blank:
        raise ProofError(
            "nothing was read before the uninstall for: " + ", ".join(blank)
        )
    unread = sorted(
        entry.name
        for entry in RESTORED
        if entry.want != SAME and before[entry.name] != entry.want
    )
    if unread:
        raise ProofError(
            "installed, and yet it does not read as installed: " + ", ".join(unread)
        )
    settled: dict[str, str] = {}
    try:
        report.add("uninstall command", Verdict.PASS, host.uninstall())
        settled = readings(host, GONE + KEPT)
        _judge_gone(report, "uninstall", before, settled)
        _judge_kept(
            report, "uninstall", KEPT, _wanted(KEPT, before, {}), settled, before
        )
        report.add("second uninstall command", Verdict.PASS, host.uninstall())
        again = readings(host, GONE + KEPT)
        _unchanged(report, "second uninstall", GONE + KEPT, settled, again)
    except Exception as error:  # noqa: BLE001 - whatever it is, the setup must run
        said = f"stopped: {_reason(error)}; the setup ran next"
        report.add("uninstall", Verdict.FAIL, said)
    try:
        report.add("setup command", Verdict.PASS, host.setup())
    except FAILURES as error:
        raise ProofError(
            f"the setup failed ({_reason(error)}), and romper may be off this "
            f"host: {host.way_back}"
        ) from error
    back = readings(host, KEPT + RESTORED)
    _judge_kept(
        report,
        "reinstall",
        KEPT + RESTORED,
        _wanted(KEPT + RESTORED, before, settled),
        back,
        before,
    )
    report.add("second setup command", Verdict.PASS, host.setup())
    _unchanged(
        report, "second setup", KEPT + RESTORED, back, readings(host, KEPT + RESTORED)
    )


def surviving_token(remote: Remote, report: Report) -> None:
    """A bearer minted before the uninstall still reads this host's runs over
    the tailnet: the token store survived and the new service reads it."""
    answer = remote.call("list", {})
    report.add(
        "surviving token",
        Verdict.PASS if answer.ok else Verdict.FAIL,
        f"the token minted before the uninstall read the runs: {_said(answer)}",
    )


def _left_resumable(run: Mapping[str, object]) -> bool:
    """What stopping the daemon must leave of a run that was active. A turn
    that met its own time limit leaves the same state, so the last turn has to
    name the stop."""
    return (
        run.get("state") == "interrupted"
        and run.get("resumable") is True
        and run.get("snapshot_status") == "verified"
        and run["turns"][-1]["reason"] == DAEMON_RESTART
    )


def finished_recording(remote: Remote) -> Mapping[str, object]:
    """The newest finished recording a completed run left. Its run is the one
    whose history is read through the service on both sides."""
    for run in _body(remote.call("list", {}))["runs"]:
        if run["state"] == "completed":
            fields = {"run_id": run["run_id"]}
            for held in _body(remote.call("artifacts", fields))["artifacts"]:
                if held["state"] == artifacts.STATE_COMPLETE:
                    return held
    raise ProofError(
        f"no completed run of {REPO} has a finished recording: run this drive "
        "without --uninstall-reinstall first"
    )


def history(remote: Rest, recording: Mapping[str, object]) -> dict[str, str]:
    """What the service says of the runs it has, and of one completed run: its
    revision, tree and state, its events, its diff, and the bytes of its
    recording. A digest of each, so no content reaches the report. A list ends
    at its 500 newest runs, so the drive makes its own run before it asks."""
    fields = {"run_id": recording["run_id"]}
    run = _body(remote.call("get", fields))
    named = {**fields, "artifact_id": recording["artifact_id"]}
    fetched = _body(remote.route(ARTIFACT_ROUTE, named))["sha256"]
    if fetched != recording["sha256"]:
        raise ProofError("a recording's bytes are not the ones its listing names")
    page = _body(remote.call("events", {**fields, "after_seq": 0, "limit": 1000}))
    if not page["events"] or page["has_more"]:
        raise ProofError("a completed run's events did not come back whole")
    runs = _body(remote.call("list", {}))["runs"]
    said = {
        "list": sorted(one["run_id"] for one in runs),
        "run": [run["state"], run["revision_sha"], run["tree_sha"]],
        "events": page["events"],
        "diff": _body(remote.call("diff", fields)),
        "recording": fetched,
    }
    return {
        name: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        for name, value in said.items()
    }


def surviving_history(
    remote: Rest,
    recording: Mapping[str, object],
    before: Mapping[str, str],
    report: Report,
) -> None:
    now = history(remote, recording)
    moved = sorted(name for name in before if now[name] != before[name])
    report.add(
        "surviving history",
        Verdict.FAIL if moved else Verdict.PASS,
        "of the runs from before the uninstall, "
        + (
            f"the reinstalled service answers another {', '.join(moved)}"
            if moved
            else f"it answers the same {', '.join(before)}"
        ),
    )


def resumes_after_reinstall(
    remote: Remote, host: Host, run_id: str, report: Report
) -> None:
    """The run the uninstall found active settled interrupted, and resumes on
    the worktree and the snapshot that survived it."""
    run = _body(remote.call("get", {"run_id": run_id}))
    said = f"the run active before the uninstall settled {run.get('state')}"
    if not _left_resumable(run):
        report.add("surviving resume", Verdict.FAIL, said)
        return
    whole, then = resumes(remote, host, run_id)
    report.add(
        "surviving resume",
        Verdict.PASS if whole else Verdict.FAIL,
        f"{said}, and {then}",
    )


# Mint one run token in a host terminal and print its bearer only once the
# host's own token records authenticate it, as mcp_smoke mints a desktop one.
MINT = """
import os, pty, re, select, subprocess, sys, time
from romper.runs.layout import RunsLayout
from romper.runs.tokens import RunsTokens
name, scopes, repo = sys.argv[1:4]
master, slave = pty.openpty()
argv = ['/opt/romper/bin/romper', 'run', 'token', 'add', name, '--scope', scopes]
p = subprocess.Popen([*argv, '--repo', repo], stdin=slave, stdout=slave, stderr=slave)
os.close(slave)
raw = bytearray()
try:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and p.poll() is None:
        if select.select([master], [], [], 0.1)[0]:
            try:
                raw.extend(os.read(master, 65536))
            except OSError:
                break
    if p.wait(timeout=2):
        raise SystemExit(1)
    layout = RunsLayout.host()
    try:
        tokens = RunsTokens(layout)
        for candidate in re.findall(rb'[A-Za-z0-9_-]{43,}', raw):
            grant = tokens.authenticate(candidate.decode())
            if grant is not None and grant.name == name:
                sys.stdout.write(candidate.decode())
                break
        else:
            raise SystemExit(1)
    finally:
        layout.close()
finally:
    if p.poll() is None:
        p.terminate()
        p.wait(timeout=5)
    os.close(master)
"""
URL = """
import json, subprocess
from romper import config
from romper.provision import host, tailscale
name = tailscale.tailnet_name(tailscale.status(subprocess.run))
port = config.load(host.SETTINGS).runs_https_port
print(json.dumps({"url": f"https://{name}:{port}"}))
"""
# The drive's run tokens: what each record grants, and the one repository.
RUN_TOKENS: dict[str, tuple[frozenset[str], str]] = {
    "owner": (
        frozenset({"runs:read", "runs:create", "runs:steer", "runs:stop"}),
        REPO,
    ),
    "other": (frozenset({"runs:read"}), OTHER_REPO),
    "publisher": (frozenset({"runs:publish"}), REPO),
    "revoked": (frozenset({"runs:read"}), REPO),
}
# Desktop tokens the run gate must refuse: one per scope `romper token add`
# takes, labelled by its last scope ("mcp,mcp:exec" is the exec token).
DESKTOP_SCOPES = {scope.rsplit(",", 1)[-1]: scope for scope in desktop_tokens.SCOPES}


def mint(host: Host, name: str, scopes_: frozenset[str], repo: str) -> str:
    """One run token's bearer, from `run token add` in a host terminal."""
    host.calls.add("run token add")
    return host.python(MINT, name, ",".join(sorted(scopes_)), repo).decode()


def needs_fixture(host: Host) -> None:
    """Refuse a host where the drive's agent has its own worker. Every run
    here is meant for romper's fixture: a real agent would neither hold at the
    gate nor work for free."""
    [listed] = [a for a in host.cli("run", "agents")["agents"] if a["agent"] == AGENT]
    if listed["worker"] != "fixture":
        raise ProofError(f"{AGENT} runs its own worker here; put it on the fixture")


def service_phase(host: Host, url: str, report: Report) -> None:
    """The unit is active, and the endpoint `run serve status` says romper
    published is the address this drive calls."""
    code, _ = host.attempt(["systemctl", "is-active", SERVICE])
    report.add(
        "service unit",
        Verdict.FAIL if code else Verdict.PASS,
        f"{SERVICE} {'is not active' if code else 'is active'}",
    )
    served = host.cli("run", "serve", "status")
    same = served["published"] is True and served["endpoint"].rstrip("/") == url
    report.add(
        "service endpoint",
        Verdict.PASS if same else Verdict.FAIL,
        f"published {served['published']}, "
        + ("at" if same else "not at")
        + " the address this drive calls",
    )


def cli_phase(cli: Remote, rest: Remote, report: Report) -> None:
    """The lifecycle through the `romper run` commands on a run of its own,
    then every read of that settled run by command and by route: one run, one
    answer. The host's own list holds every repository, so it is asked for
    the one the token reaches."""
    run_id, answers = lifecycle(cli)
    for move in LIFECYCLE:
        answer = answers[move.step]
        report.add(
            f"cli {move.step}",
            Verdict.PASS if answer.ok else Verdict.FAIL,
            f"{step(move.step).commands[0]} answered {_said(answer)}",
        )
    for name in READS:
        fields = {} if name in WHOLE_HOST else {"run_id": run_id}
        command = _body(cli.call(name, {"repo": REPO} if name == "list" else fields))
        route = _body(rest.call(name, fields))
        report.add(
            f"cli {name}",
            Verdict.PASS if command == route else Verdict.FAIL,
            f"{step(name).commands[0]} and the route "
            + ("agree" if command == route else "differ"),
        )


def credential_phase(host: Host, rest: Remote, report: Report) -> None:
    """`run credential status` and the agent list say one thing of the
    credential the drive's agent has. Neither says what it is."""
    said = host.cli("run", "credential", "status", AGENT)
    [listed] = [
        one for one in _body(rest.call("agents", {}))["agents"] if one["agent"] == AGENT
    ]
    same = said == {"agent": AGENT, "credential": listed["credential"]}
    report.add(
        "credential status",
        Verdict.PASS if same else Verdict.FAIL,
        f"the command says {said['credential']}, the agent list {listed['credential']}",
    )


# The tokens the host still accepts whose name starts with one text, out of
# both of its stores.
LIVE_TOKENS = """
import json, sys
from romper.mcp.tokens import Tokens
from romper.runs.layout import RunsLayout
from romper.runs.tokens import RunsTokens
layout = RunsLayout.host()
try:
    names = [grant.name for grant in RunsTokens(layout).grants()]
finally:
    layout.close()
names += Tokens().names()
print(json.dumps(sorted(name for name in names if name.startswith(sys.argv[1]))))
"""


def revoke_all(host: Host, revokes: list[list[str]], prefix: str, report: Report):
    """Make each revoke on its own, so one that hangs keeps no other token
    live, and hold the result to what the host's own records still accept."""
    for argv in revokes:
        with contextlib.suppress(*FAILURES):
            host.attempt(argv)
    try:
        live = json.loads(host.python(LIVE_TOKENS, prefix))
    except FAILURES:
        verdict = Verdict.FAIL
        said = f"the host did not say which tokens named {prefix} it still accepts"
    else:
        verdict = Verdict.FAIL if live else Verdict.PASS
        said = f"{len(revokes) - len(live)} of {len(revokes)} proof tokens revoked"
        said += f", still accepted: {', '.join(live)}" if live else ""
    report.add("cleanup tokens", verdict, said)


# How romper's firewall table names the egress plan it was made from.
PLAN_COMMENT = "romper-egress-plan sha256:"


def isolation_phase(host: Host, report: Report) -> None:
    """The firewall table the kernel holds was made from the way out this
    host's settings plan for a worker: it names the plan's own digest. What
    the rules stop and let through is `tests/runs_host_proof.py --egress`."""
    plan = json.loads(host.command(["sudo", "-n", ROMPER, "run", "egress-plan"]))
    table = ["sudo", "-n", "nft", "-j", "list", "table", "inet", "romper"]
    loaded = [
        one["table"].get("comment")
        for one in json.loads(host.command(table))["nftables"]
        if "table" in one
    ]
    same = loaded == [f"{PLAN_COMMENT}{plan['digest']}"]
    report.add(
        "isolation plan",
        Verdict.PASS if same else Verdict.FAIL,
        "the loaded firewall table names "
        + ("the plan" if same else "a plan other than the one")
        + " `run egress-plan` prints",
    )


# The newest run's row, and of the runs after one row: how many have not
# settled, how many events they have of the types a receiver asked for, and how
# the deliveries of those stand.
DELIVERIES = """
import json, sqlite3, sys
conn = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
# One moment for all four answers: a run may settle between two of them.
conn.execute("BEGIN")
[last] = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM runs").fetchone()
sent = conn.execute(
    "SELECT o.state, COUNT(*) FROM webhook_outbox o"
    " JOIN runs r ON r.run_id = o.run_id WHERE r.rowid > ? GROUP BY o.state",
    (int(sys.argv[2]),),
).fetchall()
asked = conn.execute(
    "SELECT e.type FROM events e JOIN runs r ON r.run_id = e.run_id"
    " WHERE r.rowid > ?",
    (int(sys.argv[2]),),
).fetchall()
due = sum(kind in sys.argv[3:] for [kind] in asked)
[live] = conn.execute(
    "SELECT COUNT(*) FROM runs WHERE rowid > ?"
    " AND state NOT IN ('completed', 'interrupted', 'stopped', 'failed')",
    (int(sys.argv[2]),),
).fetchone()
print(json.dumps({"last": last, "live": live, "sent": dict(sent), "due": due}))
"""


def webhook_phase(host: Host, last_run: int, report: Report) -> None:
    """How the deliveries of the drive's own runs stand, which are the runs
    after `last_run`: every event the receiver asked for, each delivered. A stop
    is answered before its run settles, and an event is queued after it is
    written, so the check waits for both.
    With no receiver or no key nothing can be delivered: the host lacks it, and
    the check is BLOCKED."""
    now = host.cli("run", "webhook", "status")
    if not (now["configured"] and now["signed"]):
        report.add(
            "webhooks",
            Verdict.BLOCKED,
            f"receiver configured {now['configured']}, signing key {now['signed']}",
        )
        return
    ours = (DELIVERIES, DATABASE, str(last_run), *now["events"])
    stand = _until(
        lambda: json.loads(host.python(*ours)),
        lambda stand: (
            not stand["live"]
            and sum(stand["sent"].values()) >= stand["due"]
            and not stand["sent"].get("pending")
        ),
    )
    sent, due = stand["sent"], stand["due"]
    whole = due and not stand["live"] and sent == {"delivered": due}
    report.add(
        "webhooks",
        Verdict.PASS if whole else Verdict.FAIL,
        f"of {due} events of the drive's own runs {sent.get('delivered', 0)} "
        f"delivered, {sent.get('failed', 0)} failed, {sent.get('pending', 0)} waiting, "
        f"{stand['live']} runs not settled",
    )


def coverage(calls: Iterable[str], report: Report) -> None:
    """The table's own claim, held: every surface a step names was called."""
    missing = uncalled(calls)
    report.add(
        "every step called",
        Verdict.INCONCLUSIVE if missing else Verdict.PASS,
        f"never called: {', '.join(missing)}"
        if missing
        else "each tool, route, command and event type of the table was reached",
    )


# systemd's own name for "this unit has started", in every journal entry of it.
UNIT_STARTED = "39f53479d3a045ac8e11786248231fbf"


def _journal(host: Host, *asked: str) -> list[str]:
    code, said = host.attempt(["sudo", "-n", "journalctl", *asked])
    if code:
        raise ProofError("the host's journal did not answer")
    return said.decode().splitlines()


def journal_end(host: Host) -> str:
    """Where the host's journal ends now."""
    [last] = _journal(host, "--quiet", "--lines=0", "--show-cursor")
    return last.removeprefix("-- cursor: ")


def workers_started(host: Host, since: str) -> list[str]:
    """The scope of every worker started after `since`, once for each start.
    The journal keeps the start of a worker that is done."""
    _journal(host, "--sync")
    fields = "--output-fields=UNIT,MESSAGE_ID"
    asked = ["--quiet", "--output=json", fields, f"--after-cursor={since}"]
    entries = map(json.loads, _journal(host, *asked, "--unit=romper-run-*.scope"))
    return [one["UNIT"] for one in entries if one.get("MESSAGE_ID") == UNIT_STARTED]


def one_worker(
    rest: Remote, host: Host, run_id: str, since: str, report: Report
) -> None:
    """Of the workers started since the key was first used, the replayed run's
    own first turn is the only one with this key's prompt. Other runs may start
    at any time, one whose create lost its answer too."""

    def asked(run: object) -> object:
        return run["turns"][0]["prompt"]["sha256"]

    prompt = asked(wait_for(rest, run_id, frozenset({"running"})))
    started = []
    for unit in workers_started(host, since):
        named = scopes.RUN_SCOPE_RE.fullmatch(unit)["run_id"]
        answer = rest.call("get", {"run_id": named})
        # A run of a repository this token may not read is none of this key's.
        if answer.status != 403 and asked(_body(answer)) == prompt:
            started.append(unit)
    report.add(
        "idempotency worker",
        Verdict.PASS if started == [scopes.unit_name(run_id, 1)] else Verdict.FAIL,
        f"{len(started)} workers started for one key used twice",
    )


def idempotency_phase(rest: Remote, host: Host, report: Report) -> None:
    """One key replayed names one run and starts one worker; the same key with
    a changed prompt is refused with 409."""
    since = journal_end(host)
    key = f"proof-{uuid.uuid4().hex}"
    prompt = f"{PROMPT} {key}"
    fields = {"repo": REPO, "agent": AGENT, "prompt": prompt, "idempotency_key": key}
    first = rest.call("create", fields)
    run_id = _body(first)["run_id"]
    try:
        again = rest.call("create", fields)
        changed = rest.call("create", {**fields, "prompt": prompt + " changed"})
        # The run goes on between the two, so its state is not compared.
        replayed = again.ok and again.body["replayed"] is True
        replayed = replayed and again.body["run_id"] == run_id
        report.add(
            "idempotency replay",
            Verdict.PASS if replayed and not first.body["replayed"] else Verdict.FAIL,
            f"first {first.status}, replay {again.status} names "
            + ("the same run" if replayed else "another answer"),
        )
        conflict = _said(changed) == "409 idempotency_conflict"
        report.add(
            "idempotency conflict",
            Verdict.PASS if conflict else Verdict.FAIL,
            f"changed prompt answered {_said(changed)}",
        )
        one_worker(rest, host, str(run_id), since, report)
    finally:
        stop_all(rest, [run_id])


def _phase(report: Report, name: str, work: Callable[[], object]) -> None:
    """Run one phase, so a failure in it cannot mask the phases after it."""
    try:
        work()
    except FAILURES as error:
        report.add(name, Verdict.FAIL, f"stopped: {_reason(error)}")


def drive(host: Host, out: Path, report: Report) -> None:
    """Mint the proof tokens, run each phase over the tailnet, and revoke
    every token the drive made. A surface the table names and no phase
    reached leaves the proof INCONCLUSIVE, never PASS."""
    needs_fixture(host)
    prefix = f"proof-{uuid.uuid4().hex[:8]}"
    minted: list[list[str]] = []
    bearers: dict[str, str] = {}
    try:
        for label, (scopes_, repo) in RUN_TOKENS.items():
            name = f"{prefix}-{label}"
            minted.append(["sudo", "-n", ROMPER, "run", "token", "revoke", name])
            bearers[label] = mint(host, name, scopes_, repo)
        for label, scope in DESKTOP_SCOPES.items():
            name = f"{prefix}-{label.replace(':', '-')}"
            minted.append(["sudo", "-n", ROMPER, "token", "revoke", name])
            bearers[label] = create_token(host, name, scope)
        for bearer in bearers.values():
            report.withhold(bearer)
        host.command(minted[list(RUN_TOKENS).index("revoked")])
        names = {one["name"] for one in host.cli("run", "token", "list")["tokens"]}
        listed = {name for name in names if name.startswith(prefix)}
        good = listed == {f"{prefix}-{one}" for one in RUN_TOKENS if one != "revoked"}
        report.add(
            "tokens",
            Verdict.PASS if good else Verdict.FAIL,
            f"{len(bearers)} proof tokens minted in a host terminal; the list "
            f"{'holds' if good else 'does not hold'} each run token but the revoked",
        )
        last_run = json.loads(host.python(DELIVERIES, DATABASE, "0"))["last"]
        url = json.loads(host.python(URL))["url"]
        _phase(report, "service", lambda: service_phase(host, url, report))
        with httpx.Client(base_url=url, timeout=60, trust_env=False) as http:

            def pair(authorization: str | None) -> tuple[Remote, Remote]:
                return (
                    Rest(http, authorization, host.calls),
                    Mcp(http, authorization, host.calls),
                )

            owner = pair(f"Bearer {bearers['owner']}")
            tokens = {
                label: Token(
                    scopes_, frozenset({repo}), *pair(f"Bearer {bearers[label]}")
                )
                for label, (scopes_, repo) in RUN_TOKENS.items()
                if label != "revoked"
            }
            bad = {
                "missing": pair(None),
                "malformed": pair("Bearer two words"),
                "revoked": pair(f"Bearer {bearers['revoked']}"),
                **{s: pair(f"Bearer {bearers[s]}") for s in DESKTOP_SCOPES},
            }
            _phase(report, "cli", lambda: cli_phase(Cli(host), owner[0], report))
            settled: dict[str, str] = {}
            _phase(
                report, "parity", lambda: settled.update(run=dual_drive(*owner, report))
            )
            if run_id := settled.get("run"):
                run = _body(owner[0].call("get", {"run_id": run_id}))
                _phase(
                    report,
                    "auth",
                    lambda: judge(report, "auth", auth_probes(owner, bad, run_id)),
                )
                _phase(
                    report,
                    "scope",
                    lambda: judge(report, "scope", scope_probes(tokens, run)),
                )
            _phase(
                report, "events", lambda: event_phase(owner[0], owner[1], host, report)
            )
            fetchers = {
                "owner": owner[0],
                "other repo": tokens["other"].rest,
                "no token": bad["missing"][0],
            }
            _phase(
                report,
                "recording",
                lambda: recording_phase(Cli(host), fetchers, host, report),
            )
            _phase(
                report, "credential", lambda: credential_phase(host, owner[0], report)
            )
            _phase(report, "isolation", lambda: isolation_phase(host, report))
            _phase(
                report, "idempotency", lambda: idempotency_phase(owner[0], host, report)
            )
            _phase(
                report,
                "concurrency",
                lambda: concurrency_phase(owner[0], Cli(host), host, report),
            )
            _phase(report, "restart", lambda: restart_phase(owner[0], host, report))
            _phase(
                report,
                "webhooks",
                lambda: webhook_phase(host, last_run, report),
            )
    finally:
        bearers.clear()
        revoke_all(host, minted, prefix, report)
    coverage(host.calls, report)


def pinned_files() -> dict[str, str]:
    """Every file a setup from nothing downloads, by its address, with the
    digest romper pinned for it: the installer's own, the apps this checkout's
    settings name, and Hermes, whose runtime the runs are given whatever the
    apps are. A package stays through an uninstall, so a `.deb` is not one."""
    versions = dict(
        line.split("=", 1)
        for line in (CHECKOUT / "remote/versions.env").read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )
    settings = config.load(CHECKOUT / "romper.toml")
    files: dict[str, str] = {}
    for script in sorted((CHECKOUT / "remote").rglob("*.sh")):
        if script.name == "70-backup.sh" and settings.backup is None:
            continue
        for url, digest in re.findall(
            r'fetch "(https://[^"]+)" \\\n\s+"\$(\w+)"', script.read_text()
        ):
            if "deb" not in url:
                url = re.sub(r"\$\{?(\w+)\}?", lambda name: versions[name[1]], url)
                files[url] = versions[digest]
    recipes = catalog.load(CHECKOUT / "catalog")
    apps = recipes if settings.apps is None else settings.apps
    for name in {"hermes", *apps}:
        recipe = recipes[name]
        for one in (recipe.source.download, *(e.download for e in recipe.extras)):
            if one and one.url and one.sha256 and not one.url.endswith(".deb"):
                files[one.url] = one.sha256
    return files


def fetches(url: str) -> tuple[str, ...]:
    """The host downloads one file, keeps nothing of it and says its digest."""
    program = 'set -o pipefail; curl -fsSL --max-time 170 "$1" | sha256sum'
    return ("bash", "-c", program, "-", url)


def can_come_back(host: Host, report: Report) -> None:
    """Refuse an uninstall that this host could not undo. The setup before it
    finds uv and every app installed and downloads none of them again."""
    files = pinned_files()
    lost = []
    for url, digest in files.items():
        try:
            code, said = host.attempt(list(fetches(url)))
        except (OSError, subprocess.SubprocessError):
            code, said = 1, b""
        if code or said.split()[0].decode() != digest:
            lost.append(url)
    if lost:
        raise ProofError(
            "a setup from nothing could not download these as romper pinned them: "
            + ", ".join(sorted(lost))
        )
    report.add(
        "files a setup downloads",
        Verdict.PASS,
        f"{len(files)} are there with the digest romper pinned",
    )


def uninstall_drive(host: Host, out: Path, report: Report) -> None:
    """Section 4's phase, and the readbacks that need a bearer and a run from
    before the uninstall.

    Everything that can refuse does so first. The setup is one of those: it is
    the way back, so it has to work on this host, from this checkout, today.
    Then the bearer is minted, so what reads the runs after the reinstall is a
    token the uninstall could have taken and did not, and it is revoked
    however the phase ends. One run is running when the phase starts: the
    uninstall stops the daemon under it, which must settle it resumable and
    leave no worker behind.
    """
    needs_fixture(host)
    # `romper apps expected` needs the installed CLI, which this phase takes
    # away, so the session must already hold the saved file (section 4).
    if os.environ.get("reuse_expected") != "1":
        raise ProofError(
            "the host session must set reuse_expected=1 before the uninstall"
        )
    only_ours(host)
    can_come_back(host, report)
    # The setup stops the run service before it downloads anything, so from
    # here on the operator may need this, and the host may not answer.
    print(f"The setup starts. If this stops: {host.way_back}", file=sys.stderr)
    report.add("setup before the uninstall", Verdict.PASS, host.setup())
    # It installed the checkout's settings, which may name another worker.
    needs_fixture(host)
    name = f"proof-{uuid.uuid4().hex[:8]}-survivor"
    revoke = ["sudo", "-n", ROMPER, "run", "token", "revoke", name]
    try:
        bearer = mint(host, name, *RUN_TOKENS["owner"])
        report.withhold(bearer)
        url = json.loads(host.python(URL))["url"]
        with httpx.Client(base_url=url, timeout=60, trust_env=False) as http:
            remote = Rest(http, f"Bearer {bearer}", host.calls)
            recording = finished_recording(remote)
            fields = {"repo": REPO, "agent": AGENT, "prompt": PROMPT}
            run_id = str(_body(remote.call("create", fields))["run_id"])
            try:
                wait_for(remote, run_id, frozenset({"running"}))
                told = history(remote, recording)
                before = pre_uninstall(host)
                only_ours(host, [run_id])
                # The fixture gives a held turn up after three minutes.
                now = _body(remote.call("get", {"run_id": run_id}))["state"]
                if now != "running":
                    raise ProofError(
                        "the run left active is not running any more: the readings "
                        "took longer than its turn"
                    )
                uninstall_phase(host, before, report)
                _phase(
                    report, "surviving token", lambda: surviving_token(remote, report)
                )
                _phase(
                    report,
                    "surviving history",
                    lambda: surviving_history(remote, recording, told, report),
                )
                _phase(
                    report,
                    "surviving resume",
                    lambda: resumes_after_reinstall(remote, host, run_id, report),
                )
            finally:
                stop_all(remote, [run_id])
    finally:
        revoke_all(host, [revoke], name, report)


def setup_drive(host: Host, out: Path, report: Report) -> None:
    """The way back of a host that has no SSH to itself: the setup alone."""
    report.add("setup command", Verdict.PASS, host.setup())


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("host", nargs="?", metavar="HOST", help="SSH destination")
    parser.add_argument(
        "--local", action="store_true", help="drive this machine without SSH"
    )
    only = parser.add_mutually_exclusive_group()
    only.add_argument(
        "--setup",
        action="store_true",
        help="install this checkout and stop, which brings romper back after an "
        "uninstall that was cut off",
    )
    only.add_argument(
        "--uninstall-reinstall",
        action="store_true",
        help="uninstall romper and install it again, and read back what "
        "must be gone, what must survive and what must come back. It stops "
        "the desktop for minutes, so the operator asks for it by name.",
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="new private evidence directory"
    )
    args = parser.parse_args()
    if args.local == (args.host is not None):
        parser.error("name a host or pass --local, not both")
    os.umask(0o077)
    try:
        args.out.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        parser.error("--out names a directory that exists: every drive takes a new one")
    report = Report()
    phase = drive
    if args.setup:
        phase = setup_drive
    elif args.uninstall_reinstall:
        phase = uninstall_drive
    try:
        phase(
            Host(None if args.local else args.host, evidence=args.out),
            args.out,
            report,
        )
    except FAILURES as error:
        # The facts carry types, statuses and errno values, never a message.
        details = args.out / "failure-details.json"
        details.write_text(json.dumps(failure_details(error)))
        details.chmod(0o600)
        report.add(
            "drive",
            Verdict.FAIL,
            f"stopped: {_reason(error)}; live runs proof incomplete",
        )
    return report.write(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
