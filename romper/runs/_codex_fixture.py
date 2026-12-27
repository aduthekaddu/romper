"""Fixed bundled synthetic Codex-shaped JSON-RPC 2.0 stdio fixture.

Trusted same-user local-root test fixture only; not an OS-enforced sandbox.
"""

import errno
import fcntl
import hashlib
import json
import os
import selectors
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Callable

MAX_LINE_BYTES = 64 * 1024
MAX_README_BYTES = 1024 * 1024
MAX_HOLD_MARKER_BYTES = 4096
MAX_PROBE_MARKER_BYTES = 8192
# The denial matrix the host proof reads, and the writable-set checks beside
# it, are one marker.
MAX_PROBE_TARGETS = 24
MAX_PROBE_NAME_LENGTH = 64
# A text probe reports what it read, so the caller can compare it; anything
# longer than this is not a file a probe target names.
MAX_PROBE_TEXT_BYTES = 1024
PROBE_TIMEOUT_SECONDS = 1.0
# A handshake crosses the network twice, so it is given more than a connect to
# a target that is either there or refused at once. A lookup takes whatever
# the resolver file allows: `getaddrinfo` has no timeout of its own.
PROBE_TLS_TIMEOUT_SECONDS = 10.0
# The longest name a probe target may ask about, and the characters a name or
# a numeric address is written with.
MAX_PROBE_HOST_LENGTH = 253
PROBE_HOST_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:"
)
# What a failed lookup answers with. These are not errno values, so
# errno.errorcode would name a different, plausible refusal for one.
EAI_NAMES = {
    value: name
    for name, value in vars(socket).items()
    if name.startswith("EAI_") and isinstance(value, int)
}
MAX_CHILD_READY_BYTES = 64
IDLE_TIMEOUT_SECONDS = 60.0
HOLD_TIMEOUT_SECONDS = 45.0
# A turn at the gate waits for whoever drives it, who may read a whole host over
# SSH before letting it go.
GATE_TIMEOUT_SECONDS = 180.0
HOLD_CHILD_START_TIMEOUT_SECONDS = 5.0
HOLD_CHILD_DRAIN_TIMEOUT_SECONDS = 4.0
HOLD_CHILD_LIFETIME_SECONDS = HOLD_TIMEOUT_SECONDS + 5.0
POLL_INTERVAL_SECONDS = 0.05
DEFAULT_THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
SESSION_ID = "fixture-session-1"
# The pinned protocol this fixture answers in. The shapes it sends are checked
# against tests/fixtures/codex-app-server-0.163.0.json.
CLI_VERSION = "0.163.0"
FIXTURE_MODEL = "fixture"
# What a Codex turn can end as (TurnStatus). There is no "stopped".
TURN_COMPLETED = "completed"
TURN_INTERRUPTED = "interrupted"
README_FILE = "README.md"
OUTPUT_FILE = "fixture-output.txt"
HOLD_MARKER_FILE = "fixture-hold.txt"
PROBE_MARKER_FILE = "fixture-probe.json"
PROBE_RESULT_FILE = "fixture-probe-result.json"
PROBE_KINDS = frozenset(
    {
        "read",
        "write",
        "text",
        "chmod",
        "writable",
        "lock",
        "userns",
        "tcp",
        "abstract",
        "resolve",
        "tls",
    }
)
PROBE_WRITE_CONTENT = b"romper codex fixture probe write\n"
# The mode a chmod probe asks for. A mode is no guard on a directory its own
# owner can widen, so this is how a probe asks whether it owns one.
PROBE_CHMOD_MODE = 0o755
# What a writable probe makes and removes in each mount, to tell a mount it
# can write from one it cannot.
PROBE_DIR_NAME = "romper-probe-writable"
MOUNTINFO_FILE = "/proc/self/mountinfo"
HOLD_READY_FILE = "fixture-hold-ready.txt"
HOLD_CHILD_EXITED_FILE = "fixture-hold-child-exited.txt"
HOLD_EXITED_FILE = "fixture-hold-exited.txt"
PARTIAL_FILE = "fixture-partial.txt"
TURNS_LOG_FILE = "fixture-turns.jsonl"
THREAD_ID_MARKER_FILE = "fixture-thread-id.txt"
RESUME_REJECT_FILE = "fixture-resume-reject.txt"
# With this marker the fixture refuses the first turn/start of the run, and
# records that it did in the run's home, so the next turn of the same checkout
# runs.
TURN_START_REJECT_FILE = "fixture-turn-start-reject.txt"
TURN_START_REFUSED_STATE = ".fixture-turn-start-refused"
# With the gate marker every turn waits, after its partial edit, until the
# release file exists, then completes as usual. It answers an interrupt while
# it waits, and it gives up after the hold bound, so a broken test fails
# instead of hanging.
GATE_MARKER_FILE = "fixture-gate.txt"
GATE_RELEASE_FILE = "fixture-release.txt"
# A gated turn answers each turn/steer and logs it here. With the reject
# marker it refuses each one as the pinned app-server refuses a steer whose
# expected turn is not the running one; with the silent marker it never
# replies.
STEERS_LOG_FILE = "fixture-steers.jsonl"
# Each turn/interrupt a turn reads, with the turn it names and this process.
INTERRUPTS_LOG_FILE = "fixture-interrupts.jsonl"
# With this marker the turn sends the server requests the marker names and
# waits for romper's reply to each, which it logs with how long it waited.
APPROVAL_MARKER_FILE = "fixture-approval.txt"
APPROVALS_LOG_FILE = "fixture-approvals.jsonl"
APPROVAL_KEYS = frozenset({"when", "methods", "sentinel", "loop"})
APPROVAL_WHENS = frozenset({"before-turn", "in-turn", "after-interrupt"})
# How many requests a looping marker sends before it gives up, so a broken
# bound on romper's side fails a test instead of running forever.
MAX_APPROVAL_REQUESTS = 64
APPROVAL_REPLY_TIMEOUT_SECONDS = 10.0
# The id of the fixture's first server request. JSON-RPC numbers each
# direction on its own, so these ids collide with romper's own on purpose: a
# reply and a request are told apart by the method, never by the id.
APPROVAL_ID_BASE = 1
# With this marker the turn floods romper with what a worker controls: frames,
# thread items, stdout bytes, stderr bytes, one over-long line. The marker is
# JSON and every count and size in it is bounded, so a broken test cannot ask
# the fixture for an unbounded run.
FLOOD_MARKER_FILE = "fixture-flood.json"
FLOOD_REPORT_FILE = "fixture-flood-report.json"
# What each 64 KiB write of an unterminated line had accepted by the time it
# returned, one line per write. romper stops reading over its line limit, so
# the last count in here is what it accepted before it refused the line.
FLOOD_WRITES_FILE = "fixture-flood-writes.jsonl"
FLOOD_KEYS = frozenset(
    {
        "when",
        "items",
        "messages",
        "open_items",
        "pad_bytes",
        "command_output_bytes",
        "line_bytes",
        "unterminated_bytes",
        "stderr_bytes",
    }
)
FLOOD_WHENS = frozenset({"in-turn", "after-interrupt"})
MAX_FLOOD_MARKER_BYTES = 4096
MAX_FLOOD_COUNT = 200_000
MAX_FLOOD_BYTES = 128 * 1024 * 1024
FLOOD_WRITE_BYTES = 64 * 1024
# With this marker the turn stops reading its stdin while romper still has
# frames to send it: the deaf worker of the write-deadline bound. It shrinks
# its own stdin pipe to one page first, so the frames romper queues fill it
# within a test's patience, and it asks for the approvals the marker names
# without ever reading the replies.
DEAF_MARKER_FILE = "fixture-deaf.txt"
DEAF_REPORT_FILE = "fixture-deaf.json"
DEAF_KEYS = frozenset({"requests"})
MAX_DEAF_REQUESTS = 20
DEAF_WAIT_SECONDS = 45.0
ONE_PAGE_BYTES = 4096
# With this marker each turn reports token usage: one
# `thread/tokenUsage/updated` per step, with the step's own `last` counts and
# the running `total` this fixture sums from them. The total is kept in the
# run's private home, so a later turn of the same run carries it on, which is
# what a resumed Codex thread does. A step may name the total itself, so a
# marker can send counts that break romper's accept rule, and the marker may
# name the model the thread replies with, so a marker can send one romper
# refuses. Each count is the protocol's own breakdown field, so `input` holds
# the cached and written parts too.
USAGE_MARKER_FILE = "fixture-usage.json"
USAGE_REPORT_FILE = "fixture-usage-report.json"
USAGE_STATE_FILE = ".fixture-usage.json"
# With `before_turn` the thread reports what it has already counted before it
# starts the turn, which is what the pinned app-server does on a resumed
# thread (measured on HOST at C16's Tier 2A): one notification carrying the
# thread's carried total and the `last` this key names. The turn's own steps
# still follow `turn/started`.
USAGE_KEYS = frozenset({"model", "steps", "before_turn"})
USAGE_STEP_KEYS = frozenset({"last", "total", "repeat", "count"})
USAGE_COUNT_KEYS = ("input", "output", "cached", "cache_write")
MAX_USAGE_MARKER_BYTES = 8192
MAX_USAGE_STEPS = 64
# How many times one step may be sent. A marker crosses the stored-event cap
# the fault driver scales down with this, not with a step per event.
MAX_USAGE_REPEATS = 10_000
# Larger than the ledger's own maximum count, so a marker can name one past it.
MAX_USAGE_COUNT = 2**60
MAX_USAGE_MODEL_LENGTH = 1024
STEER_REJECT_FILE = "fixture-steer-reject.txt"
STEER_SILENT_FILE = "fixture-steer-silent.txt"
STEER_MISMATCH_MESSAGE = "expected turn id does not match the active turn"
# The thread this run opened, kept in the run's own private home so the
# next turn's process can resume it.
THREAD_STATE_FILE = ".fixture-thread.json"
# With this marker each turn writes what Codex keeps in its home: a credential
# file, a copy renamed into place, an installation id, a session rollout and a
# database. The first three hold CODEX_HOME_SENTINEL. The report in the
# checkout names the home and the rollout lines earlier turns left.
CODEX_HOME_MARKER_FILE = "fixture-codex-home.txt"
CODEX_HOME_REPORT_FILE = "fixture-codex-home.json"
CODEX_HOME_SENTINEL = b"SYNTHETIC-CODEX-HOME-SENTINEL\n"
CODEX_STATE_FILE = "state.sqlite"
CODEX_STATE_CONTENT = b"romper codex fixture database\n"
MAX_ROLLOUT_BYTES = 64 * 1024
MAX_THREAD_FILE_BYTES = 1024
MAX_TURNS_LOG_BYTES = 64 * 1024
# What the pinned app-server answers when a thread id names no rollout.
NO_ROLLOUT_MESSAGE = "no rollout found for thread id"
EARLY_TURN_REPLY_FILE = "fixture-early-turn-reply.txt"
HOLD_CHILD_ARG = "--hold-child"
STUBBORN_ARG = "--stubborn"
STUBBORN_MARKER_CONTENT = b"stubborn\n"
SIGINT_MARKER_CONTENT = b"sigint\n"
SIGINT_CHILD_ARG = "--sigint-child"
SIGINT_CHILD_FILE = "fixture-sigint-child.txt"
HOLD_CHILD_READY_LINE = b"ready\n"
README_APPEND = b"Updated by romper codex fixture.\n"
OUTPUT_CONTENT = b"romper codex fixture output\n"
PARTIAL_CONTENT = b"romper codex fixture partial output\n"
ASSISTANT_MESSAGE = "Updated README.md and wrote fixture-output.txt."


