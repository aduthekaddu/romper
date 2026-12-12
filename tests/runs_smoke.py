"""[mac] Drive the installed run service and read every claim back over SSH.

Slice 3F's one driver: the twelve MCP tools and every REST and SSE route of
`romper-runs.service`, the `romper run` commands, and the readbacks of 3B to
3E, against one deployed revision.

    [mac]  uv run --locked python tests/runs_smoke.py HOST --out DIR
    [host] uv run --locked python tests/runs_smoke.py --local --out DIR

With HOST every host command runs through `ssh HOST`; with --local it runs on
this machine, for a host that verifies itself and has no SSH to itself.

The steps are a table. Each one names the tools, routes, commands and event
types it drives, and those names are checked against what the code serves, so
a surface added later fails `tests/test_runs_proof.py` until a step drives it
or, for a command, `COMMAND_SKIPS` says why the drive leaves it alone.

Raw readbacks stay in --out, mode 0700. `result.txt` and the printed report
carry one verdict line per check, with every tailnet name, address, bearer,
email and home path replaced by a placeholder, so they can be published.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from textwrap import dedent
from typing import Protocol

import httpx
from mcp_smoke import PYTHON, ProofError, failure_details

from romper import cli
from romper.provision import ssh
from romper.runs import mcp_tools, scopes, server, sse, store
from romper.runs.errors import error_status
from romper.runs.transitions import SETTLED_RUN_STATES, STEER_DELIVERY

ROMPER = "/opt/romper/bin/romper"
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
    # `run daemon` is the unit's ExecStart, so every other step talks to it.
    Step("service", commands=("run daemon", "run serve status")),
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
    Step("agents", commands=("run agents", "run credential status")),
    Step("webhooks", commands=("run webhook status",)),
    # The in-sandbox probes are judged against the plan the firewall enforces.
    Step("isolation", commands=("run egress-plan",)),
    # `romper uninstall` runs `run serve disable` before it removes the unit.
    Step("uninstall", commands=("run serve disable",)),
)

# The `romper run` leaves the drive does not run, each with its reason.
COMMAND_SKIPS: dict[str, str] = {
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
        """Write `result.txt`, print it, and answer the exit code: 0 only when
        every check passed."""
        text = self.text()
        result = out / "result.txt"
        result.write_text(text)
        result.chmod(0o600)
        print(text, end="")
        return 0 if self.passed() else 1


class Host:
    """The installed host, over SSH or, with no target, this machine."""

    def __init__(self, target: str | None, *, evidence: Path):
        self.remote = None if target is None else ssh.Remote(target)
        self.evidence = evidence

    def command(self, argv: list[str]) -> bytes:
        """Run one command and answer its stdout. Stdout can carry a bearer, so
        only a failed command's stderr is kept, privately."""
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

    def python(self, source: str, *args: str) -> bytes:
        """Run Python as root with the installed romper importable."""
        return self.command(["sudo", "-n", PYTHON, "-c", dedent(source), *args])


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


REPO = "scratch"
OTHER_REPO = "other"
AGENT = "codex"
# What REST sends that the step's tool does not take: a steer is a message
# with the steer delivery.
REST_FIELDS: dict[str, dict[str, object]] = {"steer": {"delivery": STEER_DELIVERY}}


class Rest:
    """The REST routes, as a tailnet client calls them."""

    def __init__(self, http: httpx.Client, authorization: str | None):
        self.http = http
        self.headers = {} if authorization is None else {"Authorization": authorization}

    def call(self, name: str, fields: Mapping[str, object]) -> Answer:
        return self.route(step(name).routes[0], {**REST_FIELDS.get(name, {}), **fields})

    def route(self, route: str, fields: Mapping[str, object]) -> Answer:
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

    def __init__(self, http: httpx.Client, authorization: str | None):
        self.http = http
        self.headers = {"Accept": self.ACCEPT}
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
        answer = self.rpc("tools/call", {"name": name, "arguments": dict(arguments)})
        if not answer.ok:
            return answer
        [content] = answer.body["content"]
        body = json.loads(content["text"])
        if answer.body.get("isError"):
            return Answer(error_status(body["code"]), body)
        return Answer(200, body)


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
READS: tuple[str, ...] = ("list", "get", "events", "diff", "artifacts")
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
        agree = rest == mcp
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
        fields = {} if name == "list" else {"run_id": run_id}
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
    `run events` over SSH. All four must join to one seq order."""
    run_id = str(
        _body(rest.call("create", {"repo": REPO, "agent": AGENT, "prompt": PROMPT}))[
            "run_id"
        ]
    )
    first, end = read_stream(rest, run_id, hang_up=HANG_UP_AFTER)
    mid_run = _body(rest.call("get", {"run_id": run_id}))["state"] not in (
        SETTLED_RUN_STATES
    )
    second: list[dict] = []
    if end is None:
        second, end = read_stream(rest, run_id, last_event_id=first[-1]["seq"])

    def paged(remote: Remote) -> Callable[[int, int], Mapping]:
        return lambda after, limit: _body(
            remote.call(
                "events", {"run_id": run_id, "after_seq": after, "limit": limit}
            )
        )

    def by_cli(after: int, limit: int) -> Mapping:
        return host.cli(
            *step("events").commands[0].split(),
            run_id,
            "--after-seq",
            str(after),
            "--limit",
            str(limit),
        )

    joined = join_events(
        {
            "rest page": page_events(paged(rest)),
            "mcp page": page_events(paged(mcp)),
            "stream": first + second,
            "cli": page_events(by_cli),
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


def concurrency_phase(rest: Remote, host: Host, report: Report) -> None:
    """One run more than the host allows at once: the limit run with a scope
    and a worktree each, and the last one queued behind the limit."""
    limit, blocked_by = concurrency_limit(host)
    fields = {"repo": REPO, "agent": AGENT, "prompt": PROMPT}
    run_ids: list[str] = []
    try:
        for _ in range(limit + 1):
            run_ids.append(str(_body(rest.call("create", fields))["run_id"]))
        runs = _until(
            lambda: [_body(rest.call("get", {"run_id": r})) for r in run_ids],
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
            if len(worktrees) == len(running) and None not in worktrees and all(active)
            else Verdict.FAIL,
            f"{len(worktrees)} distinct worktrees, {sum(active)} of "
            f"{len(units)} scopes active",
        )
    finally:
        for run_id in run_ids:
            rest.call("stop", {"run_id": run_id})


def drive(host: Host, out: Path, report: Report) -> None:
    """Run each step against the host. A step that makes no call yet is
    INCONCLUSIVE, never PASS."""
    for step in STEPS:
        report.add(step.name, Verdict.INCONCLUSIVE, "no calls yet")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("host", nargs="?", metavar="HOST", help="SSH destination")
    parser.add_argument(
        "--local", action="store_true", help="drive this machine without SSH"
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="private evidence directory"
    )
    args = parser.parse_args()
    if args.local == (args.host is not None):
        parser.error("name a host or pass --local, not both")
    os.umask(0o077)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.out.chmod(0o700)
    report = Report()
    try:
        drive(
            Host(None if args.local else args.host, evidence=args.out),
            args.out,
            report,
        )
    except FAILURES as error:
        # The facts carry types, statuses and errno values, never a message.
        details = args.out / "failure-details.json"
        details.write_text(json.dumps(failure_details(error)))
        details.chmod(0o600)
        reason = str(error) if isinstance(error, ProofError) else type(error).__name__
        report.add(
            "drive", Verdict.FAIL, f"stopped: {reason}; live runs proof incomplete"
        )
    return report.write(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
