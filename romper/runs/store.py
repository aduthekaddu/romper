"""SQLite WAL state store for local-root coding runs."""

import hmac
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

from romper.runs import (
    FIXTURE_WORKER,
    LOCAL_CLI,
    THREAD_MISSING,
    UNPROVED_WORKER_REASONS,
    RunError,
    RunsConfig,
    check_idempotency_key,
    transitions,
    usage,
    valid_sha40,
    valid_thread_id,
    wakeup,
    webhooks,
)
from romper.runs.adapters import ADAPTERS, AdapterSpec
from romper.runs.layout import DATABASE, RunsLayout, RunsMode
from romper.runs.transitions import (
    Control,
    Delivery,
    NewTurn,
    Outcome,
    Refusal,
    RunState,
    RunView,
    SnapshotStatus,
    SteerState,
    SteerView,
    TurnOutcome,
    TurnState,
    TurnView,
)
from romper.usage.model import COUNT_FIELDS, Counts

WAL_SUFFIX = "-wal"
DB_SIDECARS = (f"{DATABASE}{WAL_SUFFIX}", f"{DATABASE}-shm", f"{DATABASE}-journal")
# The turn the daemon's driver owns: the active turn if the run has one,
# else the lowest-seq queued turn. One definition, because a claim and
# crash recovery have to mean the same turn.
DRIVEN_TURN_SQL = """
    SELECT turn_id FROM turns
    WHERE run_id = runs.run_id
      AND state IN ('running', 'interrupting', 'queued')
    ORDER BY CASE state WHEN 'queued' THEN 1 ELSE 0 END, seq
    LIMIT 1
"""
# The command line's actor, from the one place that names it.
LOCAL_CLI_ACTOR = LOCAL_CLI.actor
# How long one store call waits for a lock another connection holds, unless
# its caller has less time than that left.
BUSY_RETRY_SECONDS = 10.0
# The scrub step never blocks the daemon's poll loop: it retries on the next one.
SCRUB_BUSY_TIMEOUT_MS = 100
RUN_STATES = tuple(state.value for state in RunState)
ACTIVE_RUN_STATES = frozenset(transitions.ACTIVE_RUN_STATES)
# The states a turn ends in. A turn that reaches one is settled, and what it
# cost goes to the outbox in the same transaction (D9).
SETTLED_TURN_STATES = frozenset(TurnState) - frozenset(
    {TurnState.QUEUED, *transitions.ACTIVE_TURN_STATES}
)
SCHEMA_VERSION = 5
# Whether an artifact's row still claims a stop for the recorder unit it
# names. It is a fact about the unit, not about the artifact: a recording can
# be `failed` with its recorder proved gone, and `failed` with a recorder
# nobody could stop. Only this host seeing the unit stop drops the claim.
RECORDER_RUNNING = "running"
RECORDER_STOPPED = "stopped"
# The turn columns that hold what this turn has cost, in the ledger's order.
USAGE_COUNT_COLUMNS = tuple(f"usage_{field}" for field in COUNT_FIELDS)
USAGE_DUE_SQL = "state = ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
# A display record's own generation, as `DisplayManager.reserve` writes it.
DISPLAY_GENERATION_RE = re.compile(r"[0-9a-f]{32}")
EVENTS_DEFAULT_LIMIT = 100
EVENTS_MAX_LIMIT = 1000
# SQLite's largest INTEGER, so every accepted cursor binds as a query value.
EVENTS_MAX_CURSOR = 2**63 - 1
# The most runs one listing answers with, for every surface that lists them.
RUNS_PAGE_LIMIT = 500

CANONICAL_EVENT_TYPES = frozenset(
    {
        "run.queued",
        "run.started",
        "message.user",
        "message.assistant",
        "tool.started",
        "tool.finished",
        "command.output",
        "file.changed",
        "approval.requested",
        "artifact.created",
        "usage.updated",
        "run.finished",
    }
)

SCHEMA_V1_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        repo TEXT NOT NULL,
        agent TEXT NOT NULL,
        state TEXT NOT NULL,
        snapshot_status TEXT NOT NULL,
        resumable INTEGER NOT NULL DEFAULT 0,
        worktree_ready INTEGER NOT NULL DEFAULT 0,
        worktree TEXT NOT NULL,
        base_sha TEXT NOT NULL,
        revision_sha TEXT,
        tree_sha TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        worker TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS turns (
        turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        prompt_length INTEGER NOT NULL,
        prompt_sha256 TEXT NOT NULL,
        scope_unit TEXT,
        scope_invocation_id TEXT,
        UNIQUE(run_id, seq)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS turns_one_active
        ON turns(run_id)
        WHERE state IN ('running', 'interrupting')
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        turn_id INTEGER,
        type TEXT NOT NULL,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY(run_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        actor TEXT NOT NULL,
        repo TEXT NOT NULL,
        key TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor, repo, key)
    )
    """,
)

# Every column schema v2 holds that v1's tables do not, in the order an
# upgrade adds them. The migration adds the ones a store lacks rather than a
# fixed list, so one path builds a fresh store, upgrades a v1 one, and heals
# a v1 store built before a column of its own version existed: B19 added the
# two scope columns to the v1 DDL without bumping the version.
V2_COLUMNS = {
    "runs": (("adapter_thread_id", "TEXT"),),
    "turns": (
        ("scope_unit", "TEXT"),
        ("scope_invocation_id", "TEXT"),
        ("delivery", "TEXT NOT NULL DEFAULT 'initial'"),
        ("prompt", "TEXT"),
        ("revision_sha", "TEXT"),
        ("tree_sha", "TEXT"),
        ("snapshot_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("reason", "TEXT"),
        ("usage_state", "TEXT NOT NULL DEFAULT 'none'"),
        ("usage_model", "TEXT"),
        ("usage_input", "INTEGER"),
        ("usage_output", "INTEGER"),
        ("usage_cache_read", "INTEGER"),
        ("usage_cache_write", "INTEGER"),
    ),
}

V2_TABLE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS steers (
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        turn_id INTEGER NOT NULL REFERENCES turns(turn_id),
        state TEXT NOT NULL,
        prompt_length INTEGER NOT NULL,
        prompt_sha256 TEXT NOT NULL,
        prompt TEXT,
        reason TEXT,
        created_at TEXT NOT NULL,
        settled_at TEXT,
        PRIMARY KEY (run_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_outbox (
        event_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        turn_id INTEGER NOT NULL UNIQUE REFERENCES turns(turn_id),
        agent TEXT NOT NULL,
        model TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        input INTEGER NOT NULL,
        output INTEGER NOT NULL,
        cache_read INTEGER NOT NULL,
        cache_write INTEGER NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        delivered_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_keys (
        actor TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        key TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        action TEXT NOT NULL,
        target_seq INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (actor, run_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS store_scrub (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        pending INTEGER NOT NULL
    )
    """,
    "INSERT OR IGNORE INTO store_scrub (id, pending) VALUES (1, 0)",
)

# v3's own tables: the outgoing webhook queue and, per run, how far the sweep
# has read that run's events. `delivery` is identity("webhook", run_id, seq),
# so a resend after a crash carries the id the first attempt carried, and the
# unique key over (run_id, seq) keeps one event to one row. No column of an
# older table changes, so this step is two tables and a version.
V3_TABLE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS webhook_cursor (
        run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
        last_seq INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS webhook_outbox (
        delivery TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        type TEXT NOT NULL,
        state TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        response_status INTEGER,
        reason TEXT,
        created_at TEXT NOT NULL,
        delivered_at TEXT,
        UNIQUE (run_id, seq)
    )
    """,
)

# v1 kept the snapshot of its one turn on the run row. Each turn now owns its
# own, so the upgrade copies the run's onto the turn it belongs to. A fresh
# store holds no row, so the same statement changes nothing there.
V2_BACKFILL = """
    UPDATE turns SET
        revision_sha = (
            SELECT revision_sha FROM runs WHERE runs.run_id = turns.run_id
        ),
        tree_sha = (SELECT tree_sha FROM runs WHERE runs.run_id = turns.run_id),
        snapshot_status = (
            SELECT snapshot_status FROM runs WHERE runs.run_id = turns.run_id
        )
    WHERE revision_sha IS NULL AND tree_sha IS NULL
"""


# v4's columns on `runs`: whether the run asked for a display, and the display
# it holds while it runs. The number and the generation are written together,
# before the display's unit starts, and cleared together when the run that
# holds them releases it, so a row never names a display it cannot stop.
V4_COLUMNS = {
    "runs": (
        ("gui", "INTEGER NOT NULL DEFAULT 0"),
        ("display", "INTEGER"),
        ("display_generation", "TEXT"),
    ),
}

# v4's own table: one row per file a run left behind, which today is one
# recording per turn of a GUI run. `unit` is the exact recorder unit, written
# before that unit starts, so a teardown stops the recorder this row names and
# never a name it guessed. `media_type` comes from `artifacts.MEDIA_TYPES` and
# never from the file, and `name` is the file's name under the run's own
# `artifacts/` directory, which is the only place a run artifact is ever
# written. The unique key over (run_id, name) keeps one file to one row.
V4_TABLE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        artifact_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        turn_id INTEGER REFERENCES turns(turn_id),
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        media_type TEXT NOT NULL,
        state TEXT NOT NULL,
        bytes INTEGER,
        sha256 TEXT,
        display INTEGER,
        display_generation TEXT,
        unit TEXT,
        reason TEXT,
        created_at TEXT NOT NULL,
        finished_at TEXT,
        UNIQUE (run_id, name)
    )
    """,
)

# v5's three columns. On `runs`, whether this run still holds its agent's slot
# because nothing proved its worker gone. It is written by the settle that
# could not prove the drain, and cleared only by a pass that proves the worker
# gone, so the scheduler counts a possibly live worker and starts no second one
# beside it. A run the upgrade finds active starts at 0, because the daemon
# that runs the step settles every run it still finds active before it claims
# anything, and that settle writes the column. A run an earlier version had
# already settled is terminal and is never revisited, so the upgrade is the
# last place that can mark it, which `_hold_unproved_workers` is for.
#
# On `turns`, when the scheduler claimed the turn and so gave its run a slot.
# `started_at` is stamped later, when the agent takes the turn, so it cannot say
# when the slot was taken. A turn another turn's worker carried has no claim of
# its own, and neither has a turn an older version ran: both stay empty.
#
# On `artifacts`, whether this row still claims a stop for the recorder it
# names. What a client may fetch and whether a recorder is still running are
# two facts, and v4 held one state for both: an artifact that failed because
# its stop could not be completed read as finished, and the next start, which
# reads the rows a recording left behind, asked for no second stop. So the
# claim is its own column, dropped only once this host has seen the unit stop.
# A v4 row keeps the claim exactly where v4's own recovery would have looked.
V5_COLUMNS = {
    "runs": (("worker_held", "INTEGER NOT NULL DEFAULT 0"),),
    "turns": (("claimed_at", "TEXT"),),
    "artifacts": (("recorder", f"TEXT NOT NULL DEFAULT '{RECORDER_STOPPED}'"),),
}
V5_BACKFILL = (
    f"UPDATE artifacts SET recorder = '{RECORDER_RUNNING}' WHERE state = 'recording'"
)

# Every run an earlier version settled. The version before v5 had no column
# for a worker it could not prove gone, so the reason it wrote is all it left:
# the upgrade reads each of these runs' reason and marks the ones that say a
# process of the run may still be alive. An active run has no `run.finished`
# event, so this reaches none of them.
SETTLED_RUNS_QUERY = "SELECT DISTINCT run_id FROM events WHERE type = 'run.finished'"

# The states no driver owns a run in: settled, or waiting for a claim.
UNOWNED_STATE_NAMES = frozenset(
    str(state) for state in (*transitions.SETTLED_RUN_STATES, RunState.QUEUED)
)


@dataclass(frozen=True)
class RunsPage:
    """One page of runs, and whether the store holds more of them."""

    runs: list[dict[str, object]]
    has_more: bool


@dataclass(frozen=True)
class StreamBatch:
    """What an open event stream reads on one pass, in one snapshot.

    The run's state and its events are read together, because a run's last
    event and the state that settles it are written by one transaction: a
    settled state with nothing after the cursor means the stream has seen the
    whole run. `last_seq` is the run's own last event, which is what a client
    that reconnects past the end is told.
    """

    state: str
    last_seq: int
    events: list[dict[str, object]]


@dataclass(frozen=True)
class CreateRunResult:
    claimed: bool
    turn_id: int | None = None
    replayed_run: dict[str, object] | None = None
    # The new run as this transaction committed it.
    created_run: dict[str, object] | None = None


@dataclass(frozen=True)
class HeldWorker:
    """A settled run that still holds its agent's slot, with the scope its last
    launch recorded and the display its row still names. Nothing proved this
    worker gone, so the scheduler keeps counting the run, and the screen it
    may still be drawing on stays its own, until a drain proves otherwise. A
    local run and a run that never launched name no scope, and a run that
    asked for no screen, or whose release took, names no display."""

    run_id: str
    scope_unit: str | None
    scope_invocation_id: str | None
    display: int | None = None
    display_generation: str | None = None


@dataclass(frozen=True)
class DaemonWork:
    queued_run_ids: list[str]
    scrub_pending: int
    usage_pending: bool
    # Every run whose slot is held by a worker nothing has proven gone, and
    # every other run no driver owns that still names a display. It is read
    # with the rest of the poll's work, so the loop still opens one connection
    # for all of it.
    held_workers: list[HeldWorker]


@dataclass(frozen=True)
class RunClaim:
    """A run the daemon moved from queued to starting, and what driving it needs."""

    run_id: str
    turn_id: int
    turn_seq: int
    repo: str
    worker: str
    base_sha: str
    created_at: str
    prompt_digest: dict[str, int | str]
    # How this turn's input arrived. A resumed turn meets a checkout that is
    # already there and a revision to check it against.
    delivery: str = Delivery.INITIAL.value
    # The raw input of a turn that waited in the store for a daemon.
    prompt: str | None = None
    # The worker thread this run's turns run on, once one accepted a turn.
    thread_id: str | None = None
    # The last revision this run verified, which a resumed turn resumes from.
    revision_sha: str | None = None
    tree_sha: str | None = None
    # Whether this run asked for a screen. The display itself is reserved by
    # the daemon that drives the run, not by the row.
    gui: bool = False
    agent: str = "codex"


@dataclass(frozen=True)
class ActiveRun:
    """A run left active in the store, as crash recovery reads it."""

    run_id: str
    turn_id: int
    turn_seq: int
    repo: str
    state: str
    worktree_ready: bool
    base_sha: str
    # The revision the run's last verified turn left, which a later turn
    # builds on. None while no turn has verified one.
    revision_sha: str | None = None
    # The scope a host worker ran in, as the launch recorded it. A local run
    # has none, and a host run has none before its launch.
    scope_unit: str | None = None
    scope_invocation_id: str | None = None
    # The display this run was given, as its own launch recorded it. A run
    # that asked for no screen, and one whose display was released, hold
    # neither field.
    display: int | None = None
    display_generation: str | None = None


@dataclass(frozen=True)
class ArtifactRecord:
    """One artifact a run left work for, as recovery reads it: the row's id,
    the exact unit to stop, the turn the event belongs to, and whether the row
    still claims that unit's stop. A row whose claim has gone is a unit this
    host has seen stop, and nothing asks it again."""

    artifact_id: str
    run_id: str
    unit: str
    turn_seq: int | None
    recorder_held: bool


