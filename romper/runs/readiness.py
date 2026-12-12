"""Whether a real coding agent could run on this root, and why not.

`romper run agents` answers for each agent: the worker its runs would use, the
version of the binary behind it, which kind of credential this root holds, and
either `ready` or every prerequisite that is missing. `create` asks the same
question before it stores anything, so a run that could never start is refused
where the operator asked for it rather than failing minutes later.

Readiness checks the worker setting, the pinned files and their digests,
the stored credential, the egress plan and the sandbox. The probe runs
the pinned binary inside the sandbox, as the run account, without a run
directory. An API key probe uses an empty network namespace and hands the
key over stdin. An account probe gets the worker's egress and a copy of
the account file in its private Codex home. The shared credential lock
keeps a probe from handing over a credential after `clear` returns.
"""

import hashlib
import hmac
import os
import selectors
import stat
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

from romper import apps, catalog
from romper.runs import (
    AGENTS,
    CODEX_WORKER,
    COMMAND_WORKERS,
    FIXTURE_WORKER,
    AgentConfig,
    RunError,
    RunsConfig,
    credentials,
    egress,
    launcher,
)
from romper.runs.adapters import ADAPTERS, SIGNAL_FIXTURE, adapter_for, hermes
from romper.runs.adapters.base import (
    AdapterSpec,
    BoundData,
    ProbeContext,
    Transport,
    capability_words,
    credential_target,
)
from romper.runs.adapters.codex import _close_stream, _reap_process_group
from romper.runs.layout import RunsLayout, RunsMode

# The largest pinned binary romper will hash before it refuses to judge it.
# The pinned Codex is 283 MiB (296,865,480 bytes, measured on HOST at C15's
# Tier 2A), which a bound of 256 MiB refused: the binary every host installs
# read as `binary_mismatch`. The bound keeps a hash from reading a file without
# end; it is not a statement about how large an agent may be.
MAX_BINARY_BYTES = 1024 * 1024 * 1024
HASH_CHUNK_BYTES = 1024 * 1024
# How long a device-code login may take, from the spawn to the account file.
# The operator has to open a URL and type a code, so it is minutes, not
# seconds; a login that never finishes is ended rather than left running.
LOGIN_DEADLINE_SECONDS = 15 * 60.0
# How often the login's two pipes are asked for more, and how long the
# sandbox has to end on its own once they close.
LOGIN_POLL_SECONDS = 0.1
LOGIN_EXIT_GRACE_SECONDS = 2.0
LOGIN_CHUNK_BYTES = 16 * 1024

# romper's own bundled workers. A run can be configured onto one of them, but
# no client can ask for one: they are what a root runs with no binary and no
# credential, so they are workers and never agents.
FIXTURE_WORKERS = frozenset({FIXTURE_WORKER, SIGNAL_FIXTURE})

# The checks a report runs, in the order it runs them. `verified` names the
# ones that passed, so a report never claims a check it skipped: a transport
# with no network-free handshake has no `handshake` entry, and neither has a
# report that stopped before it got there.
CHECK_WORKER = "worker"
CHECK_SANDBOX = "sandbox"
CHECK_BINARY = "binary"
CHECK_DIGEST = "digest"
CHECK_CREDENTIAL = "credential"
CHECK_EGRESS = "egress"
CHECK_HANDSHAKE = "handshake"
CHECKS = (
    CHECK_WORKER,
    CHECK_SANDBOX,
    CHECK_BINARY,
    CHECK_DIGEST,
    CHECK_CREDENTIAL,
    CHECK_EGRESS,
    CHECK_HANDSHAKE,
)

# Every key one agent's row may carry on any surface. The serializer keeps
# only these, so a field added without a thought for what it holds reaches no
# client: the report carries kinds, counts, capability words and reason codes,
# and never a path, a credential, an account name or a fact about this host.
AGENT_FIELDS = frozenset(
    {
        "agent",
        "worker",
        "version",
        "credential",
        "capabilities",
        "concurrency",
        "status",
        "verified",
        "reasons",
    }
)


def agent_keys() -> tuple[str, ...]:
    """Every agent a run can name, in the order the registry holds them.

    The registry is the one list: an adapter row is an agent, except romper's
    own fixtures. So a new row is discovered, and gated before a `create`
    stores anything, without an edit here.
    """
    return tuple(key for key in ADAPTERS if key not in FIXTURE_WORKERS)


