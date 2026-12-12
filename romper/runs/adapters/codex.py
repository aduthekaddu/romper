"""Codex app-server sessions and their sandboxed readiness probe."""

from __future__ import annotations

import json
import os
import posixpath
import selectors
import signal
import string
import subprocess
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING

from romper.runs import (
    THREAD_MISSING,
    RunError,
    credentials,
    egress,
    launcher,
    usage,
    valid_thread_id,
)
from romper.runs.adapters.base import (
    SIGNAL_INTERRUPT_GRACE_SECONDS,
    AdapterSpec,
    Interrupt,
    LaunchContext,
    ProbeContext,
    WorkerAbandoned,
    signal_group,
)
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE_MOUNT, RunsLayout
from romper.runs.transitions import WORKER_REJECTED, Control, TurnOutcome

if TYPE_CHECKING:
    from romper.runs.readiness import PinnedBinary, Reason

_FIXTURE_SCRIPT = Path(__file__).resolve().parent.parent / "_codex_fixture.py"
FIXTURE_TIMEOUT_SECONDS = 10.0
# How long a background turn's worker may say nothing before romper fails the
# turn. It bounds one read, never the turn: `[runs] turn_timeout` is the turn's
# own bound, so a worker that keeps reporting runs until that fires (3C-B-8).
BACKGROUND_FIXTURE_TIMEOUT_SECONDS = 50.0
# How long the driver waits for `turn/completed` after it asked the worker to
# end the turn, before it stops the worker itself.
CANCEL_GRACE_SECONDS = 10.0
EXIT_GRACE_SECONDS = 10.0
GROUP_TERM_GRACE_SECONDS = 2.0
GROUP_REAP_TIMEOUT_SECONDS = 3.0
STOP_POLL_INTERVAL_SECONDS = 0.1
# What one turn's worker may send, and what it may be sent (C19). Each bound
# is a module attribute, so the fault driver scales it down and no test waits
# for a real one. There is no bound on how many frames a turn may send: the
# bytes, the items and the stored events are what cost anything.
#
# How much of its stdout romper reads at once, and the longest line it reads
# at all. A line over the limit is refused whichever chunk carries its end.
READ_CHUNK_BYTES = 64 * 1024
MAX_FRAME_BYTES = 1024 * 1024
# Everything one turn may read from its worker's stdout.
MAX_TURN_OUTPUT_BYTES = 256 * 1024 * 1024
# How many items a worker may have started and not finished at one time.
MAX_OPEN_ITEMS = 64
# How much of one item's output romper keeps. The rest is counted, not kept.
MAX_ITEM_OUTPUT_BYTES = 16 * 1024
# How much of the model name a worker reports romper keeps. Longer than the
# ledger accepts, so a name past its own limit is still read and refused where
# the counts are recorded, not where the thread opened.
MAX_MODEL_LENGTH = 1024
# How long one frame may wait for the worker to accept it. Writes are
# non-blocking and queued, so a worker that stops reading its stdin stops
# nothing else; one that never reads fails its turn here.
WRITE_DEADLINE_SECONDS = 5.0
# JSON-RPC ids this client uses, one per request it sends.
INITIALIZE_ID = 1
THREAD_OPEN_ID = 2
TURN_START_ID = 3
TURN_INTERRUPT_ID = 4
LOGIN_ID = 5
HANDSHAKE_DEADLINE_SECONDS = 30.0
PROBE_EXIT_GRACE_SECONDS = 2.0
PROBE_LOGIN_ID = 2
ACCOUNT_READ_ID = 3
MAX_ERROR_CODE = 2**31
CLIENT_INFO = {"name": "romper", "version": "0.1.0"}
# A steer's request id is this plus its seq, so its reply names the steer.
STEER_ID_BASE = 1000
# What a resume reply says when the thread it names has no rollout to
# load: the measured answer is -32600 with this text (3C plan, Q32).
NO_ROLLOUT_TEXT = "no rollout"
# How a turn ends, from the pinned protocol's TurnStatus.
TURN_COMPLETED = "completed"
TURN_INTERRUPTED = "interrupted"
TURN_IN_PROGRESS = "inProgress"
TURN_FAILED = "failed"
TURN_NOTIFICATIONS = frozenset(
    {
        "turn/started",
        "turn/completed",
        "item/started",
        "item/completed",
        "item/commandExecution/outputDelta",
        "thread/tokenUsage/updated",
    }
)
# What this session reports to the driver for the worker's own report. The
# run's state then ranks it below a stop, a timeout and an operator interrupt.
OUTCOME_BY_STATUS = {
    TURN_COMPLETED: TurnOutcome.COMPLETED,
    TURN_INTERRUPTED: TurnOutcome.INTERRUPTED,
}
# A patch item's own status (PatchApplyStatus). Only a completed patch changed
# the checkout, so only that one becomes a file.changed event.
ALLOWED_PATCH_STATUSES = frozenset({"inProgress", "completed", "failed", "declined"})
# A command item's own status (CommandExecutionStatus).
COMMAND_STATUSES = frozenset({"inProgress", "completed", "failed", "declined"})
# What each change of a completed patch did, as romper's events name it.
CHANGE_STATUS_BY_KIND = {"add": "added", "update": "modified", "delete": "deleted"}
MAX_REPORTED_PATH_BYTES = 4096


# Why a turn ends when a worker asked for something romper cannot refuse in
# the protocol's own words, and when it asked past the limit below.
APPROVAL_REFUSED = "approval_refused"
APPROVAL_LIMIT = "approval_limit"
# Why a turn ends when its worker sent more than one turn reads, sent what no
# frame can be read from, or would not take what romper sent it (C19).
WORKER_OUTPUT_LIMIT = "worker_output_limit"
WORKER_PROTOCOL_ERROR = "worker_protocol_error"
WORKER_UNRESPONSIVE = "worker_unresponsive"
# How many server requests romper records and answers in one turn, and in one
# launch. The last of them is refused and fails it, whatever it asked for, so
# a worker can neither keep a run waiting nor fill its event log.
MAX_SERVER_REQUESTS = 21
# What a record says romper did with one request.
DECLINED = "declined"
REFUSED = "refused"
# Why a request was refused instead of declined.
NO_REFUSAL_REPLY = "no_refusal_reply"
# The JSON-RPC error romper answers a request it has no refusal for with.
REFUSAL_ERROR_CODE = -32601
REFUSAL_ERROR_MESSAGE = "romper grants no approval"
# What the pinned protocol's ReviewDecision says for a denial: an object with
# the rejection, not a bare value (3C plan, departure recorded in C9).
LEGACY_DENIED: dict[str, object] = {"denied": {"rejection": REFUSAL_ERROR_MESSAGE}}