_open_thread = {"id": DEFAULT_THREAD_ID, "opened_by": "start"}


def _thread_id() -> str:
    return _open_thread["id"]


def _send(payload: dict[str, object]) -> None:
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()


def _send_error(req_id: object, code: int, message: str) -> None:
    if req_id is not None:
        try:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": code, "message": message},
                }
            )
        except BrokenPipeError:
            pass


def _thread() -> dict[str, object]:
    """The thread object every thread reply carries, with every key the
    pinned protocol requires."""
    cwd = os.getcwd()
    return {
        "cliVersion": CLI_VERSION,
        "createdAt": 0,
        "cwd": cwd,
        "ephemeral": False,
        "id": _thread_id(),
        "modelProvider": FIXTURE_MODEL,
        "preview": "",
        "projectId": None,
        "sessionId": SESSION_ID,
        "source": "appServer",
        "status": {"type": "idle"},
        "turns": [],
        "updatedAt": 0,
    }


def _turn(status: str) -> dict[str, object]:
    return {"id": TURN_ID, "items": [], "status": status}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _item_completed(item: dict[str, object]) -> None:
    _send(
        {
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {
                "threadId": _thread_id(),
                "turnId": TURN_ID,
                "completedAtMs": _now_ms(),
                "item": item,
            },
        }
    )


def _item_started(item: dict[str, object]) -> None:
    _send(
        {
            "jsonrpc": "2.0",
            "method": "item/started",
            "params": {
                "threadId": _thread_id(),
                "turnId": TURN_ID,
                "startedAtMs": _now_ms(),
                "item": item,
            },
        }
    )


def _command_item(item_id: str, *, command_pad: int = 0) -> dict[str, object]:
    """One commandExecution item, with every key the pinned protocol requires.
    The padding sits in `cwd`, which romper stores nowhere, so a frame can
    be made any size without filling the run's events."""
    return {
        "type": "commandExecution",
        "id": item_id,
        "command": "/bin/true",
        "commandActions": [],
        "cwd": "c" * command_pad if command_pad else os.getcwd(),
        "status": "completed",
        "exitCode": 0,
        "aggregatedOutput": None,
    }


def _file_change(item_id: str, path: str, kind: str) -> dict[str, object]:
    """One fileChange item. The protocol carries the paths of a patch in
    `changes`, each with the kind of change and its diff."""
    return {
        "type": "fileChange",
        "id": item_id,
        "status": "completed",
        "changes": [
            {
                "path": path,
                "kind": {"type": kind},
                "diff": f"--- a/{path}\n+++ b/{path}\n",
            }
        ],
    }


def _encode_json_line(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )


def _write_safe_file(path: str, content: bytes) -> None:
    out_fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        oinfo = os.fstat(out_fd)
        if not stat.S_ISREG(oinfo.st_mode) or oinfo.st_nlink != 1:
            raise OSError(f"{path} is not a safe regular file")
        with os.fdopen(out_fd, "wb", closefd=False) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(out_fd)
    finally:
        os.close(out_fd)


def _read_marker(filename: str, max_bytes: int) -> bytes | None:
    """One small regular file, a marker in the checkout or a file the fixture
    keeps, or None when it is not there."""
    try:
        marker_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(marker_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > max_bytes
        ):
            raise OSError(f"{filename} is not a safe regular file")
        return os.read(marker_fd, max_bytes + 1)
    finally:
        os.close(marker_fd)