@dataclass(frozen=True)
class Reason:
    """One prerequisite that is missing, as a code and the sentence an
    operator can act on. The code is what `--json` carries."""

    code: str
    message: str


@dataclass(frozen=True)
class Concurrency:
    """How many of one agent's runs may hold a slot at once, and how many hold
    one now. A client reads it to learn whether a run it creates would wait."""

    limit: int
    active: int


@dataclass(frozen=True)
class AgentReport:
    """What one agent's runs would do on this root now."""

    agent: str
    worker: str
    version: str | None
    credential: str
    # The row the worker this agent is configured onto would run under, so a
    # client learns a capability before it tries to use it.
    capabilities: AdapterSpec
    concurrency: Concurrency
    verified: tuple[str, ...] = ()
    reasons: tuple[Reason, ...] = ()

    @property
    def status(self) -> str:
        return "not_ready" if self.reasons else "ready"

    def as_json(self) -> dict[str, object]:
        """What every surface serializes, and nothing else.

        The keys are `AGENT_FIELDS` and no other key is kept, so this one
        allowlist is what every surface's output is held to.
        """
        row: dict[str, object] = {
            "agent": self.agent,
            "worker": self.worker,
            "version": self.version,
            "credential": self.credential,
            "capabilities": capability_words(self.capabilities),
            "concurrency": {
                "limit": self.concurrency.limit,
                "active": self.concurrency.active,
            },
            "status": self.status,
            "verified": list(self.verified),
            "reasons": [reason.code for reason in self.reasons],
        }
        return {key: value for key, value in row.items() if key in AGENT_FIELDS}

    def lines(self) -> list[str]:
        """The same answer for an operator's terminal: the headline, what the
        worker can do, its share of the limits, the checks that passed, and a
        sentence per prerequisite that is missing."""
        words = capability_words(self.capabilities)
        slots = self.concurrency
        return [
            self.headline(),
            "  capabilities: "
            + " ".join(f"{key}={_word(value)}" for key, value in words.items()),
            f"  concurrency: limit={slots.limit} active={slots.active}",
            f"  verified: {' '.join(self.verified) or 'none'}",
            *(f"  {reason.code}: {reason.message}" for reason in self.reasons),
        ]

    def headline(self) -> str:
        version = "" if self.version is None else f" version={self.version}"
        return (
            f"{self.agent} worker={self.worker}{version} "
            f"credential={self.credential} status={self.status}"
        )


def _word(value: object) -> str:
    """One capability as a line of text: a flag reads true or false, and
    every other value is the word the registry gave it."""
    return str(value).lower() if isinstance(value, bool) else str(value)


@dataclass(frozen=True)
class PinnedFile:
    """One executable this root pins, and the digest it must have."""

    path: Path
    sha256: str


@dataclass(frozen=True)
class PinnedBinary:
    """The agent binary this root runs, the digest it must have, and the
    code-mode host beside it when the pin names one.

    The code-mode host is the second executable the agent spawns to run an
    agent's commands, so it is pinned and checked the way the binary is. The
    app catalog installs it beside the binary; a root that names a build of its
    own in `[runs.agents.<agent>]` names one file, and an agent that finds no
    code-mode host beside itself runs no command at all.
    """

    path: Path
    sha256: str
    version: str | None
    code_mode_host: PinnedFile | None = None

    @property
    def files(self) -> tuple[PinnedFile, ...]:
        """Every file this pin covers, each of which has to be the file the pin
        names before any of them is mounted."""
        binary = PinnedFile(path=self.path, sha256=self.sha256)
        if self.code_mode_host is None:
            return (binary,)
        return (binary, self.code_mode_host)


class NotReady(RunError):
    """A run of an agent that could not start on this root, refused with the
    reasons discovery names, so a client needs no second call to learn why."""

    def __init__(self, agent: str, reasons: tuple[Reason, ...]) -> None:
        codes = ", ".join(reason.code for reason in reasons)
        super().__init__(
            "agent_not_ready",
            f"{agent} cannot run on this root yet ({codes}); "
            "'romper run agents' says what each one needs",
        )
        self.reasons = [reason.code for reason in reasons]


# What a row's pin is: a file this root hashes, or a runtime tree the resolver
# beside the registry proved. `RUNTIME_CHECKS` maps the rows that resolve to a
# tree instead of a file.
WorkerPin = PinnedBinary | hermes.Runtime
RUNTIME_CHECKS = {"hermes": (hermes.runtime_reason, hermes.runtime)}