@dataclass(frozen=True)
class Denial:
    """How romper answers one kind of server request (Decision 16).

    `before` is the reply while the turn may still run, `after` the reply once
    romper has asked the worker to end it. A reply of None means the protocol
    gives no way to refuse this request, so it is answered with a JSON-RPC
    error and the turn fails: romper has no surface that grants anything.
    """

    kind: str
    before: dict[str, object] | None
    after: dict[str, object] | None


# Every server request the pinned protocol defines that romper answers, with
# the denial it answers. One table instead of a branch per method, so a
# request romper has never seen takes the last row and stays bounded.
DENIALS: dict[str, Denial] = {
    "item/commandExecution/requestApproval": Denial(
        "command", {"decision": "decline"}, {"decision": "cancel"}
    ),
    "item/fileChange/requestApproval": Denial(
        "file_change", {"decision": "decline"}, {"decision": "cancel"}
    ),
    "execCommandApproval": Denial(
        "command", {"decision": LEGACY_DENIED}, {"decision": "abort"}
    ),
    "applyPatchApproval": Denial(
        "file_change", {"decision": LEGACY_DENIED}, {"decision": "abort"}
    ),
    "item/permissions/requestApproval": Denial(
        "permissions", {"permissions": {}}, {"permissions": {}}
    ),
    "mcpServer/elicitation/request": Denial(
        "elicitation", {"action": "decline"}, {"action": "decline"}
    ),
}
# A request with no refusal reply: the three the protocol defines
# (`item/tool/requestUserInput`, `item/tool/call`, `attestation/generate`),
# the token refresh romper never answers, and anything romper has not seen.
NO_DENIAL = Denial("other", None, None)
# What a record keeps of a request's method: a name of this shape and length,
# or `UNNAMED_METHOD`. Every method the protocol defines is shorter and holds
# only these characters.
MAX_METHOD_LENGTH = 64
METHOD_CHARS = frozenset(string.ascii_letters + string.digits + "/._-")
UNNAMED_METHOD = "unknown"


def request_digest(params: object) -> dict[str, int | str]:
    """What romper keeps of a server request: its length and its digest. The
    request's own text is never stored, logged or reported (O8)."""
    return digest_text(json.dumps(params, sort_keys=True, separators=(",", ":")))


def recorded_method(method: str) -> str:
    """What a record keeps of the method a worker named: a method-shaped name,
    or a fixed word.

    The worker writes this string, and a frame holds up to a mebibyte of it.
    Without this the record is a place for a worker to store its own text
    (3C-B-3). A record whose name romper drops still says what kind of request
    it was and carries the request's digest, so a reader loses nothing it could
    act on.
    """
    if 0 < len(method) <= MAX_METHOD_LENGTH and set(method) <= METHOD_CHARS:
        return method
    return UNNAMED_METHOD


def turn_timed_out(started: float, limit: float | None) -> bool:
    """D7: whether the driver ends this turn for running past its timeout.
    The decision lives in memory only; the settle writes it."""
    return limit is not None and time.monotonic() - started >= limit


def ensure_codex_fixture_available() -> Path:
    if not _FIXTURE_SCRIPT.is_file() or _FIXTURE_SCRIPT.is_symlink():
        raise RunError("worker_failed", "bundled codex fixture is unavailable")
    return _FIXTURE_SCRIPT


def _parse_frame(raw_line: bytes) -> dict[str, object]:
    try:
        frame = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        # Inside the line bound a worker can still write JSON no parser builds
        # a value from: a number of thousands of digits raises a plain
        # ValueError, and nesting deeper than the parser walks raises
        # RecursionError. Both are a worker romper can read no frame from, so
        # both end the turn here rather than reaching the daemon as a
        # traceback. JSONDecodeError is a ValueError, so it is one clause.
        raise RunError(
            WORKER_PROTOCOL_ERROR, "codex fixture emitted malformed JSON-RPC"
        ) from None
    # The pinned Codex writes no `jsonrpc` member at all, measured on HOST at
    # C15's Tier 2A: `{"id":1,"result":{...}}` for a reply and
    # `{"method":...,"params":{...},"emittedAtMs":...}` for a notification.
    # Requiring it failed every real handshake and would have failed every
    # real turn. A frame that names another version is still refused, because
    # that is a worker speaking a protocol this driver does not read.
    if not isinstance(frame, dict) or frame.get("jsonrpc", "2.0") != "2.0":
        raise RunError(
            WORKER_PROTOCOL_ERROR, "codex fixture emitted invalid JSON-RPC frame"
        )
    return frame


class _WorkerExited(RunError):
    pass


