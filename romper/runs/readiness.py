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
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from romper import apps, catalog
from romper.runs import (
    AGENTS,
    CODEX_WORKER,
    AgentConfig,
    RunError,
    RunsConfig,
    credentials,
    egress,
    launcher,
)
from romper.runs.codex import (
    HANDSHAKE_DEADLINE_SECONDS,
    _close_stream,
    _FrameReader,
    _FrameWriter,
    _initialize,
    _read_reply,
    _reap_process_group,
    _send_frame,
)
from romper.runs.layout import RunsLayout, RunsMode

# How long the agent has to end on its own once its stdin closes, which every
# app-server takes as its stop, before its sandbox is signalled.
PROBE_EXIT_GRACE_SECONDS = 2.0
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
# JSON-RPC ids this handshake uses, one per request.
LOGIN_ID = 2
ACCOUNT_READ_ID = 3
# The largest error code a reason prints. JSON-RPC's own codes are four
# digits; a number past this one is the agent's text, not a code.
MAX_ERROR_CODE = 2**31
# What `account/read` names when the agent has read a stored account login:
# which account it is, and where that account's turns are routed. Both came
# back from the pinned 0.163.0 on HOST (C18 Tier 2A, 2026-12-12), and
# `chatgptAccountId` is the field the pin's own token refresh marks required.
# An account the agent cannot name, or cannot route to, is a login this root
# cannot run a turn with, so readiness says so instead of reading as ready.
# The plan type is left out on purpose: the pin marks its own plan field
# nullable.
ACCOUNT_READ_REQUIRED = (("account", "type"), ("workspaceRouting", "chatgptAccountId"))


@dataclass(frozen=True)
class Reason:
    """One prerequisite that is missing, as a code and the sentence an
    operator can act on. The code is what `--json` carries."""

    code: str
    message: str


@dataclass(frozen=True)
class AgentReport:
    """What one agent's runs would do on this root now."""

    agent: str
    worker: str
    version: str | None
    credential: str
    reasons: tuple[Reason, ...] = ()

    @property
    def status(self) -> str:
        return "not_ready" if self.reasons else "ready"

    def as_json(self) -> dict[str, object]:
        return {
            "agent": self.agent,
            "worker": self.worker,
            "version": self.version,
            "credential": self.credential,
            "status": self.status,
            "reasons": [reason.code for reason in self.reasons],
        }

    def headline(self) -> str:
        version = "" if self.version is None else f" version={self.version}"
        return (
            f"{self.agent} worker={self.worker}{version} "
            f"credential={self.credential} status={self.status}"
        )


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


def report(
    layout: RunsLayout, config: RunsConfig, *, handshake: bool = True
) -> list[AgentReport]:
    """Every agent's readiness, in the order the agents are named."""
    return [
        _agent_report(layout, config, agent, handshake=handshake) for agent in AGENTS
    ]


def check_ready_to_create(layout: RunsLayout, config: RunsConfig, agent: str) -> None:
    """Refuse a run whose worker could not start on this root, before anything
    is stored. Every check but the handshake: a failing handshake would need a
    real agent process per `create`, and it surfaces as `start_failed` at the
    launch instead.
    """
    if agent not in AGENTS:
        return
    ready = _agent_report(layout, config, agent, handshake=False)
    if not ready.reasons:
        return
    codes = ", ".join(reason.code for reason in ready.reasons)
    raise RunError(
        "agent_not_ready",
        f"{agent} cannot run on this root yet ({codes}); "
        "'romper run agents' says what each one needs",
    )