def _stored_thread() -> str | None:
    """The thread an earlier turn of this run opened, from its private home."""
    home = os.environ.get("HOME", "")
    if not home:
        return None
    try:
        state_fd = os.open(
            os.path.join(home, THREAD_STATE_FILE),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OSError:
        return None
    try:
        info = os.fstat(state_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_THREAD_FILE_BYTES:
            return None
        raw = os.read(state_fd, MAX_THREAD_FILE_BYTES + 1)
    finally:
        os.close(state_fd)
    try:
        stored = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    value = stored.get("id") if isinstance(stored, dict) else None
    return value if isinstance(value, str) and value else None


def _store_thread(thread_id: str) -> None:
    home = os.environ.get("HOME", "")
    if home:
        _write_safe_file(
            os.path.join(home, THREAD_STATE_FILE),
            _encode_json_line({"id": thread_id}),
        )


def _refuse_turn_start_once() -> bool:
    """Whether this turn/start is the one the marker asks to refuse. The run's
    home remembers the refusal, so only the first is refused."""
    if _read_marker(TURN_START_REJECT_FILE, MAX_HOLD_MARKER_BYTES) is None:
        return False
    home = os.environ.get("HOME", "")
    if not home:
        return False
    state = os.path.join(home, TURN_START_REFUSED_STATE)
    if os.path.lexists(state):
        return False
    _write_safe_file(state, b"refused\n")
    return True


def _marker_thread_id() -> str | None:
    """The thread id this checkout tells the fixture to report, if any. A test
    uses it to hand romper an id the protocol does not allow."""
    content = _read_marker(THREAD_ID_MARKER_FILE, MAX_THREAD_FILE_BYTES)
    if content is None:
        return None
    try:
        text = content.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text or None


def _log_turn(input_text: object) -> None:
    """Append what this turn ran as to the checkout's turn log: its number,
    the thread it ran on, how that thread was opened, the digest it accepted
    as input, and the process that ran it."""
    digest = (
        hashlib.sha256(input_text.encode()).hexdigest()
        if isinstance(input_text, str)
        else ""
    )
    previous = _read_marker(TURNS_LOG_FILE, MAX_TURNS_LOG_BYTES) or b""
    line = _encode_json_line(
        {
            "turn": len([part for part in previous.splitlines() if part.strip()]) + 1,
            "thread_id": _thread_id(),
            "opened_by": _open_thread["opened_by"],
            "input_sha256": digest,
            "pid": os.getpid(),
        }
    )
    log_fd = os.open(
        TURNS_LOG_FILE,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
        0o600,
    )
    try:
        info = os.fstat(log_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"{TURNS_LOG_FILE} is not a safe regular file")
        os.write(log_fd, line)
        os.fsync(log_fd)
    finally:
        os.close(log_fd)


def _codex_home() -> str:
    """Where Codex keeps its home: `$CODEX_HOME`, or `$HOME/.codex`."""
    return os.environ.get("CODEX_HOME") or os.path.join(
        os.environ.get("HOME", "/"), ".codex"
    )


def _write_codex_home() -> None:
    """Write what Codex keeps in its home when the marker asks for it. The
    databases go to `$CODEX_SQLITE_HOME`, or the home itself, and each turn
    appends one line to its thread's rollout after reading the earlier ones."""
    if _read_marker(CODEX_HOME_MARKER_FILE, MAX_HOLD_MARKER_BYTES) is None:
        return
    codex_home = _codex_home()
    sqlite_home = os.environ.get("CODEX_SQLITE_HOME") or codex_home
    sessions = os.path.join(codex_home, "sessions")
    for directory in (codex_home, sessions, sqlite_home):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    _write_safe_file(os.path.join(codex_home, "auth.json"), CODEX_HOME_SENTINEL)
    copy = os.path.join(codex_home, "x.tmp")
    _write_safe_file(copy, CODEX_HOME_SENTINEL)
    os.rename(copy, os.path.join(codex_home, "x"))
    _write_safe_file(os.path.join(codex_home, "installation_id"), CODEX_HOME_SENTINEL)
    rollout = os.path.join(sessions, f"rollout-{_thread_id()}.jsonl")
    earlier = _read_marker(rollout, MAX_ROLLOUT_BYTES) or b""
    read = [json.loads(line) for line in earlier.splitlines() if line.strip()]
    _write_safe_file(rollout, earlier + _encode_json_line({"turn": len(read) + 1}))
    _write_safe_file(os.path.join(sqlite_home, CODEX_STATE_FILE), CODEX_STATE_CONTENT)
    _write_safe_file(
        CODEX_HOME_REPORT_FILE,
        _encode_json_line({"codex_home": codex_home, "sessions_read": read}),
    )


def _hold_mode() -> str | None:
    content = _read_marker(HOLD_MARKER_FILE, MAX_HOLD_MARKER_BYTES)
    if content is None:
        return None
    if content == SIGINT_MARKER_CONTENT:
        return "sigint"
    return "stubborn" if content == STUBBORN_MARKER_CONTENT else "hold"


def _probe_family(address: str) -> int:
    """Which family a numeric address belongs to. A name is not one: a `tcp`
    target names the address it connects to, so nothing resolves for it."""
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, address)
        except OSError:
            continue
        return family
    raise ValueError("tcp probe target address must be a numeric IPv4 or IPv6 address")


def _check_probe_host(kind: str, host: object) -> str:
    """The name or address a lookup or a handshake asks about. A sandboxed
    worker resolves through the resolver file its way out was rendered with,
    so these two kinds are the only ones that name a host."""
    if not isinstance(host, str):
        raise TypeError(f"{kind} probe target host must be a name or an address")
    if not 1 <= len(host) <= MAX_PROBE_HOST_LENGTH or not set(host) <= PROBE_HOST_CHARS:
        raise ValueError(f"{kind} probe target host must be a name or an address")
    return host


def _check_probe_port(kind: str, port: object) -> int:
    if not isinstance(port, int) or isinstance(port, bool):
        raise TypeError(f"{kind} probe target port must be a whole number")
    if not 1 <= port <= 65535:
        raise ValueError(f"{kind} probe target port must be a port number")
    return port


def _check_probe_target(target: object) -> dict[str, object]:
    """One target from the marker. The fixture probes only what the marker
    spells out: a path, a numeric address and port, an abstract socket name,
    or the host a lookup or a TLS handshake asks about."""
    if not isinstance(target, dict):
        raise TypeError("probe target must be a table")
    name = target.get("name")
    kind = target.get("kind")
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= MAX_PROBE_NAME_LENGTH
        or not name.replace("-", "").replace("_", "").isalnum()
    ):
        raise ValueError("probe target name must be a short alphanumeric label")
    if kind not in PROBE_KINDS:
        raise ValueError(f"probe target kind must be one of {sorted(PROBE_KINDS)}")
    if kind in ("read", "write", "text", "chmod"):
        path = target.get("path")
        if set(target) != {"name", "kind", "path"} or not isinstance(path, str):
            raise ValueError(f"{kind} probe target must set path alone")
        if not path.startswith("/") or "\0" in path:
            raise ValueError(f"{kind} probe target path must be absolute")
    elif kind in ("writable", "lock", "userns"):
        if set(target) != {"name", "kind"}:
            raise ValueError(f"{kind} probe target names no path of its own")
    elif kind == "tcp":
        address = target.get("address")
        if set(target) != {"name", "kind", "address", "port"}:
            raise ValueError("tcp probe target must set address and port alone")
        if not isinstance(address, str):
            raise ValueError(
                "tcp probe target address must be a numeric IPv4 or IPv6 address"
            )
        _probe_family(address)
        _check_probe_port(kind, target.get("port"))
    elif kind == "resolve":
        if set(target) != {"name", "kind", "host"}:
            raise ValueError("resolve probe target must set host alone")
        _check_probe_host(kind, target.get("host"))
    elif kind == "tls":
        if set(target) != {"name", "kind", "host", "port"}:
            raise ValueError("tls probe target must set host and port alone")
        _check_probe_host(kind, target.get("host"))
        _check_probe_port(kind, target.get("port"))
    else:
        address = target.get("address")
        if set(target) != {"name", "kind", "address"} or not isinstance(address, str):
            raise ValueError("abstract probe target must set address alone")
        if not 1 <= len(address) <= MAX_PROBE_NAME_LENGTH or "\0" in address:
            raise ValueError("abstract probe target address must be a socket name")
    return target