# The fields recovery reads about an artifact row, for the two questions it
# asks of them: what a run left to settle, and what still claims a stop.
RECORDING_WORK_SQL = (
    "SELECT a.artifact_id, a.run_id, a.unit, a.recorder, t.seq AS turn_seq "
    "FROM artifacts AS a LEFT JOIN turns AS t ON t.turn_id = a.turn_id"
)


def _artifact_record(row) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=str(row["artifact_id"]),
        run_id=str(row["run_id"]),
        unit=str(row["unit"] or ""),
        turn_seq=None if row["turn_seq"] is None else int(row["turn_seq"]),
        recorder_held=str(row["recorder"]) == RECORDER_RUNNING,
    )


@dataclass(frozen=True)
class StopRequestResult:
    settled_run: dict[str, object] | None = None
    needs_wait: bool = False


def _whole_number_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _check_private_db_file(state_fd: int, name: str) -> None:
    """Refuse a database this user does not hold as a private single-link
    regular file. It reads the entry and never opens the file: closing any
    descriptor on it drops every lock this process holds on it, including the
    one SQLite holds for each live connection, and another process's last
    close would then delete the log under them (#77)."""
    info = os.lstat(name, dir_fd=state_fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OSError("runs database must be a private single-link regular file")


def _create_db_file(state_fd: int, name: str) -> None:
    """Create the database file when there is none. A file this call created
    is a new one, so closing its descriptor drops no lock a connection
    holds."""
    try:
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=state_fd,
        )
    except FileExistsError:
        return
    os.close(fd)


def _check_sidecar(state_fd: int, name: str) -> None:
    try:
        info = os.lstat(name, dir_fd=state_fd)
    except FileNotFoundError:
        return
    # SQLite deletes -wal and -shm when its last connection closes. If that
    # happens during lstat, macOS can return the unlinked file with 0 links.
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink > 1
        or info.st_mode & 0o077
    ):
        raise OSError("runs database sidecar must be a private single-link file")


def _needs_wal_recovery(error: sqlite3.OperationalError) -> bool:
    """Whether SQLite refused this read because the WAL index needs rebuilding
    and the connection is read-only."""
    return getattr(error, "sqlite_errorname", "") == "SQLITE_READONLY_RECOVERY"