def report(
    layout: RunsLayout,
    config: RunsConfig,
    *,
    active: Mapping[str, int],
    handshake: bool = True,
) -> list[AgentReport]:
    """Every agent's readiness, in the order the registry holds the rows.

    `active` is how many runs of each agent hold a concurrency slot now, which
    this module does not read: readiness is a question about the root, and the
    runs are the store's to count.
    """
    return [
        _agent_report(layout, config, agent, handshake=handshake, active=active)
        for agent in agent_keys()
    ]


def check_ready_to_create(layout: RunsLayout, config: RunsConfig, agent: str) -> None:
    """Refuse a run whose worker could not start on this root, before anything
    is stored. Every check but the handshake: a failing handshake would need a
    real agent process per `create`, and it surfaces as `start_failed` at the
    launch instead.
    """
    if agent not in AGENTS and agent not in config.agents:
        raise RunError("unsupported_agent", "agent is not configured")
    # No slot counts: this asks whether the root could start the agent at all,
    # and the scheduler is what holds a claim against the limit.
    ready = _agent_report(layout, config, agent, handshake=False, active={})
    if not ready.reasons:
        return
    raise NotReady(agent, ready.reasons)


def _agent_report(
    layout: RunsLayout,
    config: RunsConfig,
    agent: str,
    *,
    handshake: bool,
    active: Mapping[str, int],
) -> AgentReport:
    setting = config.agent(agent)
    spec = ADAPTERS[setting.worker]
    concurrency = Concurrency(limit=setting.max_concurrent, active=active.get(agent, 0))
    if not spec.requires_pin:
        # The bundled fixture is romper's own: no binary, no credential and no
        # adapter stand between a root and a fixture run.
        return AgentReport(
            agent=agent,
            worker=setting.worker,
            version=None,
            # Which kind it holds, if any; the fixture needs none.
            credential=_credential(layout, agent)[0],
            capabilities=spec,
            concurrency=concurrency,
            verified=(CHECK_WORKER,),
        )
    target = credential_target(spec, setting)
    if spec.catalog_id is not None and target is None:
        # A row the catalog installs but that names no file to hand a
        # credential to cannot be given one, so no later check can pass.
        reason = Reason(
            "credential_channel_absent",
            "this adapter declares no file for a run credential",
        )
        return AgentReport(
            agent=agent,
            worker=setting.worker,
            version=None,
            credential="absent",
            capabilities=spec,
            concurrency=concurrency,
            verified=(CHECK_WORKER,),
            reasons=(reason,),
        )
    pinned, binary_reason = _pinned_binary(layout, setting)
    if binary_reason is not None and setting.worker in COMMAND_WORKERS:
        # A command row with no command to run: the one thing to fix, and
        # nothing else was looked at, so nothing else is reported either way.
        return AgentReport(
            agent=agent,
            worker=setting.worker,
            version=None,
            credential="absent",
            capabilities=spec,
            concurrency=concurrency,
            verified=(CHECK_WORKER,),
            reasons=(binary_reason,),
        )
    launch, sandbox_reason = _sandbox(layout, config)
    credential, credential_reason = (
        ("absent", None)
        if target is None
        else _credential(
            layout, agent, target if isinstance(target, BoundData) else None
        )
    )
    way_out, egress_reason = _egress(layout, config)
    # Each check that ran, with the reason it failed or None. A check that
    # never ran is in neither list: a digest is only checked for a file this
    # root pins at all.
    checks: list[tuple[str, Reason | None]] = [(CHECK_SANDBOX, sandbox_reason)]
    checks.append((CHECK_BINARY, binary_reason))
    if pinned is not None:
        digest_reason = _digest(layout, setting, pinned)
        checks.append((CHECK_DIGEST, digest_reason))
        if digest_reason is not None:
            # A file that is not the file the pin names is no version to
            # report and no file to mount.
            pinned = None
    checks.append((CHECK_CREDENTIAL, credential_reason))
    checks.append((CHECK_EGRESS, egress_reason))
    verified: list[str] = [CHECK_WORKER]
    reasons: list[Reason] = []
    for name, reason in checks:
        if reason is None:
            verified.append(name)
        else:
            reasons.append(reason)
    if handshake and not reasons and launch is not None and pinned is not None:
        adapter = adapter_for(spec)
        # A transport with no network-free handshake is judged by the checks
        # above alone, and its report says so by listing no `handshake`.
        if adapter.has_handshake:
            handshake_reason = adapter.readiness(
                spec, ProbeContext(layout, launch, pinned, way_out)
            )
            if handshake_reason is None:
                verified.append(CHECK_HANDSHAKE)
            else:
                reasons.append(handshake_reason)
    return AgentReport(
        agent=agent,
        worker=setting.worker,
        version=None if pinned is None else pinned.version,
        credential=credential,
        capabilities=spec,
        concurrency=concurrency,
        verified=tuple(verified),
        reasons=tuple(reasons),
    )