class _FrameReader:
    def __init__(self, stdout_fd: int) -> None:
        self._fd = stdout_fd
        self._buf = bytearray()
        # Everything this reader has taken from the worker, against the bound
        # on what one turn may read.
        self.bytes_read = 0
        self.frames_read = 0
        self._next_poll = time.monotonic() + STOP_POLL_INTERVAL_SECONDS
        self._selector = selectors.DefaultSelector()
        self._selector.register(stdout_fd, selectors.EVENT_READ)

    def close(self) -> None:
        try:
            self._selector.unregister(self._fd)
        except (KeyError, ValueError):
            pass
        self._selector.close()

    def read_frame(
        self,
        deadline: float,
        *,
        on_poll: Callable[[], bool] | None = None,
    ) -> dict[str, object] | None:
        while True:
            now = time.monotonic()
            if on_poll is not None and self._next_poll <= now < deadline:
                self._next_poll = now + STOP_POLL_INTERVAL_SECONDS
                if on_poll():
                    return None
                now = time.monotonic()
            # The line's own length decides, so where its end falls inside a
            # chunk changes nothing: a line romper has read past the limit is
            # refused whether its newline has arrived or not.
            newline = self._buf.find(b"\n")
            if newline != -1:
                if newline > MAX_FRAME_BYTES:
                    raise RunError(
                        WORKER_PROTOCOL_ERROR,
                        "codex fixture sent a line past the limit",
                    )
                raw_line = bytes(self._buf[:newline])
                del self._buf[: newline + 1]
                self.frames_read += 1
                return _parse_frame(raw_line)
            if len(self._buf) > MAX_FRAME_BYTES:
                raise RunError(
                    WORKER_PROTOCOL_ERROR, "codex fixture sent a line past the limit"
                )
            remaining = deadline - now
            if remaining <= 0:
                raise RunError("worker_timeout", "codex fixture timed out")
            wait_seconds = remaining
            if on_poll is not None:
                wait_seconds = min(remaining, max(0.0, self._next_poll - now))
            events = self._selector.select(timeout=wait_seconds)
            if not events:
                continue
            try:
                chunk = os.read(self._fd, READ_CHUNK_BYTES)
            except OSError:
                raise RunError(
                    "worker_failed", "failed reading from codex fixture"
                ) from None
            if not chunk:
                raise _WorkerExited(
                    "worker_failed", "codex fixture exited unexpectedly"
                )
            self.bytes_read += len(chunk)
            if self.bytes_read > MAX_TURN_OUTPUT_BYTES:
                raise RunError(
                    WORKER_OUTPUT_LIMIT, "codex fixture sent more than one turn reads"
                )
            self._buf.extend(chunk)


class _FrameWriter:
    """Every frame romper sends its worker, written as its stdin accepts it.

    The worker's stdin is non-blocking and the frames wait in this queue, so a
    worker that stops reading can never stop the driver from reading frames or
    from reading what the operator asked for. A frame the worker has not taken
    within `WRITE_DEADLINE_SECONDS` fails the turn: nothing romper does from
    then on could reach that worker (C19).
    """

    def __init__(self, stdin: IO[bytes]) -> None:
        self._stdin = stdin
        self._fd = stdin.fileno()
        os.set_blocking(self._fd, False)
        # Each frame with the time by which the worker must have taken it. The
        # frame at the front is the one being written.
        self._queue: deque[tuple[bytes, float]] = deque()
        self._written = 0

    @property
    def pending_bytes(self) -> int:
        """What romper has handed this writer and the worker has not taken."""
        return sum(len(data) for data, _ in self._queue) - self._written

    def send(self, data: bytes) -> None:
        self._queue.append((data, time.monotonic() + WRITE_DEADLINE_SECONDS))
        self.pump()

    def pump(self) -> bool:
        """Write what the worker will take now. Always False: a frame still
        waiting is no reason for a reader to stop waiting for its own."""
        while self._queue:
            data, deadline = self._queue[0]
            try:
                self._written += os.write(self._fd, memoryview(data)[self._written :])
            except BlockingIOError:
                pass
            except OSError:
                raise RunError(
                    "worker_failed", "failed writing to codex fixture"
                ) from None
            if self._written < len(data):
                if time.monotonic() >= deadline:
                    raise RunError(
                        WORKER_UNRESPONSIVE,
                        f"codex fixture left {self.pending_bytes} bytes unread",
                    )
                return False
            self._queue.popleft()
            self._written = 0
        return False


def _send_frame(writer: _FrameWriter, payload: dict[str, object]) -> None:
    """The one place a frame goes to the worker. It is queued here and written
    as the worker takes it, so this never blocks the turn."""
    writer.send((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))


def _read_reply(
    writer: _FrameWriter, reader: _FrameReader, deadline: float, request_id: int
) -> dict[str, object]:
    while True:
        writer.pump()
        frame = reader.read_frame(deadline, on_poll=writer.pump)
        if frame is None:
            continue
        if "id" not in frame and isinstance(frame.get("method"), str):
            continue
        if frame.get("id") == request_id and "method" not in frame:
            return frame
        raise RunError(WORKER_PROTOCOL_ERROR, "unexpected reply during Codex startup")


def _initialize(writer: _FrameWriter, reader: _FrameReader, deadline: float) -> None:
    _send_frame(
        writer,
        {
            "jsonrpc": "2.0",
            "id": INITIALIZE_ID,
            "method": "initialize",
            "params": {"clientInfo": CLIENT_INFO},
        },
    )
    reply = _read_reply(writer, reader, deadline, INITIALIZE_ID)
    if not isinstance(reply.get("result"), dict) or "error" in reply:
        raise RunError("worker_failed", "Codex initialize failed")
    _send_frame(writer, {"jsonrpc": "2.0", "method": "initialized"})


def _close_stream(stream: IO[bytes] | None) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _await_leader_exit(proc: subprocess.Popen[bytes], timeout: float) -> None:
    # The fixture's stdout pipe is open only in the fixture itself, so EOF
    # marks its exit without reaping it.
    if proc.stdout is None or proc.stdout.closed:
        return
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if selector.select(timeout=remaining):
                try:
                    if not os.read(fd, 4096):
                        return
                except OSError:
                    return