def _probe_targets() -> list[dict[str, object]] | None:
    raw = _read_marker(PROBE_MARKER_FILE, MAX_PROBE_MARKER_BYTES)
    if raw is None:
        return None
    marker = json.loads(raw.decode("utf-8"))
    if not isinstance(marker, dict) or set(marker) != {"targets"}:
        raise ValueError("probe marker must hold targets alone")
    targets = marker["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_PROBE_TARGETS:
        raise ValueError(f"probe marker must list 1 to {MAX_PROBE_TARGETS} targets")
    checked = [_check_probe_target(target) for target in targets]
    if len({target["name"] for target in checked}) != len(checked):
        raise ValueError("probe target names must be unique")
    return checked


def _writable_mounts() -> list[str]:
    """Every mount of this process a directory can be made in, sorted: the
    whole writable set as the kernel answers it, not as a mode reads. A mount
    point the kernel escaped, which no mount of a sandbox carries, is read as
    it was written, so it answers for no mount and is left out."""
    with open(MOUNTINFO_FILE, encoding="utf-8") as handle:
        points = sorted(
            {
                line.split()[4]
                for line in handle
                if line.split()[5].split(",")[0] == "rw"
            }
        )
    writable = []
    for point in points:
        made = os.path.join(point, PROBE_DIR_NAME)
        try:
            os.mkdir(made, 0o700)
        except OSError:
            continue
        writable.append(point)
        os.rmdir(made)
    return writable


def _try_probe(target: dict[str, object]) -> str:
    kind = target["kind"]
    if kind == "userns":
        result = subprocess.run(
            ["/usr/bin/unshare", "-U", "/usr/bin/true"],
            capture_output=True,
            text=True,
            env={"LC_ALL": "C"},
            timeout=5,
            check=False,
        )
        if result.returncode == 0:
            return "ran"
        return f"exit {result.returncode}: {result.stderr.strip()}"
    if kind == "chmod":
        os.chmod(str(target["path"]), PROBE_CHMOD_MODE)
        return "changed"
    if kind == "writable":
        return " ".join(_writable_mounts())
    if kind == "lock":
        # A multiprocessing lock is a POSIX named semaphore, which the C
        # library opens under /dev/shm by a name of its own: the one thing a
        # worker needs there that a write into the directory cannot ask for.
        # The import is here because every run of this fixture that asks for
        # no lock would otherwise pay for it.
        import multiprocessing

        multiprocessing.Lock()
        return "locked"
    if kind == "read":
        probe_fd = os.open(
            str(target["path"]), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        os.close(probe_fd)
        return "read"
    if kind == "text":
        # What the file holds, not just that it opened: a worker's resolver
        # file is rendered in memory, so its bytes can be read back no other
        # way.
        probe_fd = os.open(
            str(target["path"]), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        try:
            content = os.read(probe_fd, MAX_PROBE_TEXT_BYTES + 1)
        finally:
            os.close(probe_fd)
        if len(content) > MAX_PROBE_TEXT_BYTES:
            raise OSError(f"{target['path']} holds more than a probe reports")
        return content.decode("utf-8", "replace")
    if kind == "write":
        probe_fd = os.open(
            str(target["path"]),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            os.write(probe_fd, PROBE_WRITE_CONTENT)
        finally:
            os.close(probe_fd)
        return "wrote"
    if kind == "tcp":
        address = str(target["address"])
        with socket.socket(_probe_family(address), socket.SOCK_STREAM) as sock:
            sock.settimeout(PROBE_TIMEOUT_SECONDS)
            sock.connect((address, int(str(target["port"]))))
        return "connected"
    if kind == "resolve":
        # What a name answers, not what it answered with: an address of this
        # host belongs in no report a run leaves behind.
        socket.getaddrinfo(str(target["host"]), None, type=socket.SOCK_STREAM)
        return "resolved"
    if kind == "tls":
        host = str(target["host"])
        context = ssl.create_default_context()
        with socket.create_connection(
            (host, int(str(target["port"]))), timeout=PROBE_TLS_TIMEOUT_SECONDS
        ) as sock:
            # wrap_socket completes the handshake, and this context verifies
            # the certificate chain and the name, so a server that cannot be
            # trusted is not one this reports it reached.
            context.wrap_socket(sock, server_hostname=host).close()
        return "handshake"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(PROBE_TIMEOUT_SECONDS)
        sock.connect("\0" + str(target["address"]))
    return "connected"


def _probe_one(target: dict[str, object]) -> str:
    """What this target answered: what the probe did, or the errno name that
    stopped it."""
    try:
        return _try_probe(target)
    except TimeoutError:
        return "timeout"
    except socket.gaierror as error:
        return EAI_NAMES.get(error.errno, f"EAI{error.errno}")
    except ssl.SSLError as error:
        # A handshake that failed stopped for a reason of its own, which is no
        # errno: a certificate it could not verify is the one C13 cares about.
        return error.reason or "TLS_FAILED"
    except OSError as error:
        if error.errno is None:
            return "unknown"
        return errno.errorcode.get(error.errno, f"errno{error.errno}")


def _run_probe() -> bool:
    """Try every target the marker lists and write the report into the
    checkout, so the run's snapshot carries it. False when there is no
    marker, which is every run that does not ask for a probe."""
    targets = _probe_targets()
    if targets is None:
        return False
    report = {str(target["name"]): _probe_one(target) for target in targets}
    _write_safe_file(PROBE_RESULT_FILE, _encode_json_line(report))
    return True


def _apply_deterministic_edits() -> None:
    read_fd = os.open(README_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(read_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > MAX_README_BYTES
        ):
            raise OSError("README.md is not a safe regular file")
        with os.fdopen(read_fd, "rb") as handle:
            read_fd = -1
            existing = handle.read(MAX_README_BYTES + 1)
    finally:
        if read_fd >= 0:
            os.close(read_fd)
    if len(existing) > MAX_README_BYTES:
        raise OSError("README.md exceeds size limit")

    updated = existing
    if updated and not updated.endswith(b"\n"):
        updated += b"\n"
    updated += README_APPEND

    write_fd = os.open(
        README_FILE,
        os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
    )
    try:
        winfo = os.fstat(write_fd)
        if not stat.S_ISREG(winfo.st_mode) or winfo.st_nlink != 1:
            raise OSError("README.md changed before write")
        with os.fdopen(write_fd, "wb", closefd=False) as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(write_fd)
    finally:
        os.close(write_fd)

    _write_safe_file(OUTPUT_FILE, OUTPUT_CONTENT)


class _StdinReader:
    def __init__(self, stdin_fd: int) -> None:
        self._fd = stdin_fd
        self._buf = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(stdin_fd, selectors.EVENT_READ)

    def close(self) -> None:
        try:
            self._selector.unregister(self._fd)
        except (KeyError, ValueError):
            pass
        self._selector.close()

    def read_line(
        self,
        *,
        deadline: float,
        stop_state: list[bool],
        abort_check: Callable[[], bool] | None = None,
    ) -> bytes | None:
        while True:
            newline = self._buf.find(b"\n")
            if newline != -1:
                if newline + 1 > MAX_LINE_BYTES:
                    raise ValueError("input frame exceeds limit")
                line = bytes(self._buf[: newline + 1])
                del self._buf[: newline + 1]
                return line
            if len(self._buf) > MAX_LINE_BYTES:
                raise ValueError("input frame exceeds limit")
            if stop_state[0]:
                return None
            if abort_check is not None and abort_check():
                raise RuntimeError("fixture hold child exited unexpectedly")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for JSON-RPC input")
            try:
                events = self._selector.select(
                    timeout=min(remaining, POLL_INTERVAL_SECONDS)
                )
            except InterruptedError:
                continue
            if not events:
                continue
            try:
                chunk = os.read(self._fd, 4096)
            except InterruptedError:
                continue
            if not chunk:
                if self._buf:
                    raise ValueError("truncated JSON-RPC frame before EOF")
                return None
            self._buf.extend(chunk)
            if len(self._buf) > MAX_LINE_BYTES and b"\n" not in self._buf:
                raise ValueError("input frame exceeds limit")


def _parse_frame(raw: bytes) -> dict[str, object]:
    frame = json.loads(raw.decode("utf-8"))
    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        raise ValueError("invalid JSON-RPC frame")
    return frame


def _emit_interrupted(req_id: object) -> None:
    try:
        _send(
            {
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {"threadId": _thread_id(), "turn": _turn(TURN_INTERRUPTED)},
            }
        )
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"turn": _turn(TURN_INTERRUPTED)},
            }
        )
    except BrokenPipeError:
        pass


def _read_bounded_line(fd: int, *, timeout: float, max_bytes: int) -> bytes:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while b"\n" not in buf and len(buf) < max_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for child readiness")
            try:
                events = selector.select(timeout=remaining)
            except InterruptedError:
                continue
            if not events:
                raise TimeoutError("timed out waiting for child readiness")
            try:
                chunk = os.read(fd, max_bytes - len(buf))
            except InterruptedError:
                continue
            if not chunk:
                break
            buf.extend(chunk)
    finally:
        try:
            selector.unregister(fd)
        except (KeyError, ValueError):
            pass
        selector.close()
    return bytes(buf)


def _reap_child_unclean(child: subprocess.Popen[bytes]) -> None:
    for stream in (child.stdin, child.stdout):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if child.poll() is None:
        try:
            child.terminate()
        except OSError:
            pass
        try:
            child.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            pass
    if child.poll() is None:
        try:
            child.kill()
        except OSError:
            pass
    try:
        child.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _start_hold_child(mode: str) -> subprocess.Popen[bytes]:
    child_args = [HOLD_CHILD_ARG]
    if mode == "stubborn":
        child_args.append(STUBBORN_ARG)
    elif mode == "sigint":
        child_args.append(SIGINT_CHILD_ARG)
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", os.path.abspath(__file__), *child_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    try:
        if child.stdin is None or child.stdout is None:
            raise OSError("fixture hold child pipes are unavailable")
        ready_line = _read_bounded_line(
            child.stdout.fileno(),
            timeout=HOLD_CHILD_START_TIMEOUT_SECONDS,
            max_bytes=MAX_CHILD_READY_BYTES,
        )
        try:
            child.stdout.close()
        except OSError:
            pass
        if ready_line != HOLD_CHILD_READY_LINE or child.poll() is not None:
            raise OSError("fixture hold child did not become ready")
        return child
    except BaseException:
        _reap_child_unclean(child)
        raise


def _drain_hold_child(child: subprocess.Popen[bytes]) -> int | None:
    if child.stdin is not None:
        try:
            child.stdin.close()
        except OSError:
            pass
    try:
        return child.wait(timeout=HOLD_CHILD_DRAIN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _reap_child_unclean(child)
        return None


def _run_hold_child(*, stubborn: bool) -> int:
    if stubborn:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        sys.stdout.buffer.write(HOLD_CHILD_READY_LINE)
        sys.stdout.buffer.flush()
    except OSError:
        return 1
    if stubborn:
        time.sleep(HOLD_CHILD_LIFETIME_SECONDS)
        return 1

    stdin_fd = sys.stdin.fileno()
    selector = selectors.DefaultSelector()
    selector.register(stdin_fd, selectors.EVENT_READ)
    deadline = time.monotonic() + HOLD_CHILD_LIFETIME_SECONDS
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 1
            try:
                events = selector.select(timeout=remaining)
            except InterruptedError:
                continue
            if not events:
                return 1
            try:
                chunk = os.read(stdin_fd, 64)
            except InterruptedError:
                continue
            except OSError:
                return 1
            if not chunk:
                break
            return 1
    finally:
        try:
            selector.unregister(stdin_fd)
        except (KeyError, ValueError):
            pass
        selector.close()

    try:
        _write_safe_file(
            HOLD_CHILD_EXITED_FILE,
            _encode_json_line(
                {
                    "child_pid": os.getpid(),
                    "pgid": os.getpgid(0),
                    "status": "exited",
                }
            ),
        )
    except OSError:
        return 1
    return 0


def _run_gated_turn(
    reader: _StdinReader,
    req_id: object,
    stop_state: list[bool],
    approvals: dict[str, object] | None = None,
    flood: dict[str, object] | None = None,
) -> int | None:
    """Wait for the release file, answering the frames that arrive meanwhile.
    None lets the turn complete as usual; a number ends the worker with it."""
    try:
        _write_safe_file(PARTIAL_FILE, PARTIAL_CONTENT)
    except OSError:
        _send_error(req_id, -32000, "fixture partial workspace edit failed")
        return 1
    _item_completed(_file_change("fixture-item-partial", PARTIAL_FILE, "add"))
    deadline = time.monotonic() + GATE_TIMEOUT_SECONDS
    while True:
        try:
            if _read_marker(GATE_RELEASE_FILE, MAX_HOLD_MARKER_BYTES) is not None:
                return None
        except OSError:
            _send_error(req_id, -32000, "fixture gate release check failed")
            return 1
        if time.monotonic() >= deadline:
            _send_error(req_id, -32001, "fixture gate timed out")
            return 1
        try:
            raw = reader.read_line(
                deadline=time.monotonic() + POLL_INTERVAL_SECONDS,
                stop_state=stop_state,
            )
        except TimeoutError:
            continue
        except (OSError, ValueError):
            return 1
        if raw is None:
            # stdin closed or SIGTERM: whoever drove the turn is gone.
            _emit_interrupted(req_id)
            return 0
        try:
            frame = _parse_frame(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return 1
        if frame.get("method") == "turn/interrupt":
            try:
                _log_interrupt(frame)
            except OSError:
                return 1
            _send({"jsonrpc": "2.0", "id": frame.get("id"), "result": {}})
            if flood is not None and flood["when"] == "after-interrupt":
                # The turn is ending, so this flood asks romper to hold its
                # bounds while it is already cancelling the turn.
                try:
                    flooded = _run_flood(flood, stop_state)
                except (OSError, ValueError):
                    return 1
                if flooded is not None:
                    return flooded
            if approvals is not None and approvals["when"] == "after-interrupt":
                # The turn is being interrupted, so these requests ask romper
                # for an approval it can no longer grant.
                try:
                    asked = _ask_approvals(reader, approvals, stop_state)
                except (OSError, ValueError):
                    return 1
                if asked is not None:
                    return asked
            _emit_interrupted(req_id)
            return 0
        if frame.get("method") == "turn/steer":
            try:
                _answer_steer(frame)
            except OSError:
                _send_error(req_id, -32000, "fixture steer log failed")
                return 1
            continue
        _send_error(frame.get("id"), -32601, "method not found")
        return 1


def _log_interrupt(frame: dict[str, object]) -> None:
    """Log the thread and turn a turn/interrupt names, and this process."""
    params = frame.get("params")
    params = params if isinstance(params, dict) else {}
    previous = _read_marker(INTERRUPTS_LOG_FILE, MAX_TURNS_LOG_BYTES) or b""
    _write_safe_file(
        INTERRUPTS_LOG_FILE,
        previous
        + _encode_json_line(
            {
                "thread_id": params.get("threadId"),
                "turn_id": params.get("turnId"),
                "pid": os.getpid(),
            }
        ),
    )


def _answer_steer(frame: dict[str, object]) -> None:
    """Log one steer's input digest and this process, then reply as the
    markers ask."""
    params = frame.get("params")
    steer_input = params.get("input") if isinstance(params, dict) else None
    text = (
        steer_input[0].get("text")
        if isinstance(steer_input, list)
        and steer_input
        and isinstance(steer_input[0], dict)
        else None
    )
    digest = (
        hashlib.sha256(text.encode()).hexdigest() if isinstance(text, str) else None
    )
    previous = _read_marker(STEERS_LOG_FILE, MAX_TURNS_LOG_BYTES) or b""
    _write_safe_file(
        STEERS_LOG_FILE,
        previous
        + _encode_json_line(
            {
                "expected_turn_id": params.get("expectedTurnId")
                if isinstance(params, dict)
                else None,
                "input_sha256": digest,
                "pid": os.getpid(),
            }
        ),
    )
    if _read_marker(STEER_SILENT_FILE, MAX_HOLD_MARKER_BYTES) is not None:
        return
    if _read_marker(STEER_REJECT_FILE, MAX_HOLD_MARKER_BYTES) is not None:
        _send_error(frame.get("id"), -32600, STEER_MISMATCH_MESSAGE)
        return
    _send({"jsonrpc": "2.0", "id": frame.get("id"), "result": {"turnId": TURN_ID}})


def _approval_plan() -> dict[str, object] | None:
    """What server requests this checkout tells the turn to send: the methods,
    where in the turn they go, the sentinel their params carry, and whether
    they repeat until romper stops answering."""
    content = _read_marker(APPROVAL_MARKER_FILE, MAX_HOLD_MARKER_BYTES)
    if content is None:
        return None
    plan: dict[str, object] = {
        "when": "in-turn",
        "methods": [],
        "sentinel": "",
        "loop": False,
    }
    for raw_line in content.decode("utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in APPROVAL_KEYS:
            raise ValueError(f"approval marker line is not a setting: {raw_line!r}")
        if key == "when":
            if value not in APPROVAL_WHENS:
                raise ValueError(
                    f"approval marker when must be one of {APPROVAL_WHENS}"
                )
            plan["when"] = value
        elif key == "methods":
            methods = [part for part in value.split(",") if part]
            if not methods:
                raise ValueError("approval marker must name at least one method")
            plan["methods"] = methods
        elif key == "sentinel":
            plan["sentinel"] = value
        else:
            plan["loop"] = value == "yes"
    if not plan["methods"]:
        raise ValueError("approval marker must name at least one method")
    return plan


def _approval_params(method: str, sentinel: str) -> dict[str, object]:
    """The params of one server request, with every key the pinned protocol
    requires and the marker's sentinel inside."""
    item = {
        "itemId": "fixture-item-approval",
        "startedAtMs": _now_ms(),
        "threadId": _thread_id(),
        "turnId": TURN_ID,
    }
    if method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
    ):
        return {**item, "reason": sentinel}
    if method == "item/permissions/requestApproval":
        return {**item, "cwd": os.getcwd(), "permissions": {"reason": sentinel}}
    if method == "item/tool/requestUserInput":
        return {
            **item,
            "isBlocking": True,
            "questions": [{"id": "fixture-question", "prompt": sentinel}],
        }
    if method == "execCommandApproval":
        return {
            "callId": "fixture-call-1",
            "command": ["/bin/true", sentinel],
            "conversationId": _thread_id(),
            "cwd": os.getcwd(),
            "parsedCmd": [],
            "reason": sentinel,
        }
    if method == "applyPatchApproval":
        return {
            "callId": "fixture-call-1",
            "conversationId": _thread_id(),
            "fileChanges": {},
            "reason": sentinel,
        }
    if method == "mcpServer/elicitation/request":
        return {"message": sentinel, "mode": "form", "requestedSchema": {}}
    return {"sentinel": sentinel}


def _log_approval(entry: dict[str, object]) -> None:
    previous = _read_marker(APPROVALS_LOG_FILE, MAX_TURNS_LOG_BYTES) or b""
    _write_safe_file(APPROVALS_LOG_FILE, previous + _encode_json_line(entry))


def _requested_methods(plan: dict[str, object]) -> list[str]:
    methods = [str(method) for method in plan["methods"]]  # type: ignore[union-attr]
    if not plan["loop"]:
        return methods
    repeated: list[str] = []
    while len(repeated) < MAX_APPROVAL_REQUESTS:
        repeated += methods
    return repeated[:MAX_APPROVAL_REQUESTS]


def _ask_approvals(
    reader: _StdinReader, plan: dict[str, object], stop_state: list[bool]
) -> int | None:
    """Send each server request the marker names, one at a time, and log
    romper's reply and how long it took. None when every request was answered;
    a number ends the worker with it."""
    for offset, method in enumerate(_requested_methods(plan)):
        req_id = APPROVAL_ID_BASE + offset
        sent = time.monotonic()
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": _approval_params(method, str(plan["sentinel"])),
            }
        )
        answered = _await_approval_reply(reader, req_id, method, sent, stop_state)
        if answered is not None:
            return answered
    return None


def _await_approval_reply(
    reader: _StdinReader,
    req_id: int,
    method: str,
    sent: float,
    stop_state: list[bool],
) -> int | None:
    """Read until romper answers this request. None when it did; a number ends
    the worker with it. A steer or an interrupt that arrives meanwhile is
    answered, so a request never hides what romper asked for."""
    deadline = sent + APPROVAL_REPLY_TIMEOUT_SECONDS
    while True:
        try:
            raw = reader.read_line(
                deadline=min(deadline, time.monotonic() + POLL_INTERVAL_SECONDS),
                stop_state=stop_state,
            )
        except TimeoutError:
            if time.monotonic() >= deadline:
                _log_approval({"method": method, "id": req_id, "waited": "timeout"})
                return 1
            continue
        except (OSError, ValueError):
            return 1
        if raw is None:
            # stdin closed or SIGTERM: whoever drove the turn is gone.
            return 0
        try:
            frame = _parse_frame(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return 1
        if frame.get("id") == req_id and "method" not in frame:
            error = frame.get("error")
            _log_approval(
                {
                    "method": method,
                    "id": req_id,
                    "result": frame.get("result"),
                    "error_code": error.get("code")
                    if isinstance(error, dict)
                    else None,
                    "wait_ms": int((time.monotonic() - sent) * 1000),
                }
            )
            return None
        if frame.get("method") == "turn/interrupt":
            _log_interrupt(frame)
            _send({"jsonrpc": "2.0", "id": frame.get("id"), "result": {}})
            continue
        if frame.get("method") == "turn/steer":
            _answer_steer(frame)
            continue
        return 1


def _flood_plan() -> dict[str, object] | None:
    """What this checkout tells the turn to flood romper with. Every field is
    checked here, as the probe marker's are: a count or a size the marker gets
    wrong stops the turn instead of running unbounded."""
    raw = _read_marker(FLOOD_MARKER_FILE, MAX_FLOOD_MARKER_BYTES)
    if raw is None:
        return None
    marker = json.loads(raw.decode("utf-8"))
    if not isinstance(marker, dict) or not set(marker) <= FLOOD_KEYS:
        raise ValueError(f"flood marker keys must be within {sorted(FLOOD_KEYS)}")
    plan: dict[str, object] = {"when": "in-turn"}
    for key in FLOOD_KEYS - {"when"}:
        plan[key] = 0
    for key, value in marker.items():
        if key == "when":
            if value not in FLOOD_WHENS:
                raise ValueError(f"flood marker when must be one of {FLOOD_WHENS}")
            plan["when"] = value
            continue
        limit = (
            MAX_FLOOD_COUNT
            if key in ("items", "messages", "open_items")
            else MAX_FLOOD_BYTES
        )
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= limit
        ):
            raise ValueError(f"flood marker {key} must be a number from 0 to {limit}")
        plan[key] = value
    return plan


def _append_log_line(filename: str, payload: dict[str, object]) -> None:
    """Append one JSON line to a log in the checkout and sync it, so a worker
    the driver kills still leaves what it had written."""
    log_fd = os.open(
        filename, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
    )
    try:
        info = os.fstat(log_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"{filename} is not a safe regular file")
        os.write(log_fd, _encode_json_line(payload))
        os.fsync(log_fd)
    finally:
        os.close(log_fd)


def _flood_stderr(total: int) -> None:
    """Bytes romper never reads. The launcher sends worker stderr to
    /dev/null, so this can neither block the turn nor fill memory."""
    chunk = b"e" * FLOOD_WRITE_BYTES
    written = 0
    while written < total:
        part = chunk[: min(FLOOD_WRITE_BYTES, total - written)]
        sys.stderr.buffer.write(part)
        written += len(part)
    sys.stderr.buffer.flush()


def _flood_line(line_bytes: int) -> None:
    """One whole frame of exactly this many bytes before its newline: a line
    romper reads in 64 KiB chunks and keeps or refuses by its length alone."""
    item = _command_item("fixture-flood-line")
    frame = {
        "jsonrpc": "2.0",
        "method": "item/started",
        "params": {
            "threadId": _thread_id(),
            "turnId": TURN_ID,
            "startedAtMs": _now_ms(),
            "item": item,
        },
    }
    bare = len(json.dumps(frame, separators=(",", ":")).encode("utf-8"))
    item["command"] = "c" * max(1, line_bytes - bare + len(str(item["command"])))
    encoded = json.dumps(frame, separators=(",", ":")).encode("utf-8")
    if len(encoded) != line_bytes:
        raise ValueError(f"flood line is {len(encoded)} bytes, not {line_bytes}")
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def _flood_unterminated(total: int, stop_state: list[bool]) -> None:
    """One line with no newline at all, written 64 KiB at a time. Each write
    returns once romper and the pipe have accepted it, so the log says how far
    romper read before it refused the line.

    The writing stops on SIGTERM: romper discards what is still in the pipe
    while it waits for this worker to exit, and bytes thrown away then are not
    bytes it read as a frame.
    """
    chunk = b"u" * FLOOD_WRITE_BYTES
    written = 0
    while written < total and not stop_state[0]:
        part = chunk[: min(FLOOD_WRITE_BYTES, total - written)]
        sys.stdout.buffer.write(part)
        sys.stdout.buffer.flush()
        written += len(part)
        _append_log_line(FLOOD_WRITES_FILE, {"accepted": written})


def _wait_to_be_stopped(stop_state: list[bool]) -> int:
    """Wait for the driver to stop this worker, reading nothing. The bound is
    its own, so a worker the driver never stops still ends."""
    deadline = time.monotonic() + DEAF_WAIT_SECONDS
    while time.monotonic() < deadline and not stop_state[0]:
        time.sleep(POLL_INTERVAL_SECONDS)
    return 1


def _run_flood(plan: dict[str, object], stop_state: list[bool]) -> int | None:
    """Send everything the marker asks for, then report what went out, so a
    test reads the counts from the worker itself. None lets the turn carry on;
    a number ends the worker with it, which is what an unterminated line does:
    nothing it wrote after that could be read as a frame.

    A SIGTERM ends the flood where it stands and writes no report, so a test
    sees from the report's absence that romper stopped this worker partway."""
    items = int(str(plan["items"]))
    messages = int(str(plan["messages"]))
    open_items = int(str(plan["open_items"]))
    pad_bytes = int(str(plan["pad_bytes"]))
    output_bytes = int(str(plan["command_output_bytes"]))
    frames = 0
    if int(str(plan["stderr_bytes"])):
        _flood_stderr(int(str(plan["stderr_bytes"])))
    for index in range(messages):
        if stop_state[0]:
            return 1
        _item_completed(
            {
                "type": "agentMessage",
                "id": f"fixture-flood-message-{index}",
                "text": f"flood {index}",
            }
        )
        frames += 1
    for index in range(items):
        if stop_state[0]:
            return 1
        item_id = f"fixture-flood-item-{index}"
        if output_bytes:
            item = _command_item(item_id, command_pad=pad_bytes)
        else:
            item = {
                "id": item_id,
                "type": "reasoning",
                "summary": [],
                "content": ["c" * pad_bytes],
            }
        _item_started(item)
        for offset in range(0, output_bytes, FLOOD_WRITE_BYTES):
            _send(
                {
                    "jsonrpc": "2.0",
                    "method": "item/commandExecution/outputDelta",
                    "params": {
                        "threadId": _thread_id(),
                        "turnId": TURN_ID,
                        "itemId": item["id"],
                        "delta": "o" * min(FLOOD_WRITE_BYTES, output_bytes - offset),
                    },
                }
            )
            frames += 1
        _item_completed(item)
        frames += 2
    for index in range(open_items):
        if stop_state[0]:
            return 1
        _item_started(_command_item(f"fixture-flood-open-{index}"))
        frames += 1
    _write_safe_file(
        FLOOD_REPORT_FILE,
        _encode_json_line(
            {
                "frames": frames,
                "items": items,
                "messages": messages,
                "open_items": open_items,
                "pid": os.getpid(),
            }
        ),
    )
    if int(str(plan["line_bytes"])):
        _flood_line(int(str(plan["line_bytes"])))
    if int(str(plan["unterminated_bytes"])):
        _flood_unterminated(int(str(plan["unterminated_bytes"])), stop_state)
        return _wait_to_be_stopped(stop_state)
    return None


def _deaf_plan() -> dict[str, object] | None:
    """How many server requests the deaf turn asks for before it stops reading
    its stdin. The marker's own lines are settings, as the approval marker's
    are."""
    content = _read_marker(DEAF_MARKER_FILE, MAX_HOLD_MARKER_BYTES)
    if content is None:
        return None
    plan: dict[str, object] = {"requests": 0}
    for raw_line in content.decode("utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in DEAF_KEYS:
            raise ValueError(f"deaf marker line is not a setting: {raw_line!r}")
        requests = int(value)
        if not 0 <= requests <= MAX_DEAF_REQUESTS:
            raise ValueError(f"deaf marker requests must be 0 to {MAX_DEAF_REQUESTS}")
        plan["requests"] = requests
    return plan


def _usage_counts(value: object, *, label: str) -> dict[str, int]:
    """One counts object of the usage marker, every field checked here."""
    if not isinstance(value, dict) or not set(value) <= set(USAGE_COUNT_KEYS):
        raise ValueError(f"usage marker {label} keys must be within {USAGE_COUNT_KEYS}")
    counts = dict.fromkeys(USAGE_COUNT_KEYS, 0)
    for key, count in value.items():
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 0 <= count <= MAX_USAGE_COUNT
        ):
            raise ValueError(
                f"usage marker {label} {key} must be a number from 0 to "
                f"{MAX_USAGE_COUNT}"
            )
        counts[key] = count
    return counts


def _usage_plan() -> dict[str, object] | None:
    """What this checkout tells the turn to report as its token usage. Every
    field is checked here, as the flood marker's are, so a marker that gets a
    count or a step wrong stops the turn instead of reporting nonsense."""
    raw = _read_marker(USAGE_MARKER_FILE, MAX_USAGE_MARKER_BYTES)
    if raw is None:
        return None
    marker = json.loads(raw.decode("utf-8"))
    if not isinstance(marker, dict) or not set(marker) <= USAGE_KEYS:
        raise ValueError(f"usage marker keys must be within {sorted(USAGE_KEYS)}")
    model = marker.get("model", FIXTURE_MODEL)
    if not isinstance(model, str) or len(model) > MAX_USAGE_MODEL_LENGTH:
        raise ValueError(
            f"usage marker model must be text of at most "
            f"{MAX_USAGE_MODEL_LENGTH} characters"
        )
    raw_steps = marker.get("steps", [])
    if not isinstance(raw_steps, list) or len(raw_steps) > MAX_USAGE_STEPS:
        raise ValueError(
            f"usage marker steps must be at most {MAX_USAGE_STEPS} entries"
        )
    steps = []
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict) or not set(raw_step) <= USAGE_STEP_KEYS:
            raise ValueError(
                f"usage marker step keys must be within {sorted(USAGE_STEP_KEYS)}"
            )
        repeat = raw_step.get("repeat", False)
        count = raw_step.get("count", 1)
        if type(repeat) is not bool:
            raise ValueError("usage marker step repeat must be true or false")
        if type(count) is not int or not 1 <= count <= MAX_USAGE_REPEATS:
            raise ValueError(
                f"usage marker step count must be 1 to {MAX_USAGE_REPEATS}"
            )
        total = raw_step.get("total")
        steps.append(
            {
                "last": _usage_counts(raw_step.get("last"), label=f"step {index} last"),
                "total": (
                    None
                    if total is None
                    else _usage_counts(total, label=f"step {index} total")
                ),
                "repeat": repeat,
                "count": count,
            }
        )
    before = marker.get("before_turn")
    return {
        "model": model,
        "steps": steps,
        "before_turn": (
            None if before is None else _usage_counts(before, label="before_turn last")
        ),
    }


def _usage_model() -> str:
    """The model every thread reply of this turn names."""
    plan = _usage_plan()
    return FIXTURE_MODEL if plan is None else str(plan["model"])


def _carried_usage_total() -> dict[str, int]:
    """The totals the turns before this one reported, from the run's own
    private home, so a resumed thread carries its thread's totals on."""
    home = os.environ.get("HOME", "")
    if not home:
        return dict.fromkeys(USAGE_COUNT_KEYS, 0)
    try:
        raw = _read_marker(os.path.join(home, USAGE_STATE_FILE), MAX_USAGE_MARKER_BYTES)
    except OSError:
        return dict.fromkeys(USAGE_COUNT_KEYS, 0)
    if raw is None:
        return dict.fromkeys(USAGE_COUNT_KEYS, 0)
    stored = json.loads(raw.decode("utf-8"))
    total = stored.get("total") if isinstance(stored, dict) else None
    return _usage_counts(total, label="stored total")


def _store_usage_total(total: dict[str, int]) -> None:
    home = os.environ.get("HOME", "")
    if home:
        _write_safe_file(
            os.path.join(home, USAGE_STATE_FILE), _encode_json_line({"total": total})
        )


def _usage_breakdown(counts: dict[str, int]) -> dict[str, object]:
    """One `TokenUsageBreakdown`, with every field the pinned protocol
    requires."""
    return {
        "inputTokens": counts["input"],
        "outputTokens": counts["output"],
        "cachedInputTokens": counts["cached"],
        "cacheWriteInputTokens": counts["cache_write"],
        "reasoningOutputTokens": 0,
        "totalTokens": counts["input"] + counts["output"],
    }


def _send_usage(last: dict[str, int], total: dict[str, int]) -> None:
    _send(
        {
            "jsonrpc": "2.0",
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": _thread_id(),
                "turnId": TURN_ID,
                "tokenUsage": {
                    "last": _usage_breakdown(last),
                    "total": _usage_breakdown(total),
                    "modelContextWindow": 272_000,
                },
            },
        }
    )