def _credential(
    layout: RunsLayout,
    agent: str,
    target: BoundData | None = None,
) -> tuple[str, Reason | None]:
    """The kind of credential this root holds, and why it cannot be handed to
    a worker. The value itself stays inside the credentials module: a report
    never holds it, so nothing a report prints can carry it.
    """
    try:
        credential = credentials.read_credential(layout, agent)
    except RunError as error:
        return "absent", Reason(error.code, error.message)
    if credential.kind is credentials.CredentialKind.NONE:
        return credential.status, Reason(
            "credential_missing",
            f"no {agent} credential is stored; type one with "
            f"'sudo romper run credential set {agent}'",
        )
    if target is not None:
        try:
            credentials.bound_files(credential, target)
        except RunError as error:
            return credential.status, Reason(error.code, error.message)
    return credential.status, None


def _sandbox(
    layout: RunsLayout, config: RunsConfig
) -> tuple[launcher.WorkerLaunch | None, Reason | None]:
    """The sandbox a real agent would run inside. It runs under bubblewrap or
    not at all, so a root that has none is not ready."""
    try:
        if layout.mode is RunsMode.HOST:
            launcher.check_worker_launch(layout)
            return launcher.WorkerLaunch(
                bwrap=layout.sandbox_binary, run_ids=launcher.run_ids(layout)
            ), None
        if config.sandbox is None:
            raise RunError(
                "sandbox_unavailable",
                "this root names no [runs.sandbox] bubblewrap copy, and a real "
                "agent worker runs inside one or not at all",
            )
        launcher.check_sandbox_available(config.sandbox)
        return launcher.local_launch(config.sandbox), None
    except RunError as error:
        return None, Reason(error.code, error.message)


def _pinned_binary(
    layout: RunsLayout, setting: AgentConfig
) -> tuple[WorkerPin | None, Reason | None]:
    """What this root pins for this agent, before any digest is read."""
    try:
        return _pin(layout, setting), None
    except RunError as error:
        return None, Reason(error.code, error.message)


def _verify_pin(layout: RunsLayout, setting: AgentConfig, pinned: WorkerPin) -> None:
    """Hold this pin to the files it names, in the way its row needs.

    A command is opened the way the launcher will open it, so a report refuses
    what a launch would refuse. An app server's files are hashed. A runtime
    tree carries no digest of its own: the resolver that returned it is what
    proved it, so there is nothing left here to check.
    """
    if isinstance(pinned, hermes.Runtime):
        return
    if ADAPTERS[setting.worker].transport is not Transport.APP_SERVER:
        fd = launcher.open_command(pinned.path, pinned.sha256, layout.trusted_uid)
        os.close(fd)
    else:
        _check_digest(pinned)


def _digest(
    layout: RunsLayout, setting: AgentConfig, pinned: WorkerPin
) -> Reason | None:
    """Whether every file this pin covers is the file the pin names."""
    try:
        _verify_pin(layout, setting, pinned)
    except RunError as error:
        return Reason(error.code, error.message)
    return None


def require_pinned_binary(layout: RunsLayout, setting: AgentConfig) -> WorkerPin:
    pinned = _pin(layout, setting)
    _verify_pin(layout, setting, pinned)
    return pinned