def _agent_report(
    layout: RunsLayout, config: RunsConfig, agent: str, *, handshake: bool
) -> AgentReport:
    setting = config.agent(agent)
    if setting.worker != CODEX_WORKER:
        # The bundled fixture is romper's own: no binary, no credential and no
        # adapter stand between a root and a fixture run.
        return AgentReport(
            agent=agent,
            worker=setting.worker,
            version=None,
            # Which kind it holds, if any; the fixture needs none.
            credential=_credential(layout, agent)[0],
            reasons=(),
        )
    reasons: list[Reason] = []
    launch, sandbox_reason = _sandbox(layout, config)
    pinned, binary_reason = _pinned_binary(layout, setting)
    credential, credential_reason = _credential(layout, agent)
    way_out, egress_reason = _egress(layout, config)
    for reason in (sandbox_reason, binary_reason, credential_reason, egress_reason):
        if reason is not None:
            reasons.append(reason)
    if handshake and not reasons and launch is not None and pinned is not None:
        handshake_reason = _handshake(layout, launch, pinned, agent, way_out=way_out)
        if handshake_reason is not None:
            reasons.append(handshake_reason)
    return AgentReport(
        agent=agent,
        worker=setting.worker,
        version=None if pinned is None else pinned.version,
        credential=credential,
        reasons=tuple(reasons),
    )


def _credential(layout: RunsLayout, agent: str) -> tuple[str, Reason | None]:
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
) -> tuple[PinnedBinary | None, Reason | None]:
    """The binary this root would run, once its digest is the pinned one."""
    try:
        return require_pinned_binary(layout, setting), None
    except RunError as error:
        return None, Reason(error.code, error.message)


def require_pinned_binary(layout: RunsLayout, setting: AgentConfig) -> PinnedBinary:
    pinned = _pin(layout, setting)
    _check_digest(pinned)
    return pinned