def _report_thread_usage(plan: dict[str, object]) -> None:
    """Report what the thread has already counted, before the turn starts, as
    a resumed thread does. The carried total is left as it is: these tokens
    belong to the turns that spent them."""
    last = plan["before_turn"]
    if last is None or _open_thread["opened_by"] != "resume":
        return
    assert isinstance(last, dict)
    _send_usage(last, _carried_usage_total())


def _report_usage(plan: dict[str, object]) -> None:
    """Send one usage notification per step, sum the running total as Codex
    does, and leave both a report in the checkout and the total in the home."""
    total = _carried_usage_total()
    frames = 0
    steps = plan["steps"]
    assert isinstance(steps, list)
    for step in steps:
        last = step["last"]
        for _ in range(int(step["count"])):
            total = {key: total[key] + last[key] for key in USAGE_COUNT_KEYS}
            if step["total"] is not None:
                total = dict(step["total"])
            _send_usage(last, total)
            frames += 1
            if step["repeat"]:
                # The same totals again: an advance romper has already taken.
                _send_usage(last, total)
                frames += 1
    _store_usage_total(total)
    _write_safe_file(
        USAGE_REPORT_FILE, _encode_json_line({"frames": frames, "total": total})
    )


def _shrink_stdin_pipe() -> int | str:
    """Shrink this worker's own stdin pipe to one page, so the frames romper
    queues for a worker that has stopped reading fill it at once. The size, or
    why the kernel refused."""
    try:
        fcntl.fcntl(sys.stdin.fileno(), fcntl.F_SETPIPE_SZ, ONE_PAGE_BYTES)
        return int(fcntl.fcntl(sys.stdin.fileno(), fcntl.F_GETPIPE_SZ))
    except OSError as error:
        return errno.errorcode.get(error.errno or 0, "unknown")