def _pin(layout: RunsLayout, setting: AgentConfig) -> WorkerPin:
    """What this root pins: the build its config names, or the one the app
    catalog pins and `romper apps` installed."""
    if setting.binary is not None and setting.binary_sha256 is not None:
        return PinnedBinary(
            path=setting.binary, sha256=setting.binary_sha256, version=None
        )
    installed = layout.host_path(catalog.HOST_CATALOG)
    directory = installed if installed.is_dir() else catalog.REPO_CATALOG
    spec = ADAPTERS[setting.worker]
    try:
        recipe = catalog.load(directory).get(spec.catalog_id)
    except catalog.CatalogError as error:
        raise RunError(
            "binary_mismatch", f"the app catalog cannot be read: {error}"
        ) from None
    resolvers = RUNTIME_CHECKS.get(spec.key)
    if recipe is not None and resolvers is not None:
        check, resolve = resolvers
        reason = check(layout, recipe)
        if reason is not None:
            raise RunError(reason.code, reason.message)
        return resolve(layout, recipe)
    digest = None
    if recipe is not None and (download := recipe.source.download) is not None:
        digest = (
            download.sha256
            if recipe.source.format == "binary"
            else download.binary_sha256
        )
    if recipe is None or digest is None:
        raise RunError(
            "binary_mismatch",
            f"the app catalog pins no {setting.agent} binary to run, so "
            f"[runs.agents.{setting.agent}] has to name one with its digest",
        )
    binary = layout.host_path(apps.binary_path(recipe))
    return PinnedBinary(
        path=binary,
        sha256=digest,
        version=recipe.version,
        code_mode_host=(
            _code_mode_host(recipe, binary, setting.agent)
            if spec.transport is Transport.APP_SERVER
            else None
        ),
    )


def _code_mode_host(recipe: catalog.Recipe, binary: Path, agent: str) -> PinnedFile:
    """The code-mode host the catalog installs beside the binary, with the
    digest the catalog pins it by.

    A catalog that pins no such file pins an agent that can run no command, so
    it is refused here rather than left to fail inside a turn.
    """
    extras = {extra.path: extra for extra in recipe.extras}
    extra = extras.get(launcher.CODEX_CODE_MODE_HOST)
    digest = None if extra is None else extra.download.binary_sha256
    if extra is None or digest is None:
        raise RunError(
            "binary_mismatch",
            f"the app catalog pins no {launcher.CODEX_CODE_MODE_HOST} for "
            f"{agent}, and an agent that finds none beside its own binary runs "
            "no command at all",
        )
    return PinnedFile(path=binary.parent / extra.path, sha256=digest)


def _check_digest(pinned: PinnedBinary) -> None:
    """Refuse a pinned file that is not the file the pin names, for every file
    the pin covers. Each is opened without following a link and read through
    that descriptor, so the file checked is the file hashed."""
    for file in pinned.files:
        _check_file_digest(file)