def _pin(layout: RunsLayout, setting: AgentConfig) -> PinnedBinary:
    """What this root pins: the build its config names, or the one the app
    catalog pins and `romper apps` installed."""
    if setting.binary is not None and setting.binary_sha256 is not None:
        return PinnedBinary(
            path=setting.binary, sha256=setting.binary_sha256, version=None
        )
    installed = layout.host_path(catalog.HOST_CATALOG)
    directory = installed if installed.is_dir() else catalog.REPO_CATALOG
    try:
        recipe = catalog.load(directory).get(setting.agent)
    except catalog.CatalogError as error:
        raise RunError(
            "binary_mismatch", f"the app catalog cannot be read: {error}"
        ) from None
    digest = None if recipe is None else recipe.source.download
    if recipe is None or digest is None or digest.binary_sha256 is None:
        raise RunError(
            "binary_mismatch",
            f"the app catalog pins no {setting.agent} binary to run, so "
            f"[runs.agents.{setting.agent}] has to name one with its digest",
        )
    binary = layout.host_path(apps.binary_path(recipe))
    return PinnedBinary(
        path=binary,
        sha256=digest.binary_sha256,
        version=recipe.version,
        code_mode_host=_code_mode_host(recipe, binary, setting.agent),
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


def _handshake(
    layout: RunsLayout,
    launch: launcher.WorkerLaunch,
    pinned: PinnedBinary,
    agent: str,
    *,
    way_out: egress.WorkerEgress | None,
) -> Reason | None:
    """Ask the pinned agent to take the stored key and name the account it
    belongs to. A failure is one reason, with the agent's own words in its
    message; it never carries the credential, which only the login request
    holds."""
    try:
        _run_handshake(layout, launch, pinned, agent, way_out=way_out)
        return None
    except RunError as error:
        return Reason(
            "handshake_failed",
            f"the pinned {agent} binary did not take the stored credential: "
            f"{error.message}",
        )


def _run_handshake(
    layout: RunsLayout,
    launch: launcher.WorkerLaunch,
    pinned: PinnedBinary,
    agent: str,
    *,
    way_out: egress.WorkerEgress | None,
) -> None:
    deadline = time.monotonic() + HANDSHAKE_DEADLINE_SECONDS
    with credentials.handover(layout, agent) as credential:
        account_kind = credential.kind is credentials.CredentialKind.ACCOUNT
        if credential.kind is credentials.CredentialKind.NONE:
            raise RunError(
                "credential_missing",
                "the stored credential was cleared before the handshake read it",
            )
        if account_kind:
            if way_out is None:
                raise RunError(
                    "egress_unavailable",
                    "a handshake that hands over a stored account login has to "
                    "reach the agent's provider, and this root gives a "
                    "sandboxed worker no way out",
                )
            launch = _probe_launch(launch, way_out)
        # The hand-off for an account login is the spawn: bubblewrap copies the
        # stored file into the agent's private home from a descriptor, and the
        # shared lock is held until that call returns. For an API key it is the
        # login request below, over the agent's stdin.
        proc = launcher.start_probe(
            launch,
            binary=pinned.path,
            auth_file=credentials.account_file(credential) if account_kind else None,
            code_mode_host=(
                None if pinned.code_mode_host is None else pinned.code_mode_host.path
            ),
        )
        reader: _FrameReader | None = None
        try:
            assert proc.stdin is not None and proc.stdout is not None
            reader = _FrameReader(proc.stdout.fileno())
            writer = _FrameWriter(proc.stdin)
            _initialize(writer, reader, deadline)
            if not account_kind:
                assert credential.key is not None
                _request(
                    writer,
                    reader,
                    deadline,
                    LOGIN_ID,
                    "account/login/start",
                    {"type": "apiKey", "apiKey": credential.key},
                )
            account = _request(
                writer, reader, deadline, ACCOUNT_READ_ID, "account/read", {}
            )
            named = account.get("account")
            # An account naming nothing is an agent that read no account: the
            # reply has the shape and says nothing, which is not an answer.
            if not isinstance(named, dict) or not named:
                raise RunError(
                    "worker_protocol_error", "the agent named no account it reads"
                )
            if account_kind:
                _check_account_read(account)
        finally:
            if reader is not None:
                reader.close()
            _end_probe(proc)


def _check_account_read(account: dict[str, object]) -> None:
    """Refuse an `account/read` that leaves out a field a stored account login
    comes back with.

    Only the names are read; what they hold is the account's own and reaches
    no reason, no log and no caller. A missing field is named, because the
    name is the protocol's, not the account's.
    """
    for table, field in ACCOUNT_READ_REQUIRED:
        held = account.get(table)
        value = held.get(field) if isinstance(held, dict) else None
        if not isinstance(value, str) or not value:
            raise RunError(
                "worker_protocol_error",
                f"the account the agent read names no {table}.{field}",
            )


def _probe_launch(
    launch: launcher.WorkerLaunch, way_out: egress.WorkerEgress
) -> launcher.WorkerLaunch:
    """The same sandbox with the worker's way out attached, which a handshake
    for a stored account login runs in.

    The agent reads an account login through the provider: with no network at
    all its `account/read` answers `workspace routing discovery timed out`
    (measured on HOST at C15's Tier 2A), so an account handshake gets the way
    out the device-code login already gets. An API key names its account
    without reaching anything, so that handshake keeps the empty network
    namespace it was designed with.
    """
    return launcher.WorkerLaunch(
        bwrap=launch.bwrap, run_ids=launch.run_ids, egress=way_out
    )


def _end_probe(proc: subprocess.Popen[bytes]) -> None:
    """End the probe's sandbox. Its stdin closes first, which every app-server
    takes as its stop, so the agent writes what it has to and exits on its
    own; whatever is left after the grace is signalled and reaped."""
    _close_stream(proc.stdin)
    try:
        proc.wait(timeout=PROBE_EXIT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _reap_process_group(proc)


def _request(
    writer: _FrameWriter,
    reader: _FrameReader,
    deadline: float,
    request_id: int,
    method: str,
    params: dict[str, object],
) -> dict[str, object]:
    """One request and the reply that names it. Frames the agent sends in
    between are read and dropped: a handshake asks for nothing else."""
    _send_frame(
        writer,
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
    )
    frame = _read_reply(writer, reader, deadline, request_id)
    error = frame.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        # The number is the agent's own, so only one of the size the protocol
        # defines is printed: a reason the operator reads carries a code, not
        # thousands of digits of whatever the agent put there.
        shown = (
            code if type(code) is int and abs(code) < MAX_ERROR_CODE else "of no number"
        )
        raise RunError("worker_failed", f"{method} was refused with error {shown}")
    result = frame.get("result")
    if not isinstance(result, dict):
        raise RunError("worker_protocol_error", f"{method} got no result")
    return result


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
    setting = config.agent(agent)
    pinned = require_pinned_binary(layout, setting)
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