def _reap_process_group(proc: subprocess.Popen[bytes]) -> None:
    _close_stream(proc.stdin)
    signal_group(proc, signal.SIGTERM)
    if proc.returncode is None:
        _await_leader_exit(proc, GROUP_TERM_GRACE_SECONDS)
    signal_group(proc, signal.SIGKILL)
    _close_stream(proc.stdout)
    _close_stream(proc.stderr)
    try:
        proc.wait(timeout=GROUP_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _valid_reported_path(value: str) -> bool:
    if not value or len(value) > MAX_REPORTED_PATH_BYTES:
        return False
    if any(char < " " or char == "\x7f" for char in value):
        return False
    try:
        return len(value.encode("utf-8")) <= MAX_REPORTED_PATH_BYTES
    except UnicodeEncodeError:
        return False


class _CommandOutput:
    def __init__(self) -> None:
        self.kept = bytearray()
        self.length = 0

    def append(self, text: str) -> None:
        raw = text.encode("utf-8", "replace")
        self.length += len(raw)
        self.kept.extend(raw[: MAX_ITEM_OUTPUT_BYTES - len(self.kept)])


def _open_thread(
    writer: _FrameWriter,
    reader: _FrameReader,
    deadline: float,
    *,
    worktree: Path,
    thread_id: str | None,
    sandboxed_codex: bool,
) -> tuple[str, str | None]:
    """Open the worker's thread: resume the run's own thread when it has one,
    else start a new one, and return its id and the model it reports.

    The id the worker reports is parsed here, so a value that could not be a
    thread id never reaches a later request. The model is bounded here and
    checked where it is used: a name romper will not record makes this turn's
    counts invalid, and fails neither the launch nor the turn.
    """
    resuming = thread_id is not None
    params: dict[str, object] = (
        {"threadId": thread_id} if resuming else {"cwd": str(worktree)}
    )
    if sandboxed_codex:
        params.update(
            cwd=WORKTREE_MOUNT,
            approvalPolicy="on-request",
            sandbox="danger-full-access",
        )
    _send_frame(
        writer,
        {
            "jsonrpc": "2.0",
            "id": THREAD_OPEN_ID,
            "method": "thread/resume" if resuming else "thread/start",
            "params": params,
        },
    )
    reply = _read_reply(writer, reader, deadline, THREAD_OPEN_ID)
    error = reply.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if resuming and isinstance(message, str) and NO_ROLLOUT_TEXT in message:
            raise RunError(THREAD_MISSING, "the worker thread has nothing to resume")
        raise RunError("worker_failed", "codex fixture refused to open a thread")
    result = reply.get("result")
    thread = result.get("thread") if isinstance(result, dict) else None
    opened = thread.get("id") if isinstance(thread, dict) else None
    if not valid_thread_id(opened):
        raise RunError(
            WORKER_PROTOCOL_ERROR, "codex fixture reported an invalid thread id"
        )
    if resuming and opened != thread_id:
        raise RunError(WORKER_PROTOCOL_ERROR, "codex fixture opened a different thread")
    model = result.get("model") if isinstance(result, dict) else None
    if not isinstance(model, str):
        model = None
    return str(opened), model[:MAX_MODEL_LENGTH] if model is not None else None


class CodexAdapter:
    # The app-server protocol opens a thread and reads the agent's own answer
    # about the credential with the network unshared, so this transport can
    # shake hands without starting a turn or reaching a provider.
    has_handshake = True

    def readiness(self, spec: AdapterSpec, probe: ProbeContext) -> Reason | None:
        from romper.runs.readiness import Reason

        try:
            _run_handshake(
                probe.layout,
                probe.sandbox,
                probe.pinned,
                spec.key,
                way_out=probe.egress,
            )
        except RunError as error:
            return Reason(
                "handshake_failed",
                f"the pinned {spec.key} binary did not take the stored credential: "
                f"{error.message}",
            )
        return None

    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> CodexSession:
        return CodexSession.start(
            worktree=ctx.worktree,
            home_dir=ctx.home_dir,
            lock_fd=ctx.lock_fd,
            sandbox=ctx.sandbox,
            thread_id=ctx.thread_id,
            pinned=ctx.pinned,
            layout=ctx.layout,
            startup_timeout=(
                FIXTURE_TIMEOUT_SECONDS
                if ctx.pinned is None
                else HANDSHAKE_DEADLINE_SECONDS
            ),
            display=ctx.display,
        )

    def check_available(self, spec: AdapterSpec) -> None:
        if spec.catalog_id is None:
            ensure_codex_fixture_available()


class CodexSession:
    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        reader: _FrameReader,
        writer: _FrameWriter,
        thread_id: str,
        model: str | None = None,
        sandboxed_codex: bool = False,
    ) -> None:
        self.proc = proc
        self.reader = reader
        self.writer = writer
        self.thread_id = thread_id
        # The model this worker's thread reported, which every count of this
        # turn is recorded under.
        self.model = model
        self.sandboxed_codex = sandboxed_codex
        # The turn the worker says is running. An interrupt names it, so it
        # is known only once the worker has started the turn.
        self.turn_id: str | None = None
        # True when the worker did not end a turn it was asked to end within
        # the grace, so the driver stops it: an exit romper caused.
        self.escalated = False
        # How many server requests this worker has had answered. The count is
        # this process's, so it bounds the turn and the launch alike.
        self.requests_answered = 0
        self.items_started = 0
        self.peak_open_items = 0
        self.paths_skipped = 0
        self._closed = False
        self._verified_exit = False

    @classmethod
    def start(
        cls,
        *,
        worktree: Path,
        home_dir: Path,
        lock_fd: int,
        sandbox: launcher.WorkerLaunch | None = None,
        startup_timeout: float = FIXTURE_TIMEOUT_SECONDS,
        thread_id: str | None = None,
        pinned: PinnedBinary | None = None,
        layout: RunsLayout | None = None,
        display: launcher.DisplayLease | None = None,
    ) -> CodexSession:
        """Launch the fixture, inside the sandbox when this root has one. The
        launcher owns how the process starts. This session owns the handshake
        and the turn, which read the same way either way.

        `thread_id` names the thread of a run that already has one, which this
        session resumes instead of starting a new one. `display` is the screen
        a GUI run was given, which the launcher mounts into the sandbox."""
        proc = None
        reader: _FrameReader | None = None
        try:
            with ExitStack() as handover:
                auth_file = None
                key = None
                if pinned is not None:
                    assert layout is not None
                    credential = handover.enter_context(
                        credentials.handover(layout, "codex")
                    )
                    match credential.kind:
                        case credentials.CredentialKind.NONE:
                            raise RunError(
                                "credential_missing",
                                "no Codex run credential is stored",
                            )
                        case credentials.CredentialKind.API_KEY:
                            key = credential.key
                        case credentials.CredentialKind.ACCOUNT:
                            auth_file = credentials.account_file(credential)
                deadline = time.monotonic() + startup_timeout
                proc = launcher.start_worker(
                    script=ensure_codex_fixture_available() if pinned is None else None,
                    worktree=worktree,
                    home_dir=home_dir,
                    lock_fd=lock_fd,
                    sandbox=sandbox,
                    binary=None if pinned is None else pinned.path,
                    code_mode_host=None
                    if pinned is None or pinned.code_mode_host is None
                    else pinned.code_mode_host.path,
                    auth_file=auth_file,
                    display=display,
                )
                if key is None:
                    handover.close()
                assert proc.stdout is not None and proc.stdin is not None
                reader = _FrameReader(proc.stdout.fileno())
                writer = _FrameWriter(proc.stdin)
                _initialize(writer, reader, deadline)
                if key is not None:
                    _send_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": LOGIN_ID,
                            "method": "account/login/start",
                            "params": {"type": "apiKey", "apiKey": key},
                        },
                    )
                    login = _read_reply(writer, reader, deadline, LOGIN_ID)
                    if not isinstance(login.get("result"), dict) or "error" in login:
                        raise RunError(
                            "worker_failed", "Codex refused the run credential"
                        )
            opened, model = _open_thread(
                writer,
                reader,
                deadline,
                worktree=worktree,
                thread_id=thread_id,
                sandboxed_codex=pinned is not None,
            )
            return cls(
                proc=proc,
                reader=reader,
                writer=writer,
                thread_id=opened,
                model=model,
                sandboxed_codex=pinned is not None,
            )
        except BaseException:
            if reader is not None:
                reader.close()
            if proc is not None:
                _reap_process_group(proc)
            raise

    def close(self) -> None:
        if self._closed:
            return
        self.reader.close()
        _reap_process_group(self.proc)
        self._closed = True

    def verify_exited(self) -> None:
        if self.escalated:
            return
        if not self._verified_exit or self.proc.poll() != 0:
            raise RunError(
                "worker_failed",
                "codex fixture did not exit cleanly before snapshot",
            )

    def worker_counts(self) -> dict[str, int] | None:
        if not self.sandboxed_codex:
            return None
        return {
            "frames": self.reader.frames_read,
            "bytes": self.reader.bytes_read,
            "items_started": self.items_started,
            "peak_open_items": self.peak_open_items,
            "paths_skipped": self.paths_skipped,
        }

    def _finish_process(self, deadline: float) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        remaining = max(0.2, deadline - time.monotonic())
        try:
            rc = self.proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise RunError(
                "worker_timeout", "codex fixture did not exit in time"
            ) from None
        if rc != 0:
            raise RunError("worker_failed", "codex fixture exited non-zero")
        self._verified_exit = True

    def run_turn(
        self,
        *,
        prompt: str,
        on_event: Callable[[str, dict[str, object]], None],
        on_started: Callable[[], None] | None = None,
        on_request: Callable[[dict[str, object]], None] | None = None,
        on_usage: Callable[[usage.Advance | usage.Fault], None] | None = None,
        read_control: Callable[[], tuple[Control, int | None]] | None = None,
        check_egress: Callable[[], None] | None = None,
        should_abandon: Callable[[], bool] | None = None,
        claim_steer: Callable[[int], str | None] | None = None,
        on_steer: Callable[[int, str | None], None] | None = None,
        interrupt: Interrupt = Interrupt.PROTOCOL,
        idle_timeout: float | None = FIXTURE_TIMEOUT_SECONDS,
        turn_timeout: float | None = None,
    ) -> TurnOutcome:
        """Send the turn's input and read the turn to its end.

        `on_started` runs once, when the worker reports the turn started: the
        worker has accepted the input, so the turn is its own from then on. A
        failure before that is a failed launch, not a failed turn.

        `on_request` records one server request, before its reply is written
        (D8). It is called for every request, whatever the reply is, so no
        denial can be dropped.

        `on_usage` gets every advance of the worker's token totals this turn
        accepts, and the one fault that ends the counting. The accept rule and
        the baseline live in the `TurnUsage` built here, so they last exactly
        as long as the turn does.

        When the control read finds a pending steer, `claim_steer` marks it
        sent and returns its prompt. The driver writes it as `turn/steer`;
        `on_steer` gets each reply, with None for delivered or the rejection code.

        Each poll asks `check_egress` whether the rules this worker's traffic
        is judged by are still the ones romper wrote. It raises when they are
        not, which fails the turn at once: a worker reaching out under rules
        romper did not write is not given a grace to finish in.

        Each poll reads `read_control` once. A stop or an interrupt, or a turn
        past `turn_timeout` seconds, asks the worker to interrupt once. A worker
        that does not end the turn within the grace is left for the caller to
        stop, with `escalated` set. Returns how the turn ended: the timeout
        when the driver decided it, else the worker's own report.
        During cancellation, a `store_unavailable` control read waits for the
        next poll. The settle reads the stored control state again.

        `idle_timeout` is how long the worker may say nothing before its turn
        fails `worker_timeout`. It bounds one read, not the whole turn:
        `turn_timeout` is the turn's own bound, and a worker that keeps
        reporting runs until it (3C-B-8).
        """
        if idle_timeout is None:
            idle_timeout = (
                (turn_timeout or 0) + CANCEL_GRACE_SECONDS
                if self.sandboxed_codex
                else BACKGROUND_FIXTURE_TIMEOUT_SECONDS
            )
        read_timeout = idle_timeout
        steers_sent: dict[int, int] = {}
        turn_usage = usage.TurnUsage(self.model)

        def abandon_poll() -> bool:
            """Raise as soon as the daemon is shutting down. The turn is
            abandoned rather than cancelled, because a cancelled turn settles
            and this one is left for the daemon's own settle."""
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned("the run daemon is shutting down")
            return False

        def send_steer(seq: int) -> None:
            """D5: the claim commits first, then the frame goes out, so a
            steer is written at most once."""
            if claim_steer is None or self.turn_id is None:
                return
            text = claim_steer(seq)
            if text is None:
                return
            steers_sent[STEER_ID_BASE + seq] = seq
            _send_frame(
                self.writer,
                {
                    "jsonrpc": "2.0",
                    "id": STEER_ID_BASE + seq,
                    "method": "turn/steer",
                    "params": {
                        "threadId": self.thread_id,
                        "expectedTurnId": self.turn_id,
                        "input": [{"type": "text", "text": text}],
                    },
                },
            )

        def egress_poll() -> None:
            """The one place the egress check is asked from. The caller bounds
            how often it reads the kernel, so this asks on every frame and
            every idle poll: a worker that floods frames leaves the reader no
            idle moment, and cancelling a turn is no reason to stop watching
            whose rules its traffic runs under (3C-B-7)."""
            if check_egress is not None:
                check_egress()

        operator_control = Control.RUN
        timed_out = False

        def control_poll() -> bool:
            nonlocal operator_control, timed_out
            abandon_poll()
            self.writer.pump()
            egress_poll()
            steer_seq = None
            if read_control is not None and operator_control is not Control.STOP:
                try:
                    operator_control, steer_seq = read_control()
                except RunError as error:
                    if not cancel_wanted or error.code != "store_unavailable":
                        raise
            if cancel_wanted:
                return False
            timed_out = turn_timed_out(started, turn_timeout)
            if timed_out or operator_control is not Control.RUN:
                return True
            if steer_seq is not None:
                send_steer(steer_seq)
            return False

        started = time.monotonic()
        abandon_poll()
        # A stop that is already pending still sends the turn: the run's
        # driver read the run before it spawned this worker, so the turn
        # starts and the loop below interrupts it as soon as the worker names
        # it.
        params: dict[str, object] = {
            "threadId": self.thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if self.sandboxed_codex:
            params["sandboxPolicy"] = {"type": "dangerFullAccess"}
        _send_frame(
            self.writer,
            {
                "jsonrpc": "2.0",
                "id": TURN_START_ID,
                "method": "turn/start",
                "params": params,
            },
        )

        cancel_wanted = False
        cancel_sent = False
        # When the worker must have ended a turn romper asked it to end. Until
        # then every read is bounded by the idle timeout alone.
        cancel_deadline: float | None = None
        turn_completed = False
        turn_responded = False
        completed_status: str | None = None
        response_status: str | None = None
        response_turn: str | None = None
        # The items the worker has started and not finished. A worker that
        # keeps more than the bound open at once has its turn failed, so
        # neither this set nor what each item holds can grow without end.
        open_items: dict[str, _CommandOutput | None] = {}

        def read_deadline() -> float:
            """When the read about to start gives up: the idle bound, and the
            cancel's grace once romper has asked for the turn to end.

            The whole turn is bounded by `turn_timeout`, which the poll decides
            and the settle writes. A read deadline measured from the turn's
            start would end every turn before the configured timeout could ever
            fire (3C-B-8).
            """
            idle = time.monotonic() + read_timeout
            return idle if cancel_deadline is None else min(idle, cancel_deadline)

        def _want_cancel() -> None:
            """Start the grace and interrupt once the worker accepts the turn."""
            nonlocal cancel_wanted, cancel_deadline
            if not cancel_wanted:
                cancel_wanted = True
                grace = (
                    SIGNAL_INTERRUPT_GRACE_SECONDS
                    if interrupt is Interrupt.SIGINT
                    else CANCEL_GRACE_SECONDS
                )
                cancel_deadline = time.monotonic() + grace
            _flush_cancel()

        def _flush_cancel() -> None:
            nonlocal cancel_sent
            if cancel_sent or not cancel_wanted or self.turn_id is None:
                return
            cancel_sent = True
            if interrupt is Interrupt.SIGINT:
                signal_group(self.proc, signal.SIGINT)
                return
            _send_frame(
                self.writer,
                {
                    "jsonrpc": "2.0",
                    "id": TURN_INTERRUPT_ID,
                    "method": "turn/interrupt",
                    "params": {
                        "threadId": self.thread_id,
                        "turnId": self.turn_id,
                    },
                },
            )

        def answer_request(frame: dict[str, object], method: str) -> None:
            """Record one server request, then deny it (Decision 16).

            The record commits before the reply is written (D8), so a crash in
            between leaves a record with no reply and never a grant. A request
            with no refusal reply, and the last request the limit allows, are
            answered with a JSON-RPC error and end the turn.
            """
            denial = DENIALS.get(method, NO_DENIAL)
            reply = denial.after if cancel_sent else denial.before
            self.requests_answered += 1
            at_limit = self.requests_answered >= MAX_SERVER_REQUESTS
            code = (
                APPROVAL_LIMIT
                if at_limit
                else (APPROVAL_REFUSED if reply is None else None)
            )
            if on_request is not None:
                on_request(
                    {
                        "method": recorded_method(method),
                        "kind": denial.kind,
                        "decision": DECLINED if code is None else REFUSED,
                        **(
                            {}
                            if code is None
                            else {
                                "reason": APPROVAL_LIMIT
                                if at_limit
                                else NO_REFUSAL_REPLY
                            }
                        ),
                        "request": request_digest(frame.get("params")),
                    }
                )
            if code is None:
                _send_frame(
                    self.writer,
                    {"jsonrpc": "2.0", "id": frame["id"], "result": reply},
                )
                return
            _send_frame(
                self.writer,
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "error": {
                        "code": REFUSAL_ERROR_CODE,
                        "message": REFUSAL_ERROR_MESSAGE,
                    },
                },
            )
            raise RunError(
                code, f"codex worker request {recorded_method(method)} was refused"
            )

        while not (turn_completed and turn_responded):
            # A worker that floods frames never leaves the reader idle, so
            # what still has to go out is written from here too, and the
            # egress check is asked from here too.
            self.writer.pump()
            egress_poll()
            try:
                frame = self.reader.read_frame(read_deadline(), on_poll=control_poll)
            except RunError as error:
                signal_exit = (
                    cancel_sent
                    and interrupt is Interrupt.SIGINT
                    and isinstance(error, _WorkerExited)
                )
                grace_expired = (
                    cancel_wanted
                    and error.code == "worker_timeout"
                    and self.turn_id is not None
                )
                if not (signal_exit or grace_expired):
                    raise
                # Teardown still drains the group and scope before snapshotting.
                self.escalated = True
                return (
                    TurnOutcome.TURN_TIMEOUT if timed_out else TurnOutcome.INTERRUPTED
                )
            if frame is None:
                _want_cancel()
                continue
            frame_id = frame.get("id")
            requested = frame.get("method")
            if frame_id is not None and isinstance(requested, str):
                # A server request, told apart from a reply by its method:
                # JSON-RPC numbers each direction on its own, so a worker's
                # request ids collide with the ones romper sends.
                answer_request(frame, requested)
                continue
            steer_seq = (
                steers_sent.pop(frame_id, None) if isinstance(frame_id, int) else None
            )
            if steer_seq is not None:
                # A refused steer is the worker's answer, not a failed turn.
                if on_steer is not None:
                    on_steer(steer_seq, WORKER_REJECTED if "error" in frame else None)
                continue
            if "error" in frame:
                raise RunError("worker_failed", "codex fixture reported an error")
            allowed_statuses = (
                frozenset({TURN_COMPLETED, TURN_INTERRUPTED})
                if cancel_wanted
                else frozenset({TURN_COMPLETED})
            )
            if self.sandboxed_codex:
                allowed_statuses |= {TURN_FAILED, TURN_INTERRUPTED}
            if frame.get("id") == TURN_INTERRUPT_ID:
                # The interrupt's own reply carries nothing; the turn ends in
                # its own notification.
                if not isinstance(frame.get("result"), dict):
                    raise RunError(
                        "worker_failed", "codex fixture interrupt reply was invalid"
                    )
                continue
            if frame.get("id") == TURN_START_ID:
                result = frame.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                response_turn, response_status = self._turn_identity(
                    turn, allowed_statuses | {TURN_IN_PROGRESS}
                )
                turn_responded = True
                continue
            method = frame.get("method")
            params = frame.get("params")
            if not isinstance(method, str):
                raise RunError(
                    "worker_failed", "codex fixture emitted unexpected frame"
                )
            if method not in TURN_NOTIFICATIONS:
                continue
            if not isinstance(params, dict) or params.get("threadId") != self.thread_id:
                raise RunError("worker_failed", "codex fixture thread mismatch")
            if method == "turn/started":
                turn = params.get("turn")
                turn_id = turn.get("id") if isinstance(turn, dict) else None
                if not isinstance(turn_id, str) or not turn_id:
                    raise RunError("worker_failed", "codex fixture turn/started failed")
                if self.turn_id is not None:
                    # One session runs one turn. A second start would move the
                    # turn romper's own interrupt names, so it ends this turn
                    # instead (3C-B-6).
                    raise RunError(
                        WORKER_PROTOCOL_ERROR, "codex fixture started a second turn"
                    )
                self.turn_id = turn_id
                if on_started is not None:
                    on_started()
                _flush_cancel()
            elif method == "item/started":
                if self.turn_id is None:
                    raise RunError(
                        "worker_failed", "codex fixture sent an item before its turn"
                    )
                item_id = self._item_id(params)
                item = params["item"]
                assert isinstance(item, dict)
                if item_id in open_items:
                    raise RunError(
                        WORKER_PROTOCOL_ERROR, "Codex reopened an active item"
                    )
                if item.get("type") == "commandExecution":
                    command = item.get("command")
                    if not isinstance(command, str):
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "Codex sent an invalid command"
                        )
                    open_items[item_id] = _CommandOutput()
                    on_event(
                        "tool.started",
                        {
                            "item_id": item_id,
                            "command": command[:MAX_ITEM_OUTPUT_BYTES],
                        },
                    )
                else:
                    open_items[item_id] = None
                self.items_started += 1
                self.peak_open_items = max(self.peak_open_items, len(open_items))
                if len(open_items) > MAX_OPEN_ITEMS:
                    raise RunError(
                        WORKER_OUTPUT_LIMIT,
                        "codex fixture kept more items open than one turn allows",
                    )
            elif method == "item/completed":
                if self.turn_id is None:
                    raise RunError(
                        "worker_failed", "codex fixture sent an item before its turn"
                    )
                output = open_items.pop(self._item_id(params), None)
                self._read_item(params, on_event, output)
            elif method == "item/commandExecution/outputDelta":
                item_id = params.get("itemId")
                delta = params.get("delta")
                if not isinstance(item_id, str) or not isinstance(delta, str):
                    raise RunError(
                        WORKER_PROTOCOL_ERROR, "Codex sent invalid command output"
                    )
                output = open_items.get(item_id)
                if output is not None:
                    output.append(delta)
            elif method == "thread/tokenUsage/updated":
                if self.turn_id is None:
                    # A resumed thread reports what it has already counted
                    # before it starts the turn. Those tokens belong to the
                    # turns that spent them, so this report is the turn's
                    # baseline alone: it reaches no row, and the store has no
                    # turn of this worker's to take counts for yet.
                    turn_usage.thread_total(params)
                    continue
                reported = turn_usage.report(params)
                if reported is not None and on_usage is not None:
                    on_usage(reported)
            elif method == "turn/completed":
                turn = params.get("turn")
                _, completed_status = self._turn_identity(turn, allowed_statuses)
                turn_completed = True

        if self.turn_id is None:
            raise RunError("worker_failed", "codex fixture never started the turn")
        if (
            response_turn != self.turn_id
            or completed_status is None
            or response_status not in (TURN_IN_PROGRESS, completed_status)
        ):
            raise RunError("worker_failed", "codex fixture turn status mismatched")
        self._finish_process(
            min(read_deadline(), time.monotonic() + EXIT_GRACE_SECONDS)
        )
        if timed_out:
            return TurnOutcome.TURN_TIMEOUT
        if completed_status == TURN_FAILED:
            raise RunError("worker_failed", "Codex reported a failed turn")
        return OUTCOME_BY_STATUS[completed_status]

    def _read_command(
        self,
        item: dict[str, object],
        on_event: Callable[[str, dict[str, object]], None],
        output: _CommandOutput | None,
    ) -> None:
        """One command item the worker finished, as one event: the part of its
        output romper keeps, whether there was more, and how much there was in
        all. The whole output never reaches the store, however long it is."""
        status = item.get("status")
        command = item.get("command")
        if (
            not isinstance(command, str)
            # A status of its own kind is still the worker's word, so it is
            # read as text before any lookup: an unhashable value in a set
            # lookup raises where no caller reads a worker's error (3C-B-10).
            or not isinstance(status, str)
            or status not in COMMAND_STATUSES
        ):
            raise RunError(
                WORKER_PROTOCOL_ERROR, "codex fixture emitted invalid commandExecution"
            )
        aggregate = item.get("aggregatedOutput")
        exit_code = item.get("exitCode")
        if (aggregate is not None and not isinstance(aggregate, str)) or (
            exit_code is not None and type(exit_code) is not int
        ):
            raise RunError(
                WORKER_PROTOCOL_ERROR, "codex fixture emitted invalid command output"
            )
        if output is None:
            output = _CommandOutput()
        if not output.length and aggregate is not None:
            output.append(aggregate)
        if output.length:
            on_event(
                "command.output",
                {
                    "item_id": str(item["id"]),
                    "status": status,
                    "length": output.length,
                    "truncated": output.length > len(output.kept),
                    "text": output.kept.decode("utf-8", "ignore"),
                },
            )
        on_event(
            "tool.finished",
            {
                "item_id": item["id"],
                "command": command[:MAX_ITEM_OUTPUT_BYTES],
                "status": status,
                "exit_code": exit_code,
            },
        )

    def _turn_identity(self, turn: object, allowed: frozenset[str]) -> tuple[str, str]:
        if not isinstance(turn, dict):
            raise RunError("worker_failed", "codex fixture turn was invalid")
        turn_id = turn.get("id")
        status = turn.get("status")
        if (
            not isinstance(turn_id, str)
            or not turn_id
            or (self.turn_id is not None and turn_id != self.turn_id)
            or not isinstance(turn.get("items"), list)
            or not isinstance(status, str)
            or status not in allowed
        ):
            raise RunError("worker_failed", "codex fixture turn did not complete")
        return turn_id, status

    def _item_id(self, params: dict[str, object]) -> str:
        """The id of the item one notification names, parsed where it enters:
        an item with no id could be neither counted nor closed."""
        item = params.get("item")
        if not isinstance(item, dict):
            raise RunError("worker_failed", "codex worker item was invalid")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise RunError("worker_failed", "codex worker item had no id")
        return item_id

    def _read_item(
        self,
        params: dict[str, object],
        on_event: Callable[[str, dict[str, object]], None],
        output: _CommandOutput | None,
    ) -> None:
        """One thread item the worker finished. A patch carries every path it
        changed; romper records one event for each checkout path. A command
        carries its output; romper records one event with the part it keeps."""
        item = params.get("item")
        if not isinstance(item, dict):
            raise RunError("worker_failed", "codex worker item was invalid")
        item_type = item.get("type")
        if item_type == "fileChange":
            changes = item.get("changes")
            status = item.get("status")
            if (
                not isinstance(changes, list)
                or not changes
                # Read as text before the lookup, as a command's status is
                # (3C-B-10).
                or not isinstance(status, str)
                or status not in ALLOWED_PATCH_STATUSES
            ):
                raise RunError(
                    "worker_failed", "codex worker emitted invalid fileChange"
                )
            invalid_path = "codex worker emitted invalid fileChange path"
            reported = []
            skipped = 0
            for change in changes:
                kind = change.get("kind") if isinstance(change, dict) else None
                kind_type = kind.get("type") if isinstance(kind, dict) else None
                changed_path = change.get("path") if isinstance(change, dict) else None
                if (
                    not isinstance(changed_path, str)
                    or not isinstance(kind_type, str)
                    or kind_type not in CHANGE_STATUS_BY_KIND
                    or not isinstance(change.get("diff"), str)
                ):
                    raise RunError(
                        "worker_failed", "codex worker emitted invalid fileChange"
                    )
                if not _valid_reported_path(changed_path):
                    raise RunError("worker_failed", invalid_path)
                if self.sandboxed_codex and changed_path.startswith("/"):
                    changed_path = posixpath.normpath("/" + changed_path.lstrip("/"))
                    checkout_prefix = f"{WORKTREE_MOUNT}/"
                    if changed_path != WORKTREE_MOUNT and not changed_path.startswith(
                        checkout_prefix
                    ):
                        skipped += 1
                        continue
                    changed_path = changed_path.removeprefix(checkout_prefix)
                if any(
                    part in ("", ".", "..") or part.lower() == ".git"
                    for part in changed_path.split("/")
                ):
                    raise RunError("worker_failed", invalid_path)
                reported.append((changed_path, CHANGE_STATUS_BY_KIND[kind_type]))
            # Only a patch that was applied changed the checkout.
            if status != "completed":
                return
            self.paths_skipped += skipped
            for changed_path, change_status in reported:
                on_event(
                    "file.changed", {"path": changed_path, "status": change_status}
                )
        elif item_type == "commandExecution":
            self._read_command(item, on_event, output)
        elif item_type == "agentMessage":
            text = item.get("text")
            if not isinstance(text, str) or not text:
                raise RunError(
                    "worker_failed",
                    "codex fixture emitted invalid agentMessage",
                )
            on_event("message.assistant", {"text": text})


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
                    PROBE_LOGIN_ID,
                    "account/login/start",
                    {"type": "apiKey", "apiKey": credential.key},
                )
            account = _request(
                writer, reader, deadline, ACCOUNT_READ_ID, "account/read", {}
            )
            named = account.get("account")
            # An account naming nothing is an agent that read no account: the
            # reply has the shape and says nothing, which is not an answer.
            # The fields inside it are the pin's to name, and the pinned
            # protocol file carries no `account/*` method yet (C16).
            if not isinstance(named, dict) or not named:
                raise RunError(
                    "worker_protocol_error", "the agent named no account it reads"
                )
        finally:
            if reader is not None:
                reader.close()
            _end_probe(proc)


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