def _check_file_digest(file: PinnedFile) -> None:
    try:
        fd = os.open(file.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise RunError(
            "binary_mismatch",
            f"the pinned agent file {file.path} cannot be read ({error.strerror})",
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BINARY_BYTES:
            raise RunError(
                "binary_mismatch",
                f"the pinned agent file {file.path} must be a regular file "
                f"of at most {MAX_BINARY_BYTES} bytes",
            )
        digest = hashlib.sha256()
        while chunk := os.read(fd, HASH_CHUNK_BYTES):
            digest.update(chunk)
    finally:
        os.close(fd)
    if not hmac.compare_digest(digest.hexdigest(), file.sha256):
        raise RunError(
            "binary_mismatch",
            f"the file at {file.path} is not the one this root pins, so "
            "romper will not run it",
        )


def _egress(
    layout: RunsLayout, config: RunsConfig
) -> tuple[egress.WorkerEgress | None, Reason | None]:
    """The same check a launch makes: the rules this root's workers are judged
    by enforce the plan it has now, and the helper that carries their traffic
    can be run. The way out it returns is the one a worker would get, which an
    account handshake runs inside."""
    try:
        watch = egress.watch_for(layout, config.sandbox)
        return watch.worker(watch.check()), None
    except RunError as error:
        return None, Reason(error.code, error.message)


@dataclass(frozen=True)
class LoginResult:
    """What a finished login hands its caller: the account file the agent
    wrote, and the generation of the credential the login started from.

    The caller commits it against that generation, so a `set` or a `clear`
    made while the operator was signing in wins and the login stores nothing.
    """

    auth: dict[str, object]
    generation: int


def run_login(
    layout: RunsLayout, config: RunsConfig, agent: str, *, output: BinaryIO
) -> LoginResult:
    """Sign one agent's own CLI in, inside the run sandbox, and hand back what
    it wrote.

    A login signs in the agent's own CLI, so it asks nothing about which
    worker this root's runs use: an operator may sign in before they switch a
    run to that agent, and the one thing a login needs of the config is the
    build it pins, if it pins one of its own.

    The digest is checked first, so a binary that is not the pinned one is
    refused before any process starts. Then the stored credential's generation
    is recorded, the sandbox is built the way a worker's is, with the worker's
    own way out, because a login is the one agent process that has to reach
    the provider, and the agent runs under romper's login wrapper with no
    terminal of any kind.

    `output` is where the login's own words reach the operator: the URL and
    the code it prints, with every byte but printable ASCII, tab and newline
    removed, and at most `MAX_LOGIN_OUTPUT_BYTES` of it in all.
    """
    setting = replace(config.agent(agent), worker=CODEX_WORKER)
    pinned = require_pinned_binary(layout, setting)
    assert isinstance(pinned, PinnedBinary)
    started_from = credentials.read_credential(layout, agent).generation
    launch, reason = _sandbox(layout, config)
    if launch is None:
        assert reason is not None
        raise RunError(reason.code, reason.message)
    watch = egress.watch_for(layout, config.sandbox)
    way_out = watch.worker(watch.check())
    if way_out is None:
        raise RunError(
            "egress_unavailable",
            "a login has to reach the agent's provider, and this root gives a "
            "sandboxed worker no way out",
        )
    proc, result_fd = launcher.start_login(
        launcher.WorkerLaunch(
            bwrap=launch.bwrap, run_ids=launch.run_ids, egress=way_out
        ),
        binary=pinned.path,
    )
    try:
        raw = _watch_login(proc, result_fd, output)
    finally:
        os.close(result_fd)
        _end_login(proc)
    if proc.returncode != 0:
        raise RunError(
            "login_failed",
            f"the {agent} login ended with status {proc.returncode}, so "
            "nothing was stored",
        )
    return LoginResult(
        auth=credentials.parse_login_result(raw), generation=started_from
    )


def _watch_login(
    proc: subprocess.Popen[bytes], result_fd: int, output: BinaryIO
) -> bytes:
    """Carry a login's own output to the operator and collect what it hands
    back, until both of its pipes end.

    Both are drained together, so a login that writes more than the account
    file bound cannot fill a pipe and sit there: the bytes past the bound are
    read and dropped, and what is kept is one byte over the bound, which is
    what makes the refusal certain.
    """
    deadline = time.monotonic() + LOGIN_DEADLINE_SECONDS
    assert proc.stdout is not None
    result = bytearray()
    shown = 0
    with selectors.DefaultSelector() as selector:
        for fd in (proc.stdout.fileno(), result_fd):
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            if time.monotonic() > deadline:
                raise RunError(
                    "login_timeout",
                    f"the login did not finish within "
                    f"{int(LOGIN_DEADLINE_SECONDS)} seconds, so nothing was "
                    "stored",
                )
            for key, _ in selector.select(timeout=LOGIN_POLL_SECONDS):
                chunk = os.read(key.fd, LOGIN_CHUNK_BYTES)
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if key.fd == result_fd:
                    # One byte over the bound is what makes the refusal
                    # certain, and it is also all root keeps: the chunk is cut
                    # at that byte rather than appended whole.
                    room = credentials.MAX_AUTH_BYTES + 1 - len(result)
                    if room > 0:
                        result += chunk[:room]
                else:
                    shown = _show_login_output(output, chunk, shown)
    return bytes(result)


def _show_login_output(output: BinaryIO, chunk: bytes, shown: int) -> int:
    """Copy one piece of a login's output on, filtered, and say how much of
    the operator's allowance is spent. Past it nothing more is shown: a login
    that floods the terminal cannot bury what it asked for."""
    room = credentials.MAX_LOGIN_OUTPUT_BYTES - shown
    if room <= 0:
        return shown
    safe = credentials.filter_login_output(chunk)[:room]
    if not safe:
        return shown
    output.write(safe)
    output.flush()
    return shown + len(safe)


def _end_login(proc: subprocess.Popen[bytes]) -> None:
    """End a login's sandbox. Its output pipe is closed, it is given the grace
    every sandbox gets to exit on its own, and whatever is left is signalled
    and reaped, so no login leaves a process behind."""
    _close_stream(proc.stdout)
    try:
        proc.wait(timeout=LOGIN_EXIT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _reap_process_group(proc)