def _truncate_wal(database: Path) -> bool:
    """Checkpoint every frame of the WAL into the database and truncate it.
    True only when nothing blocked it and no frame was left behind."""
    conn = sqlite3.connect(database, timeout=10, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {SCRUB_BUSY_TIMEOUT_MS}")
        result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return tuple(result) == (0, 0, 0)


def busy_left(deadline: float | None) -> float:
    """How long a store call may wait for a lock when its caller has to be
    done by this `time.monotonic()`. With no deadline it is the usual wait."""
    if deadline is None:
        return BUSY_RETRY_SECONDS
    return max(0.0, deadline - time.monotonic())


def _busy_ms(seconds: float) -> int:
    """A wait in seconds as SQLite's busy timeout, which never goes below 0."""
    return max(0, int(seconds * 1000))


def _open_read_tx(
    database: Path, *, prepare: bool = False, busy: float = BUSY_RETRY_SECONDS
) -> sqlite3.Connection:
    """Open one read-only transaction on the runs database. Only the prepare
    step accepts a store it can still bring to this version. `busy` is how
    long, in seconds, it waits for a lock another connection holds."""
    conn = sqlite3.connect(
        f"{database.as_uri()}?mode=ro", uri=True, timeout=busy, isolation_level=None
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute(f"PRAGMA busy_timeout = {_busy_ms(busy)}")
        conn.execute("BEGIN DEFERRED")
        if prepare:
            _require_preparable_version(conn)
        else:
            _require_current_version(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def _recover_wal(database: Path, *, busy: float = BUSY_RETRY_SECONDS) -> None:
    """Let one read-write connection rebuild the WAL index a killed writer
    left behind, which a read-only connection may not do (#45). It opens an
    existing database, writes nothing itself, and closes without the
    checkpoint SQLite would otherwise run, so the index is all it changes:
    the database and its log keep their bytes until the version is read."""
    conn = sqlite3.connect(
        f"{database.as_uri()}?mode=rw", uri=True, timeout=busy, isolation_level=None
    )
    try:
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.execute(f"PRAGMA busy_timeout = {_busy_ms(busy)}")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    finally:
        conn.close()


def _open_committed_read_tx(
    database: Path, *, prepare: bool = False, busy: float = BUSY_RETRY_SECONDS
) -> sqlite3.Connection:
    """Open one read-only transaction on what the last commit holds, and
    refuse another schema version.

    SQLite reads the version from the file or its log by its own rules,
    without writing either (B6). Where it will not read until a writer
    rebuilds the log index, an open that does not checkpoint rebuilds it
    first, so the version read is still the last commit's, never the header's.
    """
    try:
        return _open_read_tx(database, prepare=prepare, busy=busy)
    except sqlite3.OperationalError as error:
        if not _needs_wal_recovery(error):
            raise
    _recover_wal(database, busy=busy)
    return _open_read_tx(database, prepare=prepare, busy=busy)


def _is_sqlite_busy(error: sqlite3.OperationalError) -> bool:
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _begin_write_tx(conn: sqlite3.Connection, busy: float = BUSY_RETRY_SECONDS) -> None:
    deadline = time.monotonic() + busy
    delay = 0.01
    while True:
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                f"PRAGMA busy_timeout = {_busy_ms(deadline - time.monotonic())}"
            )
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            if mode_row is None or str(mode_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            # Prompt text lives in this file while a turn is queued, so the
            # pages a clear frees are zeroed rather than left to be reused.
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as error:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if not _is_sqlite_busy(error) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 1.5, 0.05)


def _resolve_replayed_run(row: sqlite3.Row, *, expected_repo: str) -> dict[str, object]:
    if str(row["repo"]) != expected_repo:
        raise RunError(
            "store_unavailable",
            "idempotency record does not match the persisted run repository",
        )
    return _serialize_run(row)


def _validate_idempotency_claim(
    idempotency_key: str,
    request_sha256: str | None,
) -> str:
    check_idempotency_key(idempotency_key)
    if not isinstance(request_sha256, str) or not SHA256_HEX_RE.fullmatch(
        request_sha256
    ):
        raise ValueError("request_sha256 is required with idempotency_key")
    return request_sha256


def _lookup_existing_claim(
    conn: sqlite3.Connection,
    *,
    actor: str,
    repo: str,
    idempotency_key: str,
    request_sha256: str,
) -> dict[str, object] | None:
    existing_key = conn.execute(
        """
        SELECT request_sha256, run_id
        FROM idempotency_keys
        WHERE actor = ? AND repo = ? AND key = ?
        """,
        (actor, repo, idempotency_key),
    ).fetchone()
    if existing_key is None:
        return None
    existing_run_id = str(existing_key["run_id"])
    existing_digest = str(existing_key["request_sha256"])
    if not hmac.compare_digest(existing_digest, request_sha256):
        raise RunError(
            "idempotency_conflict",
            "idempotency key is already bound to a different create "
            f"request (run {existing_run_id})",
            run_id=existing_run_id,
        )
    existing_run = conn.execute(
        "SELECT * FROM runs WHERE run_id = ?",
        (existing_run_id,),
    ).fetchone()
    if existing_run is None:
        raise RunError(
            "store_unavailable",
            "idempotency record references a missing run",
        )
    return _resolve_replayed_run(existing_run, expected_repo=repo)


@dataclass(frozen=True)
class MessageKey:
    """A replayable request of one run: the caller's key and the digest of
    what it asked for. The actor scopes the key, as the table's primary key
    (actor, run_id, key) does."""

    key: str
    request_sha256: str
    actor: str = LOCAL_CLI_ACTOR


def _lookup_message_key(
    conn: sqlite3.Connection, *, run_id: str, replay: MessageKey
) -> int | None:
    """The seq a replay of this request returns, or None when the key is new.

    Every caller runs this inside its write transaction and before it reads
    the transition's view, so a replay never re-applies a transition and
    never refuses on the run's state. The digest separates the two outcomes a
    stored key has: the same request replays, any other request is refused.
    """
    row = conn.execute(
        """
        SELECT request_sha256, action, target_seq
        FROM message_keys
        WHERE actor = ? AND run_id = ? AND key = ?
        """,
        (replay.actor, run_id, replay.key),
    ).fetchone()
    if row is None:
        return None
    if not hmac.compare_digest(str(row["request_sha256"]), replay.request_sha256):
        raise RunError(
            "idempotency_conflict",
            f"idempotency key is already bound to a different {row['action']} "
            f"request on run {run_id}",
            run_id=run_id,
        )
    return int(row["target_seq"])


def _insert_message_key(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    replay: MessageKey,
    action: str,
    target_seq: int,
    created_at: str,
) -> None:
    """Bind the key to what this transaction applied, in that transaction, so
    no stored key names a transition that was never written. The action is
    part of the digest, so one key can only ever name one of them."""
    conn.execute(
        """
        INSERT INTO message_keys (
            actor, run_id, key, request_sha256, action, target_seq, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            replay.actor,
            run_id,
            replay.key,
            replay.request_sha256,
            action,
            target_seq,
            created_at,
        ),
    )


def _optional_text(value: object) -> str | None:
    """One nullable text column, as the row holds it."""
    return None if value is None else str(value)


def check_worker(worker: object) -> AdapterSpec:
    """Refuse a stored worker this romper does not run."""
    if not isinstance(worker, str) or worker not in ADAPTERS:
        raise RunError(
            "store_unavailable", "run names a worker this romper does not run"
        )
    return ADAPTERS[worker]


def _serialize_run(row: sqlite3.Row) -> dict[str, object]:
    check_worker(row["worker"])
    return {
        "run_id": row["run_id"],
        "repo": row["repo"],
        "agent": row["agent"],
        "worker": row["worker"],
        "state": row["state"],
        "snapshot_status": row["snapshot_status"],
        "resumable": bool(row["resumable"]),
        "worktree": row["worktree"],
        "base_sha": row["base_sha"],
        "revision_sha": row["revision_sha"],
        "tree_sha": row["tree_sha"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _serialize_usage(row: sqlite3.Row) -> dict[str, object] | None:
    """The ledger counts accepted for this turn, or None when it has none."""
    state = str(row["usage_state"])
    if state == "none":
        return None
    return {
        "state": state,
        "model": row["usage_model"],
        "input": row["usage_input"],
        "output": row["usage_output"],
        "cache_read": row["usage_cache_read"],
        "cache_write": row["usage_cache_write"],
    }


def _serialize_turn(
    row: sqlite3.Row, steers: list[dict[str, object]]
) -> dict[str, object]:
    """One turn as a caller sees it. The prompt is its digest, never its
    text."""
    return {
        "seq": int(row["seq"]),
        "state": row["state"],
        "delivery": row["delivery"],
        "reason": row["reason"],
        "prompt": {
            "length": int(row["prompt_length"]),
            "sha256": str(row["prompt_sha256"]),
        },
        "revision_sha": row["revision_sha"],
        "tree_sha": row["tree_sha"],
        "snapshot_status": row["snapshot_status"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "usage": _serialize_usage(row),
        "steers": steers,
    }


def _last_verified_revision(
    turns: list[dict[str, object]],
) -> dict[str, object] | None:
    """The newest turn a caller can read a revision from, or None."""
    for turn in reversed(turns):
        if (
            turn["snapshot_status"] == SnapshotStatus.VERIFIED.value
            and valid_sha40(turn["revision_sha"])
            and valid_sha40(turn["tree_sha"])
        ):
            return {
                "turn_seq": turn["seq"],
                "revision_sha": turn["revision_sha"],
                "tree_sha": turn["tree_sha"],
            }
    return None


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


# Every time a run's rows hold. A claim, a queued turn, a stopped one, a steer
# and an artifact each write a time with no event beside it, so the last event
# alone does not say how late a run has got. Every event is written at a time
# this rule gave, so the last of them is the latest.
RUN_TIME_QUERIES = (
    "SELECT created_at, started_at, finished_at FROM runs WHERE run_id = ?",
    "SELECT created_at FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
    "SELECT MAX(created_at), MAX(claimed_at), MAX(finished_at) "
    + "FROM turns WHERE run_id = ?",
    "SELECT MAX(created_at), MAX(settled_at) FROM steers WHERE run_id = ?",
    "SELECT MAX(created_at), MAX(finished_at) FROM artifacts WHERE run_id = ?",
)


def _monotonic_timestamp(
    conn: sqlite3.Connection,
    run_id: str,
    candidate: str,
) -> str:
    """This time, or the latest one this run already holds when the clock has
    been set back since. Every writer of a run's time asks here first."""
    candidate_dt = _parse_utc_timestamp(candidate)
    if candidate_dt is None:
        return candidate
    floor_dt = candidate_dt
    for query in RUN_TIME_QUERIES:
        for raw_ts in conn.execute(query, (run_id,)).fetchone() or ():
            parsed = _parse_utc_timestamp(raw_ts)
            if parsed is not None and parsed > floor_dt:
                floor_dt = parsed
    return candidate if floor_dt == candidate_dt else floor_dt.isoformat()


def _later(candidate: str, floor: str) -> str:
    """The later of two timestamps this store wrote."""
    candidate_dt = _parse_utc_timestamp(candidate)
    floor_dt = _parse_utc_timestamp(floor)
    if candidate_dt is None or floor_dt is None:
        return candidate
    return candidate if candidate_dt >= floor_dt else floor


def _failure_reason(conn: sqlite3.Connection, run_id: str) -> str:
    row = conn.execute(
        """
        SELECT payload_json
        FROM events
        WHERE run_id = ? AND type = 'run.finished'
        ORDER BY seq DESC
        LIMIT 1
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return "run_failed"
    try:
        payload = json.loads(str(row["payload_json"]))
    except json.JSONDecodeError:
        return "run_failed"
    reason = payload.get("reason") if isinstance(payload, dict) else None
    return reason if isinstance(reason, str) and reason else "run_failed"


def _parsed_thread_id(value: object) -> str | None:
    """A stored thread id, or None. A value a worker sent is parsed where it
    is read, so a row written by an older romper cannot reach a request."""
    text = _optional_text(value)
    if text is None:
        return None
    if not valid_thread_id(text):
        raise RunError("store_unavailable", "stored worker thread id is invalid")
    return text


def _record_thread_id(
    conn: sqlite3.Connection, *, run_id: str, turn_id: int, thread_id: str
) -> None:
    if not valid_thread_id(thread_id):
        raise RunError("worker_protocol_error", "worker thread id is invalid")
    conn.execute(
        """
        UPDATE runs SET adapter_thread_id = ?
        WHERE run_id = ? AND adapter_thread_id IS NULL AND EXISTS (
            SELECT 1 FROM turns WHERE turn_id = ? AND run_id = runs.run_id
                AND state IN ('running', 'interrupting')
        )
        """,
        (thread_id, run_id, turn_id),
    )


def _unsupported(run_id: str, state: object) -> RunError:
    return RunError(
        "store_unavailable",
        "run has an unsupported state",
        run_id=run_id,
        state=str(state),
    )


def _read_view(conn: sqlite3.Connection, run_id: str) -> RunView:
    """What the transition table judges this run's next event against, read
    inside the write transaction that will apply it."""
    row = conn.execute(
        """
        SELECT state, worker, snapshot_status, worktree_ready, resumable, base_sha,
               revision_sha, tree_sha
        FROM runs WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return RunView(state=None)
    try:
        state = RunState(str(row["state"]))
        snapshot_status = SnapshotStatus(str(row["snapshot_status"]))
    except ValueError:
        raise _unsupported(run_id, row["state"]) from None
    turns = []
    for turn_row in conn.execute(
        "SELECT turn_id, seq, state FROM turns WHERE run_id = ? ORDER BY seq",
        (run_id,),
    ).fetchall():
        try:
            turn_state = TurnState(str(turn_row["state"]))
        except ValueError:
            raise _unsupported(run_id, turn_row["state"]) from None
        turns.append(
            TurnView(
                turn_id=int(turn_row["turn_id"]),
                seq=int(turn_row["seq"]),
                state=turn_state,
            )
        )
    active = [turn for turn in turns if turn.state in transitions.ACTIVE_TURN_STATES]
    if len(active) > 1:
        raise _unsupported(run_id, row["state"])
    steers = []
    if active:
        for steer_row in conn.execute(
            "SELECT seq, state FROM steers WHERE run_id = ? AND turn_id = ? "
            "ORDER BY seq",
            (run_id, active[0].turn_id),
        ).fetchall():
            try:
                steer_state = SteerState(str(steer_row["state"]))
            except ValueError:
                raise _unsupported(run_id, steer_row["state"]) from None
            steers.append(SteerView(seq=int(steer_row["seq"]), state=steer_state))
    return RunView(
        state=state,
        capabilities=ADAPTERS.get(str(row["worker"])),
        snapshot_status=snapshot_status,
        worktree_ready=bool(row["worktree_ready"]),
        resumable=bool(row["resumable"]),
        has_verified_revision=(
            snapshot_status is SnapshotStatus.VERIFIED
            and valid_sha40(row["base_sha"])
            and valid_sha40(row["revision_sha"])
            and valid_sha40(row["tree_sha"])
        ),
        active_turn=active[0] if active else None,
        queued_turns=tuple(turn for turn in turns if turn.state is TurnState.QUEUED),
        steers=tuple(steers),
        turns=tuple(turns),
        failure_reason=(
            _failure_reason(conn, run_id) if state is RunState.FAILED else None
        ),
    )


# A run left active, with the turn its driver owns.
ACTIVE_RUN_QUERY = f"""
    SELECT runs.run_id, runs.repo, runs.state, runs.worktree_ready,
           runs.base_sha, runs.revision_sha, runs.display,
           runs.display_generation, turns.turn_id, turns.seq,
           turns.scope_unit, turns.scope_invocation_id
    FROM runs JOIN turns
        ON turns.run_id = runs.run_id
        AND turns.turn_id = ({DRIVEN_TURN_SQL})
    WHERE runs.state IN ('queued', 'starting', 'running', 'stopping')
"""


# When a run holds one of the scheduler's slots, as a predicate over `runs`:
# while it is starting, running or stopping, and after that for as long as
# `worker_held` says nothing has proven its worker gone. A run that settled
# with an undrained scope or a worker lock still held may have a process that
# writes and spends, so its slot stays taken until a drain proves otherwise
# and no second worker of that agent starts beside it. The claim transaction
# counts these rows, and so does every surface that reports how many slots
# are held, so the count a client reads is the count that gates it.
SLOT_HELD_SQL = (
    "(runs.state IN ('starting', 'running', 'stopping') OR runs.worker_held = 1)"
)

_UNOWNED_STATES_SQL = ", ".join(f"'{name}'" for name in sorted(UNOWNED_STATE_NAMES))

# Every run whose slot is held by a worker nothing proved gone, with the scope
# its last launch recorded and the display its row still names, so the pass
# that proves the worker gone asks about the exact unit that launch named and
# releases the exact screen that row holds, never a name it guessed. The claim
# loop also asks for the runs no driver owns that name a display and hold no
# slot: the stop of that display did not take, and only the row asks again.
HELD_WORKER_QUERY = f"""
    SELECT runs.run_id, held.scope_unit, held.scope_invocation_id,
           runs.display, runs.display_generation
    FROM runs
    LEFT JOIN turns AS held ON held.turn_id = (
        SELECT turn_id FROM turns
        WHERE turns.run_id = runs.run_id AND turns.scope_unit IS NOT NULL
        ORDER BY turns.turn_id DESC LIMIT 1
    )
    WHERE runs.worker_held = 1 OR (
        :displays AND runs.display IS NOT NULL
        AND runs.state IN ({_UNOWNED_STATES_SQL})
    )
    ORDER BY runs.rowid
"""

# A resume enqueues a new turn on an existing run. The turn ID is assigned
# under the store's write lock, so it orders both fresh runs and resumes. A run
# whose last worker may still be alive, or whose row still names the display of
# its last turn, waits for the pass that gives those back.
QUEUED_RUN_SQL = f"""
    SELECT runs.run_id, runs.agent, turns.turn_id,
           (runs.worker_held = 1 OR runs.display IS NOT NULL) AS waits
    FROM runs JOIN turns ON turns.turn_id = ({DRIVEN_TURN_SQL})
    WHERE runs.state = 'queued'
"""


class QueueStatus(TypedDict):
    position: int
    blocked_by: Literal["agent_limit", "global_limit"] | None


def _queue_status(
    conn: sqlite3.Connection, run_id: str, config: RunsConfig
) -> QueueStatus | None:
    row = conn.execute(
        f"""
        WITH queued AS ({QUEUED_RUN_SQL}), active AS (
            SELECT agent FROM runs WHERE {SLOT_HELD_SQL}
        )
        SELECT waiting.agent,
               (SELECT COUNT(*) FROM active) AS global_active,
               (SELECT COUNT(*) FROM active WHERE agent = waiting.agent) AS agent_active,
               (SELECT COUNT(*) FROM queued AS earlier
                WHERE earlier.agent = waiting.agent AND NOT earlier.waits
                  AND earlier.turn_id < waiting.turn_id) AS position
        FROM queued AS waiting
        WHERE waiting.run_id = ?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    blocked_by: Literal["agent_limit", "global_limit"] | None = None
    if row["agent_active"] >= config.agent(row["agent"]).max_concurrent:
        blocked_by = "agent_limit"
    elif row["global_active"] >= config.max_concurrent:
        blocked_by = "global_limit"
    return {"position": int(row["position"]), "blocked_by": blocked_by}


def _active_run(row: sqlite3.Row) -> ActiveRun:
    return ActiveRun(
        run_id=str(row["run_id"]),
        turn_id=int(row["turn_id"]),
        turn_seq=int(row["seq"]),
        repo=str(row["repo"]),
        state=str(row["state"]),
        worktree_ready=bool(row["worktree_ready"]),
        base_sha=str(row["base_sha"]),
        revision_sha=_optional_text(row["revision_sha"]),
        scope_unit=_optional_text(row["scope_unit"]),
        scope_invocation_id=_optional_text(row["scope_invocation_id"]),
        display=None if row["display"] is None else int(row["display"]),
        display_generation=_optional_text(row["display_generation"]),
    )


def _launch(conn: sqlite3.Connection, run_id: str) -> RunClaim:
    """What driving the run's next turn needs, read with its run."""
    row = conn.execute(
        f"""
        SELECT runs.repo, runs.worker, runs.base_sha, runs.created_at,
               runs.agent, runs.adapter_thread_id, runs.revision_sha, runs.tree_sha,
               runs.gui,
               turns.turn_id, turns.seq, turns.delivery, turns.prompt,
               turns.prompt_length, turns.prompt_sha256
        FROM runs JOIN turns
            ON turns.run_id = runs.run_id
            AND turns.turn_id = ({DRIVEN_TURN_SQL})
        WHERE runs.run_id = ?
        """,
        (run_id,),
    ).fetchone()
    return RunClaim(
        run_id=run_id,
        turn_id=int(row["turn_id"]),
        turn_seq=int(row["seq"]),
        repo=str(row["repo"]),
        worker=str(row["worker"]),
        base_sha=str(row["base_sha"]),
        created_at=str(row["created_at"]),
        prompt_digest={
            "length": int(row["prompt_length"]),
            "sha256": str(row["prompt_sha256"]),
        },
        delivery=str(row["delivery"]),
        prompt=_optional_text(row["prompt"]),
        thread_id=_parsed_thread_id(row["adapter_thread_id"]),
        revision_sha=_optional_text(row["revision_sha"]),
        tree_sha=_optional_text(row["tree_sha"]),
        gui=bool(row["gui"]),
        agent=str(row["agent"]),
    )


@dataclass(frozen=True)
class QueuedPrompt:
    """The input of a turn this outcome appends. The text is stored only while
    the turn is queued (O8), and only when a daemon has to read it later; the
    digest stays for good."""

    text: str | None
    digest: dict[str, int | str]


def _insert_turn(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    new_turn: NewTurn,
    created_at: str,
    prompt: QueuedPrompt,
) -> tuple[int, int]:
    """Append one turn to this run, and answer its id and its seq. The only
    place a turn row is created."""
    cursor = conn.execute(
        """
        INSERT INTO turns (
            run_id, seq, state, created_at, started_at, finished_at,
            prompt_length, prompt_sha256, prompt, delivery
        )
        SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, NULL, NULL, ?, ?, ?, ?
        FROM turns WHERE run_id = ?
        """,
        (
            run_id,
            new_turn.state.value,
            created_at,
            prompt.digest["length"],
            prompt.digest["sha256"],
            prompt.text,
            new_turn.delivery.value,
            run_id,
        ),
    )
    turn_id = int(cursor.lastrowid or 0)
    seq = int(
        conn.execute("SELECT seq FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()[
            "seq"
        ]
    )
    return turn_id, seq


def _insert_steer(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    turn_id: int,
    created_at: str,
    prompt: QueuedPrompt,
) -> int:
    """Append one pending steer to the active turn. The only place a steer
    row is created. Its text stays only until the driver claims it (W1)."""
    seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM steers WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
    )
    conn.execute(
        """
        INSERT INTO steers (
            run_id, seq, turn_id, state, prompt_length, prompt_sha256, prompt,
            reason, created_at, settled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL)
        """,
        (
            run_id,
            seq,
            turn_id,
            SteerState.PENDING.value,
            prompt.digest["length"],
            prompt.digest["sha256"],
            prompt.text,
            created_at,
        ),
    )
    return seq


def _queued_turn(
    conn: sqlite3.Connection, *, run_id: str, seq: int
) -> dict[str, object]:
    """What `message` and `resume` reply: the run and the turn the request
    owns, as this transaction holds them. A replay reads the same shape, so
    the caller cannot tell a first call from a replay of it."""
    row = conn.execute(
        "SELECT seq, state, delivery FROM turns WHERE run_id = ? AND seq = ?",
        (run_id, seq),
    ).fetchone()
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return {
        **_serialize_run(run),
        "turn": {
            "seq": int(row["seq"]),
            "state": str(row["state"]),
            "delivery": str(row["delivery"]),
        },
    }


def _steer_row(conn: sqlite3.Connection, run_id: str, seq: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT seq, state, reason, prompt, prompt_length, prompt_sha256 FROM steers WHERE run_id = ? AND seq = ?",
        (run_id, seq),
    ).fetchone()
    if row is None:
        raise RunError("store_unavailable", "steer was not found", run_id=run_id)
    return row


def _serialize_steer(row: sqlite3.Row) -> dict[str, object]:
    return {"seq": int(row["seq"]), "state": str(row["state"]), "reason": row["reason"]}


def _queue_turn_usage(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int,
    at: str | None,
    host: bool,
) -> None:
    """Write what one settling turn owes the usage ledger, in the settle's own
    transaction, so no settled turn is left without its outbox row (D9).

    The counts come from the turn row, which the driver overwrote on every
    accepted advance, so a turn nobody drove to its end still records what its
    worker reported.

    `at` is when the turn finished, and the row is timed by it. A turn a stop
    cancels while it is still queued has no such time and nothing to record,
    which is the one way a turn ends without one.
    """
    row = conn.execute(
        """
        SELECT turns.usage_state AS usage_state, turns.usage_model AS usage_model,
               turns.usage_input AS usage_input, turns.usage_output AS usage_output,
               turns.usage_cache_read AS usage_cache_read,
               turns.usage_cache_write AS usage_cache_write,
               runs.worker AS worker
        FROM turns JOIN runs ON runs.run_id = turns.run_id
        WHERE turns.turn_id = ? AND turns.run_id = ?
        """,
        (turn_id, run_id),
    ).fetchone()
    if row is None:
        raise RunError("store_unavailable", "run has no such turn")
    spec = ADAPTERS.get(row["worker"])
    if spec is None or spec.ledger_agent is None:
        return
    entry = usage.outbox_entry(
        usage_state=str(row["usage_state"]),
        model=_optional_text(row["usage_model"]),
        counts=Counts(
            *(
                0 if row[column] is None else int(row[column])
                for column in USAGE_COUNT_COLUMNS
            )
        ),
        fixture_worker=host and row["worker"] == FIXTURE_WORKER,
    )
    if entry is None:
        return
    if at is None:
        raise ValueError("a turn that ends with counts needs the time it finished")
    conn.execute(
        """
        INSERT INTO usage_outbox (
            event_id, run_id, turn_id, agent, model, timestamp, observed_at,
            input, output, cache_read, cache_write, state, reason
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            usage.event_id(run_id, turn_seq),
            run_id,
            turn_id,
            spec.ledger_agent,
            entry.model,
            at,
            at,
            *entry.counts.values(),
            entry.state,
            entry.reason,
        ),
    )


def _held_workers(
    conn: sqlite3.Connection, *, displays: bool = False
) -> list[HeldWorker]:
    """Every run whose slot a worker nothing proved gone still holds, read on
    the caller's connection. With `displays`, also every run no driver owns
    whose row names a display and holds no slot."""
    return [
        HeldWorker(
            run_id=str(row["run_id"]),
            scope_unit=_optional_text(row["scope_unit"]),
            scope_invocation_id=_optional_text(row["scope_invocation_id"]),
            display=None if row["display"] is None else int(row["display"]),
            display_generation=_optional_text(row["display_generation"]),
        )
        for row in conn.execute(HELD_WORKER_QUERY, {"displays": displays}).fetchall()
    ]


def _hold_worker(conn: sqlite3.Connection, run_id: str) -> None:
    """Keep this run's slot until something proves its worker gone.

    It is written in the same transaction as the settle that could not prove
    the drain, and before that settle's own refusals can return, so a crash in
    between can only leave the slot held, never free beside a live worker.
    """
    conn.execute("UPDATE runs SET worker_held = 1 WHERE run_id = ?", (run_id,))


def _write_outcome(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    view: RunView,
    outcome: Outcome,
    at: str | None = None,
    revision: tuple[str, str] | None = None,
    prompt: QueuedPrompt | None = None,
    events: tuple[tuple[str, str, dict[str, object]], ...] = (),
    host: bool,
) -> int | None:
    """Write one outcome of the transition table. The only place a run's or a
    turn's state changes.

    Every update is guarded on the state the view read, so a writer that lost
    its race writes nothing. The events the outcome names are written in the
    same transaction, so no settled run is left without its `run.finished`.
    Returns the id of the turn it appended, or the seq of the steer it
    appended, if any: one outcome never appends both.

    W1 belongs here too: a turn that leaves `queued`, and a steer that leaves
    `pending`, lose their raw prompt text, and the same transaction tells the
    daemon's scrub step that cleared bytes may still sit in the WAL.

    So does the usage outbox: every turn this outcome ends leaves its row here,
    whichever settle wrote the outcome, and a turn with counts and no time to
    put on them is refused. `host` says this root is a host, where a synthetic
    worker's counts are skipped rather than queued; it has no default, so an
    outcome that ends a turn cannot be written without saying which root it is
    on.
    """
    if tuple(event[0] for event in events) != outcome.events:
        raise ValueError(
            f"outcome needs events {outcome.events}, "
            f"not {tuple(event[0] for event in events)}"
        )
    columns: list[str] = []
    params: list[object] = []
    if outcome.run_state is not None:
        columns.append("state = ?")
        params.append(outcome.run_state.value)
    if outcome.worktree_ready is not None:
        columns.append("worktree_ready = ?")
        params.append(outcome.worktree_ready)
    if outcome.snapshot_status is not None:
        columns.append("snapshot_status = ?")
        params.append(outcome.snapshot_status.value)
    if outcome.resumable is not None:
        columns.append("resumable = ?")
        params.append(outcome.resumable)
    if revision is not None:
        columns += ["revision_sha = ?", "tree_sha = ?"]
        params += [revision[0], revision[1]]
    elif outcome.clears_revision:
        columns += ["revision_sha = NULL", "tree_sha = NULL"]
    if at is not None:
        if outcome.settles_run:
            columns.append("finished_at = ?")
            params.append(at)
        elif outcome.starts_turn:
            columns.append("started_at = ?")
            params.append(at)
    if columns:
        cursor = conn.execute(
            f"UPDATE runs SET {', '.join(columns)} WHERE run_id = ? AND state = ?",
            (*params, run_id, str(view.state)),
        )
        if cursor.rowcount != 1:
            raise RunError(
                "store_unavailable", "run state changed before its outcome was written"
            )
    known = {turn.turn_id: turn for turn in view.queued_turns}
    if view.active_turn is not None:
        known[view.active_turn.turn_id] = view.active_turn
    settling = view.settling_turn
    cleared_prompt = False
    settled_turns: list[tuple[int, int]] = []
    for change in outcome.turns:
        turn = known.get(change.turn_id)
        if turn is None:
            raise RunError("store_unavailable", "run has no such turn")
        turn_columns = ["state = ?"]
        turn_params: list[object] = [change.state.value]
        if at is not None and change.state is not TurnState.INTERRUPTING:
            turn_columns.append(
                "started_at = ?"
                if change.state is TurnState.RUNNING
                else "finished_at = ?"
            )
            turn_params.append(at)
        if change.reason is not None:
            turn_columns.append("reason = ?")
            turn_params.append(change.reason)
        if turn.state is TurnState.QUEUED:
            # W1: the turn is no longer waiting for a worker, so its raw text
            # has no reader left.
            turn_columns.append("prompt = NULL")
            cleared_prompt = True
        if settling is not None and change.turn_id == settling.turn_id:
            if outcome.snapshot_status is not None:
                turn_columns.append("snapshot_status = ?")
                turn_params.append(outcome.snapshot_status.value)
            if revision is not None:
                turn_columns += ["revision_sha = ?", "tree_sha = ?"]
                turn_params += [revision[0], revision[1]]
        cursor = conn.execute(
            f"UPDATE turns SET {', '.join(turn_columns)} "
            "WHERE turn_id = ? AND run_id = ? AND state = ?",
            (*turn_params, change.turn_id, run_id, turn.state.value),
        )
        if cursor.rowcount != 1:
            raise RunError(
                "store_unavailable", "turn state changed before its outcome was written"
            )
        if change.state in SETTLED_TURN_STATES:
            settled_turns.append((change.turn_id, change.seq))
    for settled_id, settled_seq in settled_turns:
        _queue_turn_usage(
            conn,
            run_id=run_id,
            turn_id=settled_id,
            turn_seq=settled_seq,
            at=at,
            host=host,
        )
    steers = {steer.seq: steer for steer in view.steers}
    for steer_change in outcome.steers:
        steer = steers.get(steer_change.seq)
        if steer is None or view.active_turn is None:
            raise RunError("store_unavailable", "run has no such steer")
        steer_columns = ["state = ?", "reason = ?"]
        steer_params: list[object] = [steer_change.state.value, steer_change.reason]
        if at is not None and steer_change.state in (
            SteerState.DELIVERED,
            SteerState.REJECTED,
        ):
            steer_columns.append("settled_at = ?")
            steer_params.append(at)
        if steer.state is SteerState.PENDING:
            # W1: the steer is no longer waiting for the driver.
            steer_columns.append("prompt = NULL")
            cleared_prompt = True
        cursor = conn.execute(
            f"UPDATE steers SET {', '.join(steer_columns)} "
            "WHERE run_id = ? AND seq = ? AND turn_id = ? AND state = ?",
            (
                *steer_params,
                run_id,
                steer.seq,
                view.active_turn.turn_id,
                steer.state.value,
            ),
        )
        if cursor.rowcount != 1:
            raise RunError(
                "store_unavailable",
                "steer state changed before its outcome was written",
            )
    new_steer_seq: int | None = None
    new_turn_id: int | None = None
    new_turn_seq: int | None = None
    if outcome.new_steer:
        if prompt is None or at is None or view.active_turn is None:
            raise ValueError("a new steer needs its turn, prompt and time")
        # A steer's seq counts per run and a turn's id counts across the
        # store, so each kind keeps its own name: an event names a turn id,
        # and a seq that reached that name would be read as another turn.
        new_steer_seq = _insert_steer(
            conn,
            run_id=run_id,
            turn_id=view.active_turn.turn_id,
            created_at=at,
            prompt=prompt,
        )
    if outcome.new_turn is not None:
        if prompt is None or at is None:
            raise ValueError("a new turn needs its prompt and the time it arrived")
        new_turn_id, new_turn_seq = _insert_turn(
            conn,
            run_id=run_id,
            new_turn=outcome.new_turn,
            created_at=at,
            prompt=prompt,
        )
    if cleared_prompt:
        conn.execute(
            "UPDATE store_scrub SET pending = pending + 1 WHERE id = 1",
        )
    event_turn: int | None = None
    event_seq: int | None = None
    if settling is not None:
        event_turn, event_seq = settling.turn_id, settling.seq
    elif outcome.turns:
        event_turn, event_seq = outcome.turns[0].turn_id, outcome.turns[0].seq
    elif new_turn_id is not None:
        event_turn, event_seq = new_turn_id, new_turn_seq
    for event_type, created_at, payload in events:
        if event_seq is not None:
            # Every payload names the turn it belongs to, so a client can map
            # an event to a turn it has read: the row's own turn id is in no
            # reply (3C-A2-3). A caller that named the seq itself keeps it.
            payload = {"turn_seq": event_seq, **payload}
        if event_type == "run.finished":
            # Every settle says which turns behind the one the run ended on
            # never ran, whichever path settled it.
            payload = {
                **payload,
                "cancelled_turns": list(outcome.cancelled_turns),
            }
        _insert_event(
            conn,
            run_id=run_id,
            turn_id=event_turn,
            event_type=event_type,
            created_at=created_at,
            payload=payload,
        )
    return new_turn_id if new_turn_id is not None else new_steer_seq


def _refuse(refusal: Refusal) -> RunError:
    """The error a caller the daemon owns raises for a refusal. A run it holds
    cannot disappear, so a missing run is a broken store, not a bad request."""
    code = "store_unavailable" if refusal.code == "run_not_found" else refusal.code
    return RunError(code, refusal.message)


def _store_version(conn: sqlite3.Connection) -> tuple[int, bool]:
    """This store's schema version and whether it holds any table at all.

    One statement reads both, so a writer that creates the schema cannot
    commit between the two reads.
    """
    version, has_tables = conn.execute(
        "SELECT user_version, EXISTS (SELECT 1 FROM sqlite_master) "
        "FROM pragma_user_version"
    ).fetchone()
    return int(version), bool(has_tables)


def _wrong_version(version: int) -> RunError:
    return RunError(
        "store_unavailable",
        f"runs database has schema version {version}; this romper reads "
        f"version {SCHEMA_VERSION}",
    )


def _no_store() -> RunError:
    """A root whose run daemon has not built the store yet. Only the daemon
    builds one, so a command that finds none refuses instead of creating it."""
    return RunError(
        "store_unavailable",
        "this root has no runs database; its run daemon builds it",
    )


def _require_current_version(conn: sqlite3.Connection) -> None:
    """Refuse every store but one at this version. Only the daemon's prepare
    step builds a store or brings one forward."""
    version, _ = _store_version(conn)
    if version != SCHEMA_VERSION:
        raise _wrong_version(version)


def _require_preparable_version(conn: sqlite3.Connection) -> None:
    """Refuse a store the prepare step cannot bring to this version, before
    WAL changes the header of the file."""
    version, has_tables = _store_version(conn)
    if version in MIGRATABLE_VERSIONS or (version == 0 and not has_tables):
        return
    raise _wrong_version(version)


def _add_columns(
    conn: sqlite3.Connection, columns: dict[str, tuple[tuple[str, str], ...]]
) -> None:
    """Add every column of these tables the store does not already hold. A
    column already there is left alone, so a step that was interrupted between
    two of its statements runs again without failing."""
    for table, definitions in columns.items():
        present = {
            str(row["name"])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for column, definition in definitions:
            if column not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """Bring a v1 store to v2: the columns it lacks, v2's own tables, and each
    v1 run's snapshot copied onto the turn it belongs to."""
    _add_columns(conn, V2_COLUMNS)
    for statement in V2_TABLE_STATEMENTS:
        conn.execute(statement)
    conn.execute(V2_BACKFILL)


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """Bring a v2 store to v3: the two webhook tables, and no row rewritten."""
    for statement in V3_TABLE_STATEMENTS:
        conn.execute(statement)


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """Bring a v3 store to v4: the display columns on `runs`, the artifacts
    table, and no row rewritten."""
    _add_columns(conn, V4_COLUMNS)
    for statement in V4_TABLE_STATEMENTS:
        conn.execute(statement)


def _hold_unproved_workers(conn: sqlite3.Connection) -> None:
    """Mark the slot of every run an earlier version settled without proving
    its worker gone.

    Those runs are terminal, and nothing revisits a terminal run, so a worker
    of one that outlived the upgrade would be counted by nothing and a second
    worker of its agent could start beside it. Marking the rows held puts them
    in front of the release pass, which frees each slot as soon as it has
    proved that worker gone, so a worker that did not survive costs one
    read-only pass and one that did keeps its slot.

    This is one of the two halves, and the reason is the weaker one: a version
    with no column for an unproved worker could settle a run `run_failed`, or
    with any ordinary worker error, and leave a worker running, so what the
    reason says is not what decides it. The other half is the start's own pass
    over the host's run scopes, which holds every settled run a process of
    which is still alive, whatever its reason. This half is what answers for a
    store with no scopes to read, a local root's, where the two reasons here
    are all a start has.
    """
    for row in conn.execute(SETTLED_RUNS_QUERY).fetchall():
        run_id = str(row["run_id"])
        if _failure_reason(conn, run_id) in UNPROVED_WORKER_REASONS:
            _hold_worker(conn, run_id)


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    """Bring a v4 store to v5: the held-worker column on `runs`, the claim
    time on `turns` and the recorder claim on `artifacts`, then what the first
    and the last have to say about the rows already there.

    The claim is held by every artifact row that was still recording and
    dropped by every row that had settled, which is what v4's own recovery
    read. The held-worker column is marked on the runs an earlier version
    settled without proving its worker gone.
    """
    _add_columns(conn, V5_COLUMNS)
    conn.execute(V5_BACKFILL)
    _hold_unproved_workers(conn)


# Each step and the version it lands on, in order. A store at a version below
# one of these takes that step, so a v1 store and a v2 store share the last
# leg, and one more version is one more row.
MIGRATIONS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (2, _migrate_to_v2),
    (3, _migrate_to_v3),
    (4, _migrate_to_v4),
    (5, _migrate_to_v5),
)
# The versions the prepare step can bring forward: the first schema, and every
# version a step lands on.
MIGRATABLE_VERSIONS = frozenset({1, *(version for version, _ in MIGRATIONS)})


def _migrate_store(conn: sqlite3.Connection) -> None:
    """Run every step this store still needs, inside the caller's
    transaction."""
    version, _ = _store_version(conn)
    for target, step in MIGRATIONS:
        if version < target:
            step(conn)


def _prepare_schema(conn: sqlite3.Connection) -> None:
    """Bring this store to the current version inside the open transaction.

    A store with no table is built from B8's frozen v1 DDL and then migrated,
    so a fresh store and an upgraded one come out of one path. It is decided
    inside the transaction, because another writer may have built the schema
    since this connection first looked.
    """
    version, has_tables = _store_version(conn)
    if version == SCHEMA_VERSION:
        return
    if version == 0 and not has_tables:
        for statement in SCHEMA_V1_STATEMENTS:
            conn.execute(statement)
        # The header still reads 0 until this transaction commits, and every
        # step is above 0, so the fresh schema takes all of them.
        version = 1
    if version not in MIGRATABLE_VERSIONS:
        raise _wrong_version(version)
    _migrate_store(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


# Which runs the write transaction on this thread has written an event for.
# A transaction is one thread's, and a nested one is impossible (two write
# transactions on one store from one thread would deadlock), so the set is
# thread-local and the wakeups happen when the outermost one commits.
class _Writing(threading.local):
    """The set this thread's write transaction collects, or None outside
    one."""

    woken: set[str] | None = None


_WRITING = _Writing()


def _event_written(run_id: str) -> None:
    if _WRITING.woken is not None:
        _WRITING.woken.add(run_id)


def _serialize_artifact(row: sqlite3.Row) -> dict[str, object]:
    """One artifact as every surface answers it.

    It carries no path and no unit: a client learns what the file is, what
    became of it, and the digest to check what it fetched. The host's own
    fields (the file name, the display, the recorder unit) stay in the store.
    """
    return {
        "artifact_id": str(row["artifact_id"]),
        "run_id": str(row["run_id"]),
        "turn_seq": None if row["turn_seq"] is None else int(row["turn_seq"]),
        "kind": str(row["kind"]),
        "media_type": str(row["media_type"]),
        "state": str(row["state"]),
        "bytes": None if row["bytes"] is None else int(row["bytes"]),
        "sha256": _optional_text(row["sha256"]),
        "reason": _optional_text(row["reason"]),
        "created_at": str(row["created_at"]),
        "finished_at": _optional_text(row["finished_at"]),
    }


def _serialize_event(row: sqlite3.Row) -> dict[str, object]:
    """One event as every surface prints it: the page, the stream and, from
    D11, a webhook delivery. One builder, so they cannot differ."""
    return {
        "seq": int(row["seq"]),
        "turn_id": row["turn_id"],
        "type": row["type"],
        "created_at": row["created_at"],
        "payload": json.loads(row["payload_json"]),
    }


def _insert_event(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    turn_id: int | None,
    event_type: str,
    created_at: str,
    payload: dict[str, object],
) -> int:
    if event_type not in CANONICAL_EVENT_TYPES:
        raise ValueError(f"unsupported canonical event type: {event_type}")
    _event_written(run_id)
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM events WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    next_seq = int(row["next_seq"])
    conn.execute(
        """
        INSERT INTO events (run_id, seq, turn_id, type, created_at, payload_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            next_seq,
            turn_id,
            event_type,
            created_at,
            json.dumps(payload, separators=(",", ":")),
        ),
    )
    return next_seq


class RunStore:
    def __init__(
        self, layout: RunsLayout, *, scheduler: RunsConfig | None = None
    ) -> None:
        self.layout = layout
        self._scheduler = scheduler

    @property
    def _host(self) -> bool:
        """Whether this root is the host's own. Only the usage outbox asks it:
        a synthetic worker's counts never reach the host's ledger."""
        return self.layout.mode is RunsMode.HOST

    @contextmanager
    def _write_tx(
        self, *, prepare: bool = False, busy: float = BUSY_RETRY_SECONDS
    ) -> Iterator[sqlite3.Connection]:
        """One write transaction, and the wakeup its commit owes a stream.

        An open event stream reads its events from this store, so a wakeup
        before the commit would show it nothing and a wakeup after a rollback
        would be about events that do not exist. Both are avoided by waking
        the run's streams here, once the transaction this thread opened has
        committed. A process with no stream open does nothing but drop the
        set.
        """
        woken: set[str] = set()
        outer = _WRITING.woken
        _WRITING.woken = woken
        try:
            with self._transaction(prepare=prepare, busy=busy) as conn:
                yield conn
        finally:
            _WRITING.woken = outer
        for run_id in sorted(woken):
            wakeup.notify(run_id)

    @contextmanager
    def _transaction(
        self, *, prepare: bool = False, busy: float = BUSY_RETRY_SECONDS
    ) -> Iterator[sqlite3.Connection]:
        """One write transaction on this root's store, which waits at most
        `busy` seconds for each lock another connection holds.

        Only the prepare step creates the state directory and the database
        file, and only it may build or migrate the schema. Every other writer
        meets a store the daemon already built at this version, or refuses.
        """
        self.layout.verify_root()
        try:
            state_fd = self.layout.open_state_dir(create=prepare)
        except FileNotFoundError:
            raise _no_store() from None
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            if prepare:
                _create_db_file(state_fd, DATABASE)
            try:
                _check_private_db_file(state_fd, DATABASE)
            except FileNotFoundError:
                raise _no_store() from None
        finally:
            os.close(state_fd)

        self.layout.verify_root()
        # Refuse another version before this open: it writes to the file, and
        # closing it checkpoints the log into the file as well (B6), so a
        # refusal that came from the connection would come too late.
        try:
            _open_committed_read_tx(
                self.layout.database, prepare=prepare, busy=busy
            ).close()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        try:
            conn = sqlite3.connect(
                self.layout.database, timeout=busy, isolation_level=None
            )
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be opened"
            ) from None
        conn.row_factory = sqlite3.Row
        committed = False
        try:
            # Refuse a version this caller cannot use before WAL changes the
            # header of the file.
            if prepare:
                _require_preparable_version(conn)
            else:
                _require_current_version(conn)
            _begin_write_tx(conn, busy)
            if prepare:
                _prepare_schema(conn)
            yield conn
            conn.execute("COMMIT")
            committed = True
        except sqlite3.Error:
            if not committed and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if not committed:
                raise RunError(
                    "store_unavailable", "runs database operation failed"
                ) from None
            raise
        except BaseException:
            if not committed and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                if not committed:
                    raise

    def _verify_read_db(self) -> None:
        """Refuse a store this root does not hold as a private single-link
        file. A root with none has no runs to read, and no reader creates
        one."""
        self.layout.verify_root()
        try:
            state_fd = self.layout.open_state_dir(create=False)
        except FileNotFoundError:
            raise _no_store() from None
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            try:
                _check_private_db_file(state_fd, DATABASE)
            except FileNotFoundError:
                raise _no_store() from None
        finally:
            os.close(state_fd)

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        self._verify_read_db()
        self.layout.verify_root()
        try:
            conn = _open_committed_read_tx(self.layout.database)
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be opened"
            ) from None
        try:
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def lookup_idempotency_claim(
        self,
        *,
        repo: str,
        idempotency_key: str,
        request_sha256: str,
        actor: str = LOCAL_CLI_ACTOR,
    ) -> dict[str, object] | None:
        validated_digest = _validate_idempotency_claim(
            idempotency_key,
            request_sha256,
        )
        try:
            with self._read_conn() as conn:
                has_table = conn.execute(
                    """
                    SELECT 1
                    FROM sqlite_master
                    WHERE type = 'table' AND name = 'idempotency_keys'
                    """
                ).fetchone()
                if has_table is None:
                    return None
                return _lookup_existing_claim(
                    conn,
                    actor=actor,
                    repo=repo,
                    idempotency_key=idempotency_key,
                    request_sha256=validated_digest,
                )
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None

    def create_run(
        self,
        *,
        run_id: str,
        repo: str,
        agent: str,
        worktree: str,
        base_sha: str,
        created_at: str,
        prompt_digest: dict[str, int | str],
        prompt: str | None = None,
        worker: str = FIXTURE_WORKER,
        idempotency_key: str | None = None,
        request_sha256: str | None = None,
        actor: str = LOCAL_CLI_ACTOR,
        gui: bool = False,
        before_commit: Callable[[], None] | None = None,
    ) -> CreateRunResult:
        validated_digest = (
            _validate_idempotency_claim(idempotency_key, request_sha256)
            if idempotency_key is not None
            else None
        )
        with self._write_tx() as conn:
            if idempotency_key is not None and validated_digest is not None:
                replayed_run = _lookup_existing_claim(
                    conn,
                    actor=actor,
                    repo=repo,
                    idempotency_key=idempotency_key,
                    request_sha256=validated_digest,
                )
                if replayed_run is not None:
                    return CreateRunResult(
                        claimed=False,
                        replayed_run=replayed_run,
                    )
            created = transitions.apply(
                _read_view(conn, run_id), transitions.RunCreated()
            )
            if isinstance(created, Refusal):
                raise _refuse(created)
            assert created.run_state is not None
            assert created.snapshot_status is not None
            assert created.new_turn is not None
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo, agent, state, snapshot_status,
                    resumable, worktree_ready, worktree, base_sha,
                    revision_sha, tree_sha, created_at, started_at, finished_at,
                    worker, gui
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL,
                    ?, ?
                )
                """,
                (
                    run_id,
                    repo,
                    agent,
                    created.run_state.value,
                    created.snapshot_status.value,
                    created.resumable,
                    created.worktree_ready,
                    worktree,
                    base_sha,
                    created_at,
                    worker,
                    int(gui),
                ),
            )
            turn_id, turn_seq = _insert_turn(
                conn,
                run_id=run_id,
                new_turn=created.new_turn,
                created_at=created_at,
                prompt=QueuedPrompt(text=prompt, digest=prompt_digest),
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.queued",
                created_at=created_at,
                payload={
                    "turn_seq": turn_seq,
                    "repo": repo,
                    "agent": agent,
                    "base_sha": base_sha,
                },
            )
            if idempotency_key is not None and validated_digest is not None:
                conn.execute(
                    """
                    INSERT INTO idempotency_keys (
                        actor, repo, key, request_sha256, run_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        actor,
                        repo,
                        idempotency_key,
                        validated_digest,
                        run_id,
                        created_at,
                    ),
                )
            created = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if before_commit is not None:
                before_commit()
            return CreateRunResult(
                claimed=True, turn_id=turn_id, created_run=_serialize_run(created)
            )

    def queue_turn(
        self,
        *,
        run_id: str,
        action: transitions.Action,
        prompt: str,
        prompt_digest: dict[str, int | str],
        created_at: str,
        replay: MessageKey | None = None,
        check_state: Callable[[RunState], None] | None = None,
    ) -> dict[str, object]:
        """Queue another turn of this run, for `message` or `resume`.

        The raw text is stored with the turn, because the daemon that reads it
        may only start after a restart. It is cleared the moment the turn
        stops waiting (W1).

        With a replay key the key decides before the run's state rules do: an
        identical request returns the turn it queued and queues nothing more,
        and any other request that carries the key is refused.

        `check_state` is asked about the state this transaction read, before
        the key is looked up and before anything is written. It raises to
        refuse, and the transaction then writes nothing: it is where a caller
        judges a run that has changed since the request read it. It comes
        before the key because the scope a turn needs depends on the run's
        state, so a key may not outlive the scope its holder has lost.
        """
        if replay is not None:
            _validate_idempotency_claim(replay.key, replay.request_sha256)
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            if check_state is not None and view.state is not None:
                check_state(view.state)
            if replay is not None:
                replayed_seq = _lookup_message_key(conn, run_id=run_id, replay=replay)
                if replayed_seq is not None:
                    return _queued_turn(conn, run_id=run_id, seq=replayed_seq)
            outcome = transitions.apply(view, transitions.TurnQueued(action=action))
            if isinstance(outcome, Refusal):
                raise RunError(outcome.code, outcome.message, run_id=run_id)
            effective_created_at = _monotonic_timestamp(conn, run_id, created_at)
            # A settled run goes back in the queue and says so; a turn queued
            # behind an active run is reported when it starts.
            turn_id = _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_created_at,
                prompt=QueuedPrompt(text=prompt, digest=prompt_digest),
                events=tuple(
                    (
                        event_type,
                        effective_created_at,
                        {"action": str(action), "prompt": prompt_digest},
                    )
                    for event_type in outcome.events
                ),
                host=self._host,
            )
            seq = int(
                conn.execute(
                    "SELECT seq FROM turns WHERE turn_id = ?", (turn_id,)
                ).fetchone()["seq"]
            )
            if replay is not None:
                _insert_message_key(
                    conn,
                    run_id=run_id,
                    replay=replay,
                    action=action.value,
                    target_seq=seq,
                    created_at=effective_created_at,
                )
            return _queued_turn(conn, run_id=run_id, seq=seq)

    def prepare_store(self) -> None:
        """Build this root's store, or bring it to the current version.

        The daemon runs this once, while it holds the daemon lock and before
        it reports readiness. It is the only path that creates the database
        file or changes its schema.
        """
        with self._write_tx(prepare=True):
            pass

    def read_daemon_work(self) -> DaemonWork:
        """Read the work the daemon may have to do in one short snapshot.

        Reading the scrub flag takes no write lock. A write lock on every
        daemon poll could wait on a create that holds the lock while it probes
        the daemon. If the wait times out, the daemon exits with a store error.
        """
        try:
            with self._read_conn() as conn:
                queued = conn.execute(
                    f"SELECT run_id FROM ({QUEUED_RUN_SQL}) ORDER BY turn_id"
                ).fetchall()
                maintenance = conn.execute(
                    "SELECT COALESCE((SELECT pending FROM store_scrub WHERE id = 1), 0), "
                    f"EXISTS(SELECT 1 FROM usage_outbox WHERE {USAGE_DUE_SQL})",
                    (usage.PENDING, usage.at(datetime.now(UTC))),
                ).fetchone()
                held = _held_workers(conn, displays=True)
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return DaemonWork(
            [str(row["run_id"]) for row in queued],
            int(maintenance[0]),
            bool(maintenance[1]),
            held,
        )

    def scrub_cleared_prompts(self, pending: int) -> None:
        """Truncate the WAL while a cleared prompt's bytes may still sit in
        it, and clear the flag only once they cannot.

        SQLite keeps the old copy of a page in the WAL until a checkpoint
        passes it, so clearing the column is not enough on its own. Only a
        checkpoint that was not blocked and passed every frame lets the flag
        go. The next daemon poll retries a scrub that remains pending.
        """
        if not pending or not _truncate_wal(self.layout.database):
            return
        with self._write_tx() as conn:
            # Guarded on the value this step checkpointed for: a clear that
            # committed since then raised it, and its own bytes are not
            # covered by that checkpoint.
            conn.execute(
                "UPDATE store_scrub SET pending = 0 WHERE id = 1 AND pending = ?",
                (pending,),
            )

    def active_counts(self) -> dict[str, int]:
        """How many runs of each agent hold a concurrency slot now.

        The states are the scheduler's own, so discovery counts what the claim
        transaction counts. A root whose daemon has never built a store holds
        no runs at all, so every count is zero: readiness is a question about
        the root and must not need a store to answer.
        """
        if not self.layout.database.is_file():
            return {}
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT agent, COUNT(*) AS held FROM runs
                    WHERE {SLOT_HELD_SQL}
                    GROUP BY agent
                    """
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return {str(row["agent"]): int(row["held"]) for row in rows}

    def held_workers(self) -> list[HeldWorker]:
        """Every run whose slot is held by a worker nothing proved gone, oldest
        first. A store with no database holds no run at all."""
        if not self.layout.database.is_file():
            return []
        try:
            with self._read_conn() as conn:
                return _held_workers(conn)
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None

    def hold_live_workers(self, run_ids: Iterable[str]) -> list[str]:
        """Keep the slot of every settled run named here, and answer which
        rows this call is the one to mark.

        The caller has proved nothing: it has read that a worker of each of
        these runs may still be alive, which is the one thing that puts a
        settled row in front of the release pass. A settled run that a client
        has resumed since is queued, and the worker its last turn left is as
        alive as before, so it is held as well. A row that already holds its
        slot is left as it is, and a run a driver owns is left to its own
        settle, which writes the column from its own drain.
        """
        marked: list[str] = []
        with self._write_tx() as conn:
            for run_id in run_ids:
                row = conn.execute(
                    "SELECT state FROM runs WHERE run_id = ? AND worker_held = 0",
                    (run_id,),
                ).fetchone()
                if row is None or str(row["state"]) not in UNOWNED_STATE_NAMES:
                    continue
                _hold_worker(conn, run_id)
                marked.append(run_id)
        return marked

    def release_held_worker(
        self, run_id: str, *, busy: float = BUSY_RETRY_SECONDS
    ) -> None:
        """Give back the slot a settled run kept while its worker might still
        have been writing. Only a caller that has just proven that worker gone
        calls it, and it writes nothing else: the run itself settled when the
        drain was still unproven and keeps the row it settled with.

        `busy` bounds the wait for another writer's lock, so a caller with a
        budget of its own gives it what is left; a write that cannot finish in
        it refuses and leaves the slot held."""
        with self._write_tx(busy=busy) as conn:
            conn.execute(
                "UPDATE runs SET worker_held = 0 WHERE run_id = ? AND worker_held = 1",
                (run_id,),
            )

    def active_runs(self) -> list[ActiveRun]:
        """Every run still active, oldest first, for crash recovery."""
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    f"{ACTIVE_RUN_QUERY} ORDER BY runs.rowid"
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return [_active_run(row) for row in rows]

    def read_active_run(self, run_id: str) -> ActiveRun | None:
        """One run as recovery reads it, or None when it is no longer active.

        A settle reads the run again through this, as late as it can, so it
        decides from the state the store holds rather than from the state a
        scan read before the drain and the capture.
        """
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    f"{ACTIVE_RUN_QUERY} AND runs.run_id = ?", (run_id,)
                ).fetchone()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return None if row is None else _active_run(row)

    def claim_run(self, run_id: str) -> RunClaim | None:
        """Move the first eligible run of its agent to starting, and record
        when its turn took the slot.

        A run whose own earlier worker may still be alive waits for the pass
        that proves it gone, whatever the limits leave free: two workers of
        one run would write to one checkout. A run whose row still names the
        display of its last turn waits for the pass whose stop takes, because
        a run can name one display and its launch would fail at the acquire.
        Neither keeps another run waiting.

        The time is read inside the transaction, after the count that allowed
        the claim, so it is later than the settle that freed the slot on a
        host whose clock was not set back in between. Only this run's own times
        are held in order: a time from a clock that was once set ahead would
        otherwise be written into every later run.
        """
        if self._scheduler is None:
            raise RunError("store_unavailable", "claim requires a scheduler config")
        with self._write_tx() as conn:
            queue = _queue_status(conn, run_id, self._scheduler)
            if queue is None or queue["blocked_by"] is not None or queue["position"]:
                return None
            row = conn.execute(
                f"SELECT waits FROM ({QUEUED_RUN_SQL}) WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row["waits"]:
                return None
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.RunClaimed())
            if isinstance(outcome, Refusal):
                return None
            _write_outcome(
                conn, run_id=run_id, view=view, outcome=outcome, host=self._host
            )
            launch = _launch(conn, run_id)
            conn.execute(
                "UPDATE turns SET claimed_at = ? WHERE turn_id = ?",
                (
                    _monotonic_timestamp(conn, run_id, datetime.now(UTC).isoformat()),
                    launch.turn_id,
                ),
            )
            return launch

    def read_launch(self, run_id: str) -> RunClaim | None:
        """The turn the driver launches next under its claim, once the turn
        before it settled the run back to starting. None when the run has no
        launching turn."""
        with self._read_conn() as conn:
            if _read_view(conn, run_id).launching_turn is None:
                return None
            return _launch(conn, run_id)

    def release_claim(self, run_id: str) -> bool:
        """Put a claim back in the queue, when nothing was built for it.

        A stop can arrive between a claim and the launch it was made for. No
        worker started and no workspace exists, so the run goes back to queued
        for the next daemon rather than failing work that never ran (B10).
        """
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.ClaimReleased())
            if isinstance(outcome, Refusal):
                return False
            _write_outcome(
                conn, run_id=run_id, view=view, outcome=outcome, host=self._host
            )
            conn.execute(
                "UPDATE turns SET claimed_at = NULL WHERE turn_id = ?",
                (_launch(conn, run_id).turn_id,),
            )
            return True

    def mark_worktree_ready(self, run_id: str) -> None:
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.WorktreeVerified())
            if isinstance(outcome, Refusal):
                raise _refuse(outcome)
            _write_outcome(
                conn, run_id=run_id, view=view, outcome=outcome, host=self._host
            )

    def record_scope_unit(self, *, run_id: str, turn_id: int, unit: str) -> None:
        """Name the scope this turn's worker is about to run in.

        It is written before the launch and only once per turn: a turn whose
        run has a ready worktree and that names no scope is a turn no worker
        has started. A second scope on the same turn is refused, because a
        stop reaches only the unit the turn names. Each turn has its own
        scope, and recovery reads the scope of the turn it is settling.
        """
        with self._write_tx() as conn:
            ready = conn.execute(
                "SELECT worktree_ready, state FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if ready is None:
                raise RunError("run_not_found", "run was not found")
            if int(ready["worktree_ready"]) != 1 or str(ready["state"]) not in (
                "starting",
                "stopping",
            ):
                raise RunError(
                    "store_unavailable", "run is not ready for a worker to start"
                )
            cursor = conn.execute(
                "UPDATE turns SET scope_unit = ? "
                "WHERE turn_id = ? AND run_id = ? AND scope_unit IS NULL",
                (unit, turn_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "turn changed before its scope was recorded"
                )

    def record_display(self, *, run_id: str, display: int, generation: str) -> None:
        """Name the display this run is about to be given, before it exists.

        The number and the generation are written in one statement, onto a row
        that holds neither, so a run can never name two displays and a crash
        between this write and the start of the display's unit still leaves the
        next daemon the display to release (invariant 3). A run that did not
        ask for a screen is refused one.
        """
        if not 78 <= display <= 199 or not DISPLAY_GENERATION_RE.fullmatch(generation):
            raise RunError(
                "store_unavailable",
                "a display row takes a number from 78 to 199 and the generation "
                "its record was written with",
            )
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT gui FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise RunError("run_not_found", "run was not found")
            if int(row["gui"]) != 1:
                raise RunError(
                    "store_unavailable", "run asked for no display of its own"
                )
            cursor = conn.execute(
                "UPDATE runs SET display = ?, display_generation = ? "
                "WHERE run_id = ? AND display IS NULL "
                "AND display_generation IS NULL",
                (display, generation, run_id),
            )
            if cursor.rowcount != 1:
                raise RunError("store_unavailable", "run already holds a display")

    def holds_display(self, *, run_id: str, display: int, generation: str) -> bool:
        """Whether this run's row still names exactly this display."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM runs WHERE run_id = ? AND display = ? "
                "AND display_generation = ?",
                (run_id, display, generation),
            ).fetchone()
        return row is not None

    def named_displays(self) -> set[tuple[int, str]]:
        """Every display a run row names, as its number and generation,
        whatever state the run is in."""
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    "SELECT display, display_generation FROM runs "
                    "WHERE display IS NOT NULL"
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return {(int(row["display"]), row["display_generation"]) for row in rows}

    def settled_displays(self) -> dict[tuple[int, str], str]:
        """The run each display belongs to whose settled row still names it,
        unless that run's worker may still be drawing on it.

        A run display belongs to a run a driver owns. A run's own thread
        releases its display after the turn settled the run, so a daemon
        killed between the two leaves a settled row that still names one, and
        a client may have resumed that run since, which leaves it queued.

        A row whose slot is still held is the one exception: nothing proved
        that worker gone, so the screen stays the run's own and the row goes
        on naming exactly the display to end. Answering it here would hand the
        number to the pass that releases what no active run names, and that
        pass would stop a server a live worker may be drawing on. The pass that
        proves the worker gone releases the display and clears the row.
        """
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    "SELECT run_id, display, display_generation FROM runs "
                    "WHERE display IS NOT NULL AND worker_held = 0 "
                    f"AND state IN ({_UNOWNED_STATES_SQL})"
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return {
            (int(row["display"]), row["display_generation"]): str(row["run_id"])
            for row in rows
        }

    def clear_display(
        self,
        *,
        run_id: str,
        display: int,
        generation: str,
        busy: float = BUSY_RETRY_SECONDS,
    ) -> bool:
        """Forget the display this run held, if its row still names that one.

        True when this call is the one that cleared it. A release that finds
        the row already clear changes nothing, so a run's display is released
        once however many times a settle asks. `busy` bounds the wait for
        another writer's lock.
        """
        with self._write_tx(busy=busy) as conn:
            cursor = conn.execute(
                "UPDATE runs SET display = NULL, display_generation = NULL "
                "WHERE run_id = ? AND display = ? AND display_generation = ?",
                (run_id, display, generation),
            )
            return cursor.rowcount == 1

    def insert_artifact(
        self,
        *,
        artifact_id: str,
        run_id: str,
        turn_id: int | None,
        kind: str,
        name: str,
        media_type: str,
        unit: str,
        display: int,
        display_generation: str,
        created_at: str,
    ) -> None:
        """Name the file this turn is about to leave, and the exact unit that
        writes it, before that unit exists.

        A run that asked for no screen gets no artifact, because a recording
        reads a display the run would not have. The row goes in `recording`
        and only the settle moves it, so a daemon that died in between leaves
        a row that names one unit to stop (invariant 3). It claims a stop for
        that unit from here until this host has seen the unit stop, whatever
        becomes of the artifact.
        """
        if not 78 <= display <= 199 or not DISPLAY_GENERATION_RE.fullmatch(
            display_generation
        ):
            raise RunError(
                "store_unavailable",
                "an artifact row takes the display its run holds and the "
                "generation that display was reserved with",
            )
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT gui FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise RunError("run_not_found", "run was not found")
            if int(row["gui"]) != 1:
                raise RunError(
                    "store_unavailable", "run asked for no display of its own"
                )
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, run_id, turn_id, kind, name, media_type,
                    state, recorder, display, display_generation, unit,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'recording', 'running', ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    run_id,
                    turn_id,
                    kind,
                    name,
                    media_type,
                    display,
                    display_generation,
                    unit,
                    _monotonic_timestamp(conn, run_id, created_at),
                ),
            )

    def settle_artifact(
        self,
        *,
        run_id: str,
        artifact_id: str,
        state: str,
        size: int | None,
        sha256: str | None,
        reason: str | None,
        finished_at: str,
        event: dict[str, object] | None = None,
    ) -> bool:
        """Write what became of one artifact, once.

        The guard holds the row to `recording`, so a settle that follows a
        recovery, or a second settle of the same turn, changes nothing and
        appends no second event. True when this call is the one that settled
        it.
        """
        if state not in ("complete", "failed"):
            raise RunError(
                "store_unavailable", "an artifact settles complete or failed"
            )
        with self._write_tx() as conn:
            at = _monotonic_timestamp(conn, run_id, finished_at)
            cursor = conn.execute(
                "UPDATE artifacts SET state = ?, bytes = ?, sha256 = ?, "
                "reason = ?, finished_at = ? "
                "WHERE artifact_id = ? AND run_id = ? AND state = 'recording'",
                (state, size, sha256, reason, at, artifact_id, run_id),
            )
            if cursor.rowcount != 1:
                return False
            if event is not None:
                turn_id = conn.execute(
                    "SELECT turn_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                ).fetchone()["turn_id"]
                _insert_event(
                    conn,
                    run_id=run_id,
                    turn_id=None if turn_id is None else int(turn_id),
                    event_type="artifact.created",
                    created_at=at,
                    payload=event,
                )
            return True

    def unfinished_recordings(self, run_id: str) -> list[ArtifactRecord]:
        """Every artifact of this run a start still has work for, with the
        unit each one names.

        Two separate facts put a row here: an artifact that has not settled,
        and a recorder this host has not seen stop. A recorder whose stop
        could not be completed leaves work after its artifact settled
        `failed`, and a daemon that stopped the recorder and died before it
        wrote the row leaves an artifact to settle with nothing left to stop.
        """
        with self._read_conn() as conn:
            rows = conn.execute(
                f"{RECORDING_WORK_SQL} "
                "WHERE a.run_id = ? AND (a.state = 'recording' OR a.recorder = ?) "
                "ORDER BY a.created_at, a.artifact_id",
                (run_id, RECORDER_RUNNING),
            ).fetchall()
        return [_artifact_record(row) for row in rows]

    def held_recorders(self) -> list[ArtifactRecord]:
        """Every artifact row that still claims a stop for its recorder, over
        every run this store holds, with the unit each one names.

        The claim is a fact about a unit, not about a run: a stop this host
        could not see take leaves the claim, and the run's own row settles
        after that, in its own teardown or in the start that settles what a
        crash left. A pass that read the active runs for claims therefore
        found none of those rows again. This one reads the claims themselves,
        so no run state can decide whether the stop is still owed.
        """
        with self._read_conn() as conn:
            rows = conn.execute(
                f"{RECORDING_WORK_SQL} "
                "WHERE a.recorder = ? ORDER BY a.created_at, a.artifact_id",
                (RECORDER_RUNNING,),
            ).fetchall()
        return [_artifact_record(row) for row in rows]

    def outlived_recordings(self) -> list[ArtifactRecord]:
        """Every unfinished artifact of a run that has settled. The settle of
        an active run finishes its own (`unfinished_recordings`), so these are
        the rows whose own write was refused before their run settled."""
        with self._read_conn() as conn:
            rows = conn.execute(
                f"{RECORDING_WORK_SQL} JOIN runs ON runs.run_id = a.run_id "
                "WHERE a.state = 'recording' AND runs.state NOT IN "
                "('queued', 'starting', 'running', 'stopping') "
                "ORDER BY a.created_at, a.artifact_id"
            ).fetchall()
        return [_artifact_record(row) for row in rows]

    def drop_recorder_claim(
        self, *, run_id: str, artifact_id: str, busy: float = BUSY_RETRY_SECONDS
    ) -> None:
        """Record that this host has seen this artifact's recorder stop.

        It is the one way the claim goes, and it says nothing about the
        artifact: the row's own state answers what a client may fetch. A row
        that no longer exists, or a claim already dropped, is nothing to do.
        `busy` bounds the wait for another writer's lock.
        """
        with self._write_tx(busy=busy) as conn:
            conn.execute(
                "UPDATE artifacts SET recorder = ? "
                "WHERE artifact_id = ? AND run_id = ?",
                (RECORDER_STOPPED, artifact_id, run_id),
            )

    def list_artifacts(self, run_id: str) -> list[dict[str, object]]:
        """Every artifact of this run, oldest first, as the three surfaces
        answer it. A clock set back can give two turns' artifacts one time, and
        the turn orders those. No row carries a path: the bytes come from the
        one fetch."""
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT a.*, t.seq AS turn_seq "
                "FROM artifacts AS a LEFT JOIN turns AS t ON t.turn_id = a.turn_id "
                "WHERE a.run_id = ? "
                "ORDER BY a.created_at, a.turn_id, a.artifact_id",
                (run_id,),
            ).fetchall()
        return [_serialize_artifact(row) for row in rows]

    def read_artifact(self, run_id: str, artifact_id: str) -> dict[str, object] | None:
        """One artifact of this run, with the file name a fetch opens. None
        when this run has no such artifact."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT a.*, t.seq AS turn_seq "
                "FROM artifacts AS a LEFT JOIN turns AS t ON t.turn_id = a.turn_id "
                "WHERE a.run_id = ? AND a.artifact_id = ?",
                (run_id, artifact_id),
            ).fetchone()
        if row is None:
            return None
        return {**_serialize_artifact(row), "name": str(row["name"])}

    def record_scope_invocation_id(
        self, *, run_id: str, turn_id: int, invocation_id: str
    ) -> None:
        """Pin the scope systemd really started, so a stop can tell it from a
        later unit of the same name."""
        with self._write_tx() as conn:
            cursor = conn.execute(
                "UPDATE turns SET scope_invocation_id = ? "
                "WHERE turn_id = ? AND run_id = ? AND scope_unit IS NOT NULL",
                (invocation_id, turn_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable",
                    "turn changed before its scope invocation was recorded",
                )

    def mark_running(
        self,
        *,
        run_id: str,
        turn_id: int,
        turn_seq: int,
        delivery: str,
        started_at: str,
        base_sha: str,
        message_at: str,
        prompt_digest: dict[str, int | str],
        thread_id: str | None = None,
    ) -> dict[str, object]:
        """The worker accepted this turn's input.

        A thread id reaches the store only after this point. A stored id
        always names a thread that accepted a turn, so a resume has a rollout
        to find.
        """
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.TurnStarted(turn_id=turn_id))
            if isinstance(outcome, Refusal):
                raise _refuse(outcome)
            effective_started_at = _monotonic_timestamp(conn, run_id, started_at)
            # The user message follows the start, so it never predates it.
            effective_message_at = _later(
                _monotonic_timestamp(conn, run_id, message_at), effective_started_at
            )
            resumed = delivery != Delivery.INITIAL.value
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_started_at,
                events=(
                    (
                        "run.started",
                        effective_started_at,
                        {
                            "turn_seq": turn_seq,
                            "base_sha": base_sha,
                            "resumed": resumed,
                        },
                    ),
                    (
                        "message.user",
                        effective_message_at,
                        {
                            "turn_seq": turn_seq,
                            "delivery": delivery,
                            "prompt": prompt_digest,
                        },
                    ),
                ),
                host=self._host,
            )
            if thread_id is not None:
                _record_thread_id(
                    conn, run_id=run_id, turn_id=turn_id, thread_id=thread_id
                )
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return _serialize_run(row)

    def record_thread_id(self, *, run_id: str, turn_id: int, thread_id: str) -> None:
        """Keep the first ID when the worker reports it after the turn started."""
        with self._write_tx() as conn:
            _record_thread_id(conn, run_id=run_id, turn_id=turn_id, thread_id=thread_id)

    def request_steer(
        self,
        *,
        run_id: str,
        prompt: str,
        prompt_digest: dict[str, int | str],
        created_at: str,
        replay: MessageKey | None = None,
    ) -> dict[str, object]:
        """Store a pending steer of the running turn for its driver to send.

        With a replay key the key decides before the run's state does: an
        identical request returns the steer it stored, whatever state that
        steer has reached, and stores nothing more.
        """
        if replay is not None:
            _validate_idempotency_claim(replay.key, replay.request_sha256)
        with self._write_tx() as conn:
            if replay is not None:
                replayed_seq = _lookup_message_key(conn, run_id=run_id, replay=replay)
                if replayed_seq is not None:
                    return {
                        "run_id": run_id,
                        "steer": _serialize_steer(
                            _steer_row(conn, run_id, replayed_seq)
                        ),
                    }
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.SteerRequested())
            if isinstance(outcome, Refusal):
                raise RunError(outcome.code, outcome.message, run_id=run_id)
            effective_created_at = _monotonic_timestamp(conn, run_id, created_at)
            seq = _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_created_at,
                prompt=QueuedPrompt(text=prompt, digest=prompt_digest),
                host=self._host,
            )
            assert seq is not None
            if replay is not None:
                _insert_message_key(
                    conn,
                    run_id=run_id,
                    replay=replay,
                    action=transitions.STEER_DELIVERY,
                    target_seq=seq,
                    created_at=effective_created_at,
                )
            return {
                "run_id": run_id,
                "steer": _serialize_steer(_steer_row(conn, run_id, seq)),
            }

    def read_steer(self, run_id: str, seq: int) -> dict[str, object]:
        with self._read_conn() as conn:
            return _serialize_steer(_steer_row(conn, run_id, seq))

    def claim_steer(self, *, run_id: str, seq: int) -> str | None:
        """Return a pending steer's text and clear it in the claim transaction."""
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.SteerClaimed(seq=seq))
            if isinstance(outcome, Refusal):
                return None
            text = _steer_row(conn, run_id, seq)["prompt"]
            if not isinstance(text, str):
                raise RunError("store_unavailable", "pending steer has no prompt")
            _write_outcome(
                conn, run_id=run_id, view=view, outcome=outcome, host=self._host
            )
            return text

    def settle_steer(
        self, *, run_id: str, seq: int, code: str | None, settled_at: str
    ) -> None:
        """Write the worker's reply to a sent steer. A steer the turn's end
        settled already keeps its row."""
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(
                view, transitions.SteerSettled(seq=seq, code=code)
            )
            if isinstance(outcome, Refusal):
                return
            at = _monotonic_timestamp(conn, run_id, settled_at)
            row = _steer_row(conn, run_id, seq)
            assert view.active_turn is not None
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=at,
                events=tuple(
                    (
                        event_type,
                        at,
                        {
                            "turn_seq": view.active_turn.seq,
                            "delivery": transitions.STEER_DELIVERY,
                            "prompt": {
                                "length": int(row["prompt_length"]),
                                "sha256": str(row["prompt_sha256"]),
                            },
                        },
                    )
                    for event_type in outcome.events
                ),
                host=self._host,
            )

    def request_interrupt(self, *, run_id: str, requested_at: str) -> int:
        """Mark the active turn interrupting for its driver, and reject its
        pending steers. Returns the seq of the turn the caller waits on."""
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(view, transitions.InterruptRequested())
            if isinstance(outcome, Refusal):
                raise RunError(
                    outcome.code,
                    f"run {run_id}: {outcome.message}",
                    run_id=run_id,
                    state=None if view.state is None else view.state.value,
                )
            assert view.active_turn is not None
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=_monotonic_timestamp(conn, run_id, requested_at),
                host=self._host,
            )
            return view.active_turn.seq

    def read_turn(self, run_id: str, seq: int) -> dict[str, object]:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT seq, state, reason FROM turns WHERE run_id = ? AND seq = ?",
                (run_id, seq),
            ).fetchone()
            if row is None:
                raise RunError("store_unavailable", "turn was not found", run_id=run_id)
            return {
                "seq": int(row["seq"]),
                "state": str(row["state"]),
                "reason": row["reason"],
            }

    def read_control(self, run_id: str) -> tuple[Control, int | None]:
        """Read the operator's action and the oldest pending steer (D5 and D6)."""
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    """
                    SELECT runs.state AS run_state, turns.state AS turn_state,
                           (SELECT MIN(steers.seq) FROM steers
                            WHERE steers.run_id = runs.run_id
                              AND steers.turn_id = turns.turn_id
                              AND steers.state = 'pending'
                              AND turns.state = 'running') AS steer_seq
                    FROM runs LEFT JOIN turns ON turns.run_id = runs.run_id
                    AND turns.state IN ('running', 'interrupting')
                    WHERE runs.run_id = ?
                    """,
                    (run_id,),
                ).fetchone()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        if row is None or row["run_state"] == RunState.STOPPING:
            return Control.STOP, None
        if row["turn_state"] == TurnState.INTERRUPTING:
            return Control.INTERRUPT, None
        seq = row["steer_seq"]
        return Control.RUN, None if seq is None else int(seq)

    def is_stop_requested(self, run_id: str) -> bool:
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    "SELECT state FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                return row is not None and str(row["state"]) == "stopping"
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None

    def request_stop(self, *, run_id: str, requested_at: str) -> StopRequestResult:
        self._verify_read_db()
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            if view.state is None:
                raise RunError("run_not_found", "run was not found")
            outcome = transitions.apply(view, transitions.StopRequested())
            if isinstance(outcome, Refusal):
                raise RunError(
                    outcome.code,
                    f"run {run_id}: {outcome.message}",
                    run_id=run_id,
                    state=view.state.value,
                )
            if outcome.changes_nothing:
                # Already stopped, or already stopping with the driver on it.
                if view.state is RunState.STOPPED:
                    row = conn.execute(
                        "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                    ).fetchone()
                    return StopRequestResult(
                        settled_run=_serialize_run(row), needs_wait=False
                    )
                return StopRequestResult(needs_wait=True)
            finished_at = _monotonic_timestamp(conn, run_id, requested_at)
            if not outcome.settles_run:
                # The driver ends the turn it has. The turns queued behind it
                # and the steer it was never sent end here.
                _write_outcome(
                    conn,
                    run_id=run_id,
                    view=view,
                    outcome=outcome,
                    at=finished_at,
                    host=self._host,
                )
                return StopRequestResult(needs_wait=True)
            # No daemon thread holds a queued run, so the stop settles it here.
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=finished_at,
                events=(
                    (
                        "run.finished",
                        finished_at,
                        {
                            "status": outcome.run_state.value,
                            "snapshot_status": view.snapshot_status.value,
                        },
                    ),
                ),
                host=self._host,
            )
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return StopRequestResult(settled_run=_serialize_run(row), needs_wait=False)

    def read_run_for_stop(self, run_id: str) -> tuple[dict[str, object], str | None]:
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise RunError("run_not_found", "run was not found")
                reason = (
                    _failure_reason(conn, run_id)
                    if str(row["state"]) == "failed"
                    else None
                )
                return _serialize_run(row), reason
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                raise RunError("run_not_found", "run was not found") from None
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None

    def append_event(
        self,
        *,
        run_id: str,
        turn_id: int | None,
        event_type: str,
        created_at: str,
        payload: dict[str, object],
    ) -> int:
        with self._write_tx() as conn:
            return _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type=event_type,
                created_at=_monotonic_timestamp(conn, run_id, created_at),
                payload=payload,
            )

    def record_turn_usage(
        self,
        *,
        run_id: str,
        turn_id: int,
        state: str,
        model: str | None,
        counts: tuple[int, int, int, int] | None,
        created_at: str,
        event: dict[str, object] | None,
    ) -> None:
        """Write what this turn's worker has reported, and the `usage.updated`
        that says it, in one transaction.

        `counts` is None for a fault, which changes the state alone and leaves
        the last counts this turn accepted on the row. `event` is None when the
        turn's event cap has no room left for one, so the counts are still
        written: the row is what the settle and recovery read, and no cap can
        truncate it.
        """
        # Only a turn that is still its worker's own takes counts: the settle
        # queues what the row holds for the outbox, so a write after it would
        # never be sent (3C-A2-2).
        active = ", ".join("?" for _ in transitions.ACTIVE_TURN_STATES)
        states = tuple(sorted(transitions.ACTIVE_TURN_STATES))
        with self._write_tx() as conn:
            if counts is None:
                cursor = conn.execute(
                    "UPDATE turns SET usage_state = ? WHERE turn_id = ? "
                    f"AND run_id = ? AND state IN ({active})",
                    (state, turn_id, run_id, *states),
                )
            else:
                assignments = ", ".join(
                    f"{column} = ?" for column in USAGE_COUNT_COLUMNS
                )
                cursor = conn.execute(
                    "UPDATE turns SET usage_state = ?, usage_model = ?, "
                    f"{assignments} WHERE turn_id = ? AND run_id = ? "
                    f"AND state IN ({active})",
                    (state, model, *counts, turn_id, run_id, *states),
                )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "turn changed before its usage was written"
                )
            if event is not None:
                _insert_event(
                    conn,
                    run_id=run_id,
                    turn_id=turn_id,
                    event_type="usage.updated",
                    created_at=_monotonic_timestamp(conn, run_id, created_at),
                    payload=event,
                )

    def read_due_usage(self, *, at: str, limit: int) -> list[usage.OutboxRow]:
        """The outbox rows the ledger is owed and may be sent now, oldest
        first. A pass with nothing to send takes no write lock."""
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM usage_outbox
                    WHERE {USAGE_DUE_SQL}
                    ORDER BY rowid LIMIT ?
                    """,
                    (usage.PENDING, at, limit),
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return [
            usage.OutboxRow(
                event_id=str(row["event_id"]),
                agent=str(row["agent"]),
                model=str(row["model"]),
                timestamp=str(row["timestamp"]),
                observed_at=str(row["observed_at"]),
                counts=Counts(*(int(row[field]) for field in COUNT_FIELDS)),
            )
            for row in rows
        ]

    def mark_usage_delivered(self, *, event_id: str, at: str) -> None:
        """The ledger holds this row. The attempt it took was counted before
        it was made, so nothing is counted here. Guarded on pending, so a row
        another pass has settled keeps what it holds."""
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE usage_outbox
                SET state = ?, delivered_at = ?, next_attempt_at = NULL
                WHERE event_id = ? AND state = ?
                """,
                (usage.DELIVERED, at, event_id, usage.PENDING),
            )

    def start_usage_attempt(self, *, event_id: str, at: str) -> None:
        """Count an attempt on this row before it is made, and say when the
        next one may run.

        The count and the backoff go in before the send, not after a failure,
        so a send that never returns is still counted: a row whose record
        kills the daemon that sends it waits longer each time instead of
        being retried at once for ever."""
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT attempts FROM usage_outbox WHERE event_id = ? AND state = ?",
                (event_id, usage.PENDING),
            ).fetchone()
            if row is None:
                return
            attempts = int(row["attempts"]) + 1
            conn.execute(
                """
                UPDATE usage_outbox SET attempts = ?, next_attempt_at = ?
                WHERE event_id = ? AND state = ?
                """,
                (
                    attempts,
                    usage.next_attempt(at, attempts),
                    event_id,
                    usage.PENDING,
                ),
            )

    def sweep_webhooks(
        self, *, types: frozenset[str], at: str, settled_since: str, limit: int
    ) -> int:
        """Queue every event of a run worth looking at that the policy accepts
        and no earlier pass has queued, and answer with how many rows this
        pass added.

        One transaction. It reads `events`, so an event a command-line process
        committed is queued beside the daemon's own: who wrote the event does
        not matter. `seq` is per run, monotonic and never reused, so a cursor
        row cannot skip an event or read one twice.

        A run's cursor row is dropped once the run has settled and fallen out
        of the window this sweep reads, which is the first moment no later
        event can arrive for it. Dropping it earlier would make the next pass
        read the run from its first event again.
        """
        active = ",".join("?" * len(transitions.ACTIVE_RUN_STATES))
        states = tuple(str(state) for state in sorted(transitions.ACTIVE_RUN_STATES))
        queued = 0
        with self._write_tx() as conn:
            conn.execute(
                f"""
                DELETE FROM webhook_cursor WHERE run_id IN (
                    SELECT run_id FROM runs
                    WHERE state NOT IN ({active})
                      AND (finished_at IS NULL OR finished_at < ?)
                )
                """,
                (*states, settled_since),
            )
            rows = conn.execute(
                f"""
                SELECT run_id, repo FROM runs
                WHERE state IN ({active})
                   OR (finished_at IS NOT NULL AND finished_at >= ?)
                ORDER BY run_id
                """,
                (*states, settled_since),
            ).fetchall()
            for run in rows:
                run_id = str(run["run_id"])
                cursor = conn.execute(
                    "SELECT last_seq FROM webhook_cursor WHERE run_id = ?", (run_id,)
                ).fetchone()
                last_seq = 0 if cursor is None else int(cursor["last_seq"])
                events = conn.execute(
                    """
                    SELECT seq, type FROM events
                    WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?
                    """,
                    (run_id, last_seq, limit),
                ).fetchall()
                if not events:
                    continue
                for event in events:
                    if str(event["type"]) not in types:
                        continue
                    seq = int(event["seq"])
                    added = conn.execute(
                        """
                        INSERT OR IGNORE INTO webhook_outbox (
                            delivery, run_id, seq, type, state, attempts,
                            next_attempt_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            webhooks.delivery_id(run_id, seq),
                            run_id,
                            seq,
                            str(event["type"]),
                            webhooks.PENDING,
                            at,
                            at,
                        ),
                    )
                    queued += added.rowcount
                conn.execute(
                    """
                    INSERT INTO webhook_cursor (run_id, last_seq) VALUES (?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET last_seq = excluded.last_seq
                    """,
                    (run_id, int(events[-1]["seq"])),
                )
        return queued

    def read_due_webhooks(self, *, at: str, limit: int) -> list[webhooks.Delivery]:
        """The pending rows that may be sent now, oldest first, each with the
        event it carries. The event is read here, so a sender builds a body
        without a second read of the store."""
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    """
                    SELECT outbox.delivery AS delivery, outbox.run_id AS run_id,
                           outbox.seq AS seq, outbox.type AS type,
                           outbox.attempts AS attempts, runs.repo AS repo,
                           events.turn_id AS turn_id,
                           events.created_at AS created_at,
                           events.payload_json AS payload_json
                    FROM webhook_outbox AS outbox
                    JOIN runs ON runs.run_id = outbox.run_id
                    JOIN events ON events.run_id = outbox.run_id
                                AND events.seq = outbox.seq
                    WHERE outbox.state = ?
                      AND (outbox.next_attempt_at IS NULL
                           OR outbox.next_attempt_at <= ?)
                    ORDER BY outbox.rowid LIMIT ?
                    """,
                    (webhooks.PENDING, at, limit),
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return [
            webhooks.Delivery(
                delivery=str(row["delivery"]),
                run_id=str(row["run_id"]),
                repo=str(row["repo"]),
                seq=int(row["seq"]),
                type=str(row["type"]),
                attempts=int(row["attempts"]),
                event=_serialize_event(row),
            )
            for row in rows
        ]

    def start_webhook_attempt(self, *, delivery: str, at: str) -> int | None:
        """Count an attempt on this row and say when the next one may run, and
        answer with the count. None means another pass has already settled the
        row, so this one must not send it.

        The count and the backoff go in before the send, as the usage outbox
        does, so a send that never returns still leaves the row waiting."""
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT attempts FROM webhook_outbox WHERE delivery = ? AND state = ?",
                (delivery, webhooks.PENDING),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            conn.execute(
                """
                UPDATE webhook_outbox SET attempts = ?, next_attempt_at = ?
                WHERE delivery = ? AND state = ?
                """,
                (
                    attempts,
                    webhooks.next_attempt(at, attempts),
                    delivery,
                    webhooks.PENDING,
                ),
            )
            return attempts

    def mark_webhook_delivered(self, *, delivery: str, at: str, status: int) -> None:
        """The destination took this delivery. Guarded on pending, so a row
        another pass has settled keeps what it holds."""
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE webhook_outbox
                SET state = ?, delivered_at = ?, next_attempt_at = NULL,
                    response_status = ?, reason = NULL
                WHERE delivery = ? AND state = ?
                """,
                (webhooks.DELIVERED, at, status, delivery, webhooks.PENDING),
            )

    def fail_webhook(
        self, *, delivery: str, reason: str, status: int | None = None
    ) -> None:
        """This delivery will not be made. Fail closed means it is recorded
        rather than dropped, so `run webhook status` can say what happened.
        `delivered_at` stays empty: nothing was delivered."""
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE webhook_outbox
                SET state = ?, reason = ?, response_status = ?,
                    next_attempt_at = NULL
                WHERE delivery = ? AND state = ?
                """,
                (webhooks.FAILED, reason, status, delivery, webhooks.PENDING),
            )

    def webhook_summary(self) -> dict[str, object]:
        """How the outbox stands, for `run webhook status`: the count of each
        state and the reason the last failure recorded. No URL, no key, no
        path."""
        try:
            with self._read_conn() as conn:
                counts = conn.execute(
                    "SELECT state, COUNT(*) AS rows FROM webhook_outbox GROUP BY state"
                ).fetchall()
                last = conn.execute(
                    """
                    SELECT reason FROM webhook_outbox
                    WHERE state = ? AND reason IS NOT NULL
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (webhooks.FAILED,),
                ).fetchone()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        states = {str(row["state"]): int(row["rows"]) for row in counts}
        return {
            "pending": states.get(webhooks.PENDING, 0),
            "delivered": states.get(webhooks.DELIVERED, 0),
            "failed": states.get(webhooks.FAILED, 0),
            "last_reason": None if last is None else str(last["reason"]),
        }

    def settle_background_run(
        self,
        *,
        run_id: str,
        turn_id: int,
        revision_sha: str,
        tree_sha: str,
        finished_at: str,
        turn_outcome: TurnOutcome = TurnOutcome.COMPLETED,
        failure: str | None = None,
        events_dropped: int = 0,
        worker_counts: dict[str, int] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        """Settle the turn the driver drove, with the snapshot it captured.

        `failure` is the code of a failure the driver found while the turn ran;
        the ranking puts it above a stop that arrived first.

        `events_dropped` is how many of the worker's events this turn's cap
        turned away (C19). Only a driver counts them, so only this settle
        carries the count; the launch, recovery and shutdown settles write a
        `run.finished` without it.
        """
        if not valid_sha40(revision_sha) or not valid_sha40(tree_sha):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(
                view,
                transitions.TurnReported(
                    turn_id=turn_id, outcome=turn_outcome, failure=failure
                ),
            )
            if isinstance(outcome, Refusal):
                raise _refuse(outcome)
            assert outcome.run_state is not None
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            # A turn with another queued behind it sends the run back to
            # starting, which settles nothing and so finishes nothing.
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_finished_at,
                revision=(revision_sha, tree_sha),
                events=tuple(
                    (
                        event_type,
                        effective_finished_at,
                        {
                            "status": outcome.run_state.value,
                            **(
                                {}
                                if outcome.reason is None
                                else {"reason": outcome.reason}
                            ),
                            "snapshot_status": "verified",
                            "revision_sha": revision_sha,
                            "tree_sha": tree_sha,
                            "events_dropped": events_dropped,
                            **(
                                {"worker_counts": worker_counts}
                                if worker_counts is not None
                                else {}
                            ),
                        },
                    )
                    for event_type in outcome.events
                ),
                host=self._host,
            )
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            result = _serialize_run(row)
            if before_commit is not None:
                before_commit()
            return result

    def fail_run(
        self,
        *,
        run_id: str,
        turn_id: int,
        reason: str,
        finished_at: str,
        worker_held: bool = False,
    ) -> None:
        """Settle an active run failed. `worker_held` says the driver could not
        prove this run's worker gone, which keeps the run's slot."""
        with self._write_tx() as conn:
            if worker_held:
                # Written before the transition is even asked, so a run that
                # settled meanwhile still keeps the slot its worker may hold.
                _hold_worker(conn, run_id)
            view = _read_view(conn, run_id)
            outcome = transitions.apply(
                view, transitions.DriverFailed(turn_id=turn_id, code=reason)
            )
            if isinstance(outcome, Refusal):
                # A run that settled already keeps its committed row.
                return
            assert outcome.snapshot_status is not None
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_finished_at,
                events=(
                    (
                        "run.finished",
                        effective_finished_at,
                        {
                            "status": "failed",
                            "reason": reason,
                            "snapshot_status": outcome.snapshot_status.value,
                        },
                    ),
                ),
                host=self._host,
            )

    def fail_launch(
        self,
        *,
        run_id: str,
        turn_id: int,
        code: str,
        snapshot: transitions.Snapshot,
        finished_at: str,
        revision: tuple[str, str] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        """Write a launch that failed before its worker accepted the input.

        `thread_missing` means the stored thread has no rollout left, so the
        id goes with it and the next turn starts a new thread.
        """
        if revision is not None and not (
            valid_sha40(revision[0]) and valid_sha40(revision[1])
        ):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(
                view,
                transitions.StartFailed(turn_id=turn_id, code=code, snapshot=snapshot),
            )
            if isinstance(outcome, Refusal):
                # A run that settled already keeps its committed row.
                return
            assert outcome.snapshot_status is not None
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            payload: dict[str, object] = {
                "status": "failed",
                "reason": code,
                "snapshot_status": outcome.snapshot_status.value,
            }
            if revision is not None:
                payload["revision_sha"] = revision[0]
                payload["tree_sha"] = revision[1]
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_finished_at,
                revision=revision,
                events=(("run.finished", effective_finished_at, payload),),
                host=self._host,
            )
            if code == THREAD_MISSING:
                conn.execute(
                    "UPDATE runs SET adapter_thread_id = NULL WHERE run_id = ?",
                    (run_id,),
                )
            if before_commit is not None:
                before_commit()

    def abort_launch(
        self,
        *,
        run_id: str,
        turn_id: int,
        snapshot: transitions.Snapshot,
        finished_at: str,
        code: str | None = None,
        revision: tuple[str, str] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        """Write a launch a stop ended before a worker took its turn."""
        if revision is not None and not (
            valid_sha40(revision[0]) and valid_sha40(revision[1])
        ):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            view = _read_view(conn, run_id)
            outcome = transitions.apply(
                view,
                transitions.LaunchAborted(
                    turn_id=turn_id, snapshot=snapshot, code=code
                ),
            )
            if isinstance(outcome, Refusal):
                raise _refuse(outcome)
            assert outcome.run_state is not None
            assert outcome.snapshot_status is not None
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            payload: dict[str, object] = {"status": outcome.run_state.value}
            if outcome.run_state is RunState.FAILED:
                payload["reason"] = outcome.reason
            payload["snapshot_status"] = outcome.snapshot_status.value
            if revision is not None and outcome.run_state is RunState.STOPPED:
                payload["revision_sha"] = revision[0]
                payload["tree_sha"] = revision[1]
            else:
                revision = None
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_finished_at,
                revision=revision,
                events=(("run.finished", effective_finished_at, payload),),
                host=self._host,
            )
            if before_commit is not None:
                before_commit()

    def settle_recovered_run(
        self,
        *,
        run_id: str,
        drain: transitions.Drain,
        snapshot: transitions.Snapshot,
        finished_at: str,
        revision_sha: str | None = None,
        tree_sha: str | None = None,
        reason: str | None = None,
        before_commit: Callable[[RunState, str | None], None] | None = None,
    ) -> None:
        """Decide and write what a daemon start or shutdown leaves of one
        active run.

        The transition table is asked here, inside the write transaction, so
        the row is decided from the state it holds now: a stop that committed
        `stopping` while the worker drained settles the run stopped, not
        interrupted, and a run that settled meanwhile is left alone.
        `before_commit` gets the state the row takes and the reason it
        reports, so the caller records what is written, once.

        A `held` drain is a worker this pass could not prove gone, so the run
        keeps its slot whatever the table then writes.
        """
        if revision_sha is not None and (
            not valid_sha40(revision_sha) or not valid_sha40(tree_sha)
        ):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            if drain is transitions.Drain.HELD:
                _hold_worker(conn, run_id)
            view = _read_view(conn, run_id)
            if view.state is None:
                raise RunError("store_unavailable", "run disappeared before recovery")
            if view.state not in transitions.ACTIVE_RUN_STATES:
                return
            outcome = transitions.apply(
                view,
                transitions.RecoveryObserved(
                    drain=drain, snapshot=snapshot, code=reason
                ),
            )
            if isinstance(outcome, Refusal):
                raise _refuse(outcome)
            if outcome.changes_nothing:
                return
            if outcome.run_state is None:
                # A queued run stays queued for its next turn; only the turns
                # behind that one are cancelled, and the run settles nothing.
                _write_outcome(
                    conn,
                    run_id=run_id,
                    view=view,
                    outcome=outcome,
                    at=_monotonic_timestamp(conn, run_id, finished_at),
                    host=self._host,
                )
                return
            assert outcome.run_state is not None
            assert outcome.snapshot_status is not None
            if outcome.run_state is not RunState.FAILED:
                reason = None
            keeps_revision = (
                outcome.snapshot_status is SnapshotStatus.VERIFIED
                and revision_sha is not None
                and tree_sha is not None
            )
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            payload: dict[str, object] = {
                "status": outcome.run_state.value,
                "snapshot_status": outcome.snapshot_status.value,
            }
            if reason is not None:
                payload["reason"] = reason
            if keeps_revision:
                payload["revision_sha"] = revision_sha
                payload["tree_sha"] = tree_sha
            _write_outcome(
                conn,
                run_id=run_id,
                view=view,
                outcome=outcome,
                at=effective_finished_at,
                revision=(
                    (str(revision_sha), str(tree_sha)) if keeps_revision else None
                ),
                events=(("run.finished", effective_finished_at, payload),),
                host=self._host,
            )
            if before_commit is not None:
                before_commit(outcome.run_state, reason)

    def list_runs(
        self,
        *,
        repo: str | None,
        state: str | None,
        repos: frozenset[str] | None = None,
        limit: int = RUNS_PAGE_LIMIT,
    ) -> RunsPage:
        """One page of runs, newest first.

        `repos` is the set of repositories the caller may see at all, filtered
        in SQL so a run of another repository is never read, let alone served.
        `repo` is the caller's own filter inside that set. The page holds at
        most `limit` runs and says whether the store has more, so the command
        line and a route truncate alike instead of one of them silently
        dropping the rest.
        """
        sql = [
            "SELECT * FROM runs",
            "WHERE (? IS NULL OR repo = ?) AND (? IS NULL OR state = ?)",
        ]
        parameters: list[object] = [repo, repo, state, state]
        if repos is not None:
            allowed = sorted(repos)
            names = ",".join("?" * len(allowed))
            sql.append(f"AND repo IN ({names})" if allowed else "AND 0")
            parameters.extend(allowed)
        sql.append("ORDER BY created_at DESC, run_id DESC LIMIT ?")
        parameters.append(limit + 1)
        try:
            with self._read_conn() as conn:
                rows = conn.execute(" ".join(sql), parameters).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return RunsPage(runs=[], has_more=False)
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return RunsPage(
            runs=[_serialize_run(row) for row in rows[:limit]],
            has_more=len(rows) > limit,
        )

    def show_run(
        self, run_id: str, *, load_queue_config: Callable[[], RunsConfig] | None = None
    ) -> dict[str, object]:
        row, turns, events, queue = self._read_run(
            run_id,
            after_seq=0,
            limit=None,
            with_turns=True,
            load_queue_config=load_queue_config,
        )
        result = {
            **_serialize_run(row),
            "turns": turns,
            "last_verified_revision": _last_verified_revision(turns),
            "events": events,
        }
        if queue is not None:
            result["queue"] = queue
        return result

    def events_page(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int = EVENTS_DEFAULT_LIMIT,
    ) -> dict[str, object]:
        if not _whole_number_in(after_seq, 0, EVENTS_MAX_CURSOR):
            raise RunError(
                "invalid_cursor",
                f"after_seq must be a whole number from 0 to {EVENTS_MAX_CURSOR}",
            )
        if not _whole_number_in(limit, 1, EVENTS_MAX_LIMIT):
            raise RunError(
                "invalid_limit",
                f"limit must be a whole number from 1 to {EVENTS_MAX_LIMIT}",
            )
        _, _, events, _ = self._read_run(
            run_id, after_seq=after_seq, limit=limit + 1, with_turns=False
        )
        page = events[:limit]
        return {
            "run_id": run_id,
            "events": page,
            "next_cursor": page[-1]["seq"] if page else after_seq,
            "has_more": len(events) > limit,
        }

    def _read_run(
        self,
        run_id: str,
        *,
        after_seq: int,
        limit: int | None,
        with_turns: bool,
        load_queue_config: Callable[[], RunsConfig] | None = None,
    ) -> tuple[
        sqlite3.Row,
        list[dict[str, object]],
        list[dict[str, object]],
        QueueStatus | None,
    ]:
        """Read the run's row, its events after after_seq in seq order, at
        most limit of them, with `with_turns` its turns and their steers, and
        with `load_queue_config` where a queued run waits, in one read transaction.

        A caller that answers with events alone asks for no turn: a stream
        reads a page on every tick, so reading every turn and every steer of
        the run for it is a cost that repeats per tick per stream (3C-A2-4).
        """
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if row is None:
                    raise RunError("run_not_found", "run was not found")
                queue = (
                    _queue_status(conn, run_id, load_queue_config())
                    if load_queue_config is not None and row["state"] == "queued"
                    else None
                )
                turn_rows = (
                    conn.execute(
                        "SELECT * FROM turns WHERE run_id = ? ORDER BY seq", (run_id,)
                    ).fetchall()
                    if with_turns
                    else []
                )
                steer_rows = (
                    conn.execute(
                        """
                        SELECT turn_id, seq, state, reason
                        FROM steers WHERE run_id = ? ORDER BY seq
                        """,
                        (run_id,),
                    ).fetchall()
                    if with_turns
                    else []
                )
                event_rows = conn.execute(
                    """
                    SELECT seq, turn_id, type, created_at, payload_json
                    FROM events
                    WHERE run_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (run_id, after_seq, -1 if limit is None else limit),
                ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                raise RunError("run_not_found", "run was not found") from None
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        steers: dict[int, list[dict[str, object]]] = {}
        for steer in steer_rows:
            steers.setdefault(int(steer["turn_id"]), []).append(
                {
                    "seq": int(steer["seq"]),
                    "state": steer["state"],
                    "reason": steer["reason"],
                }
            )
        return (
            row,
            [
                _serialize_turn(turn, steers.get(int(turn["turn_id"]), []))
                for turn in turn_rows
            ],
            [_serialize_event(event) for event in event_rows],
            queue,
        )

    def stream_batch(self, run_id: str, *, after_seq: int, limit: int) -> StreamBatch:
        """One pass of an open event stream: the run's state, its last event's
        seq, and at most `limit` events after the cursor, in seq order.

        The events are the page's own objects, built by the same function, so
        a stream and a page cannot drift apart. A stream never reads from a
        queue of what another writer announced: every frame it sends comes
        from this query, so concurrent producers can neither reorder an event
        nor hide one.
        """
        if not _whole_number_in(after_seq, 0, EVENTS_MAX_CURSOR):
            raise RunError(
                "invalid_cursor",
                f"after_seq must be a whole number from 0 to {EVENTS_MAX_CURSOR}",
            )
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    "SELECT state FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if row is None:
                    raise RunError("run_not_found", "run was not found")
                last = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM events "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                event_rows = conn.execute(
                    """
                    SELECT seq, turn_id, type, created_at, payload_json
                    FROM events
                    WHERE run_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (run_id, after_seq, limit),
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return StreamBatch(
            state=str(row["state"]),
            last_seq=int(last["last_seq"]),
            events=[_serialize_event(event) for event in event_rows],
        )