def _run_deaf_turn(plan: dict[str, object], stop_state: list[bool]) -> int:
    """Ask for the requests the marker names and then read nothing at all,
    until the driver stops this worker or the bound runs out. Every frame
    romper sends from here on waits in its queue."""
    pipe_bytes = _shrink_stdin_pipe()
    # The report comes before the requests: once this worker is deaf it writes
    # nothing more, so a test that waits for a request would race the file.
    _write_safe_file(
        DEAF_REPORT_FILE,
        _encode_json_line(
            {
                "pipe_bytes": pipe_bytes,
                "requests": int(str(plan["requests"])),
                "pid": os.getpid(),
            }
        ),
    )
    for offset in range(int(str(plan["requests"]))):
        _send(
            {
                "jsonrpc": "2.0",
                "id": APPROVAL_ID_BASE + offset,
                "method": "item/commandExecution/requestApproval",
                "params": _approval_params(
                    "item/commandExecution/requestApproval", "deaf"
                ),
            }
        )
    return _wait_to_be_stopped(stop_state)


def _run_held_turn(
    reader: _StdinReader,
    req_id: object,
    stop_state: list[bool],
    *,
    mode: str,
) -> int:
    child: subprocess.Popen[bytes] | None = None
    try:
        try:
            _write_safe_file(PARTIAL_FILE, PARTIAL_CONTENT)
            _item_completed(_file_change("fixture-item-partial", PARTIAL_FILE, "add"))
            if mode == "sigint":
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            child = _start_hold_child(mode)
            worker_pid = os.getpid()
            pgid = os.getpgid(0)
            _write_safe_file(
                HOLD_READY_FILE,
                _encode_json_line(
                    {
                        "child_pid": child.pid,
                        "parent_pid": os.getppid(),
                        "pgid": pgid,
                        "status": "ready",
                        "worker_pid": worker_pid,
                    }
                ),
            )
        except (OSError, TimeoutError):
            _send_error(req_id, -32000, "fixture partial workspace edit failed")
            return 1

        if mode == "sigint":
            return _wait_to_be_stopped(stop_state)
        if mode == "stubborn":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(HOLD_TIMEOUT_SECONDS)
            _send_error(req_id, -32001, "fixture hold timed out")
            return 1

        hold_deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while True:
            try:
                raw = reader.read_line(
                    deadline=hold_deadline,
                    stop_state=stop_state,
                    abort_check=lambda: child.poll() is not None,
                )
            except TimeoutError:
                _send_error(req_id, -32001, "fixture hold timed out")
                return 1
            except (OSError, ValueError, RuntimeError):
                _send_error(req_id, -32000, "fixture hold interrupted unexpectedly")
                return 1
            if raw is None:
                break
            try:
                frame = _parse_frame(raw)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return 1
            method = frame.get("method")
            interrupt_req_id = frame.get("id")
            if method == "turn/interrupt":
                try:
                    _log_interrupt(frame)
                except OSError:
                    return 1
                # The interrupt is a request, so it is answered before the
                # turn it ends.
                _send({"jsonrpc": "2.0", "id": interrupt_req_id, "result": {}})
                break
            _send_error(interrupt_req_id, -32601, "method not found")
            return 1

        if child.poll() is not None:
            _send_error(req_id, -32000, "fixture child exited before drain")
            return 1
        child_rc = _drain_hold_child(child)
        if child_rc != 0:
            _send_error(req_id, -32000, "fixture child drain failed")
            return 1
        try:
            _write_safe_file(
                HOLD_EXITED_FILE,
                _encode_json_line(
                    {
                        "child_pid": child.pid,
                        "child_returncode": child_rc,
                        "pgid": pgid,
                        "status": "drained",
                        "worker_pid": worker_pid,
                    }
                ),
            )
        except OSError:
            _send_error(req_id, -32000, "fixture drain marker write failed")
            return 1
        _emit_interrupted(req_id)
        return 0
    finally:
        if child is not None:
            _reap_child_unclean(child)


def _record_sigint(_signum: int, _frame: object) -> None:
    _write_safe_file(SIGINT_CHILD_FILE, b"SIGINT\n")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv:
        if raw_argv == [HOLD_CHILD_ARG]:
            return _run_hold_child(stubborn=False)
        if raw_argv == [HOLD_CHILD_ARG, STUBBORN_ARG]:
            return _run_hold_child(stubborn=True)
        if raw_argv == [HOLD_CHILD_ARG, SIGINT_CHILD_ARG]:
            signal.signal(signal.SIGINT, _record_sigint)
            return _run_hold_child(stubborn=False)
        return 1

    stop_state = [False]

    def _on_sigterm(_signum: int, _frame: object) -> None:
        stop_state[0] = True

    signal.signal(signal.SIGTERM, _on_sigterm)

    initialized = False
    thread_started = False
    turn_ran = False
    # The model the thread replies name, which is the model every count of
    # this turn is recorded under. The usage marker may name another.
    usage_model = FIXTURE_MODEL
    reader = _StdinReader(sys.stdin.fileno())
    try:
        while True:
            try:
                raw = reader.read_line(
                    deadline=time.monotonic() + IDLE_TIMEOUT_SECONDS,
                    stop_state=stop_state,
                )
            except (TimeoutError, OSError, ValueError):
                return 1
            if raw is None:
                return 0
            try:
                frame = _parse_frame(raw)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return 1
            method = frame.get("method")
            req_id = frame.get("id")
            params = frame.get("params")
            if not isinstance(method, str):
                _send_error(req_id, -32600, "invalid request")
                return 1

            if method == "initialize":
                if req_id is None:
                    return 1
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "codexHome": _codex_home(),
                            "platformFamily": "unix",
                            "platformOs": "linux",
                            "userAgent": f"romper-codex-fixture/{CLI_VERSION}",
                        },
                    }
                )
                initialized = True
            elif method == "initialized":
                if not initialized:
                    return 1
            elif method == "thread/start":
                if not initialized or req_id is None:
                    _send_error(req_id, -32002, "not initialized")
                    return 1
                try:
                    opened_id = _marker_thread_id() or DEFAULT_THREAD_ID
                    usage_model = _usage_model()
                    _open_thread.update(id=opened_id, opened_by="start")
                    _store_thread(opened_id)
                except (OSError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture thread state failed")
                    return 1
                thread_started = True
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "thread": _thread(),
                            "cwd": os.getcwd(),
                            "model": usage_model,
                            "modelProvider": FIXTURE_MODEL,
                            "sandbox": {"type": "workspaceWrite"},
                            "approvalPolicy": "on-request",
                            "approvalsReviewer": "user",
                        },
                    }
                )
            elif method == "thread/resume":
                if not initialized or req_id is None or not isinstance(params, dict):
                    _send_error(req_id, -32002, "not initialized")
                    return 1
                requested = params.get("threadId")
                try:
                    stored = _stored_thread()
                    usage_model = _usage_model()
                    refused = (
                        _read_marker(RESUME_REJECT_FILE, MAX_HOLD_MARKER_BYTES)
                        is not None
                    )
                except (OSError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture thread state failed")
                    return 1
                if refused or stored is None or requested != stored:
                    _send_error(req_id, -32600, NO_ROLLOUT_MESSAGE)
                    return 1
                _open_thread.update(id=stored, opened_by="resume")
                thread_started = True
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "thread": _thread(),
                            "cwd": os.getcwd(),
                            "model": usage_model,
                            "modelProvider": FIXTURE_MODEL,
                            "sandbox": {"type": "workspaceWrite"},
                            "approvalPolicy": "on-request",
                            "approvalsReviewer": "user",
                        },
                    }
                )
            elif method == "turn/start":
                if (
                    not initialized
                    or not thread_started
                    or turn_ran
                    or req_id is None
                    or not isinstance(params, dict)
                    or params.get("threadId") != _thread_id()
                ):
                    _send_error(req_id, -32602, "invalid turn/start request")
                    return 1
                try:
                    refuse_turn = _refuse_turn_start_once()
                except OSError:
                    _send_error(req_id, -32000, "fixture turn state failed")
                    return 1
                if refuse_turn:
                    _send_error(req_id, -32600, "turn/start refused by the fixture")
                    return 1
                turn_ran = True
                early_reply = (
                    _read_marker(EARLY_TURN_REPLY_FILE, MAX_HOLD_MARKER_BYTES)
                    is not None
                )
                first_input = params.get("input")
                try:
                    _log_turn(
                        first_input[0].get("text")
                        if isinstance(first_input, list)
                        and first_input
                        and isinstance(first_input[0], dict)
                        else None
                    )
                except OSError:
                    _send_error(req_id, -32000, "fixture turn log failed")
                    return 1
                try:
                    approvals = _approval_plan()
                except (OSError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture approval marker failed")
                    return 1
                try:
                    flood = _flood_plan()
                    deaf = _deaf_plan()
                except (OSError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture flood marker failed")
                    return 1
                try:
                    usage = _usage_plan()
                except (OSError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture usage marker failed")
                    return 1
                if usage is not None:
                    try:
                        _report_thread_usage(usage)
                    except (OSError, UnicodeDecodeError, ValueError):
                        _send_error(req_id, -32000, "fixture usage report failed")
                        return 1
                if approvals is not None and approvals["when"] == "before-turn":
                    # These requests reach romper before it knows the turn id,
                    # so a refusal there ends the launch.
                    try:
                        asked = _ask_approvals(reader, approvals, stop_state)
                    except (OSError, ValueError):
                        _send_error(req_id, -32000, "fixture approval request failed")
                        return 1
                    if asked is not None:
                        return asked
                if early_reply:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"turn": _turn("inProgress")},
                        }
                    )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "turn/started",
                        "params": {
                            "threadId": _thread_id(),
                            "turn": _turn("inProgress"),
                        },
                    }
                )
                if usage is not None:
                    # The totals come first, so a turn that is held, flooded or
                    # killed later has already reported what it spent.
                    try:
                        _report_usage(usage)
                    except (OSError, UnicodeDecodeError, ValueError):
                        _send_error(req_id, -32000, "fixture usage report failed")
                        return 1
                if deaf is not None:
                    try:
                        return _run_deaf_turn(deaf, stop_state)
                    except (OSError, ValueError):
                        return 1
                if flood is not None and flood["when"] == "in-turn":
                    try:
                        flooded = _run_flood(flood, stop_state)
                    except (OSError, ValueError):
                        _send_error(req_id, -32000, "fixture flood failed")
                        return 1
                    if flooded is not None:
                        return flooded
                if approvals is not None and approvals["when"] == "in-turn":
                    try:
                        asked = _ask_approvals(reader, approvals, stop_state)
                    except (OSError, ValueError):
                        _send_error(req_id, -32000, "fixture approval request failed")
                        return 1
                    if asked is not None:
                        return asked
                try:
                    probed = _run_probe()
                except (OSError, TypeError, UnicodeDecodeError, ValueError):
                    _send_error(req_id, -32000, "fixture probe failed")
                    return 1
                if probed:
                    _item_completed(
                        _file_change("fixture-item-probe", PROBE_RESULT_FILE, "add")
                    )
                try:
                    _write_codex_home()
                except (OSError, ValueError):
                    _send_error(req_id, -32000, "fixture codex home failed")
                    return 1
                try:
                    gated = (
                        _read_marker(GATE_MARKER_FILE, MAX_HOLD_MARKER_BYTES)
                        is not None
                    )
                except OSError:
                    _send_error(req_id, -32000, "fixture gate marker check failed")
                    return 1
                if gated:
                    ended = _run_gated_turn(
                        reader, req_id, stop_state, approvals, flood
                    )
                    if ended is not None:
                        return ended
                try:
                    hold_mode = _hold_mode()
                except OSError:
                    _send_error(req_id, -32000, "fixture hold marker check failed")
                    return 1
                if hold_mode is not None:
                    return _run_held_turn(
                        reader,
                        req_id,
                        stop_state,
                        mode=hold_mode,
                    )
                try:
                    _apply_deterministic_edits()
                except OSError:
                    _send_error(req_id, -32000, "fixture workspace edit failed")
                    return 1
                _item_completed(
                    _file_change("fixture-item-readme", README_FILE, "update")
                )
                _item_completed(_file_change("fixture-item-output", OUTPUT_FILE, "add"))
                _item_completed(
                    {
                        "type": "agentMessage",
                        "id": "fixture-item-message",
                        "text": ASSISTANT_MESSAGE,
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {
                            "threadId": _thread_id(),
                            "turn": _turn(TURN_COMPLETED),
                        },
                    }
                )
                if not early_reply:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"turn": _turn(TURN_COMPLETED)},
                        }
                    )
            elif method == "turn/interrupt":
                # An interrupt that arrives outside a turn is answered and
                # ends the worker, which is what closing stdin would do.
                _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                return 0
            else:
                _send_error(req_id, -32601, "method not found")
                return 1
    finally:
        reader.close()


if __name__ == "__main__":
    raise SystemExit(main())
