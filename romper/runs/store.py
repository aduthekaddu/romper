"""SQLite WAL state store for local-root coding runs."""

import hmac
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RunError,
    valid_idempotency_key,
    valid_sha40,
)
from romper.runs.layout import DATABASE, RunsLayout

WAL_SUFFIX = "-wal"
DB_SIDECARS = (f"{DATABASE}{WAL_SUFFIX}", f"{DATABASE}-shm", f"{DATABASE}-journal")
LOCAL_CLI_ACTOR = "local-cli"
BUSY_TIMEOUT_MS = 10_000
BUSY_RETRY_SECONDS = 10.0
RUN_STATES = (
    "queued",
    "starting",
    "running",
    "stopping",
    "completed",
    "interrupted",
    "stopped",
    "failed",
)
ACTIVE_RUN_STATES = frozenset({"queued", "starting", "running", "stopping"})
SCHEMA_VERSION = 1
# SQLite's file header, and where it keeps user_version inside it.
SQLITE_HEADER_BYTES = 100
SQLITE_USER_VERSION_OFFSET = 60
# SQLite's write-ahead log: a header, then frames of a header and one page.
# The log header's salts are what says which frames belong to it.
WAL_HEADER_BYTES = 32
WAL_FRAME_HEADER_BYTES = 24
WAL_MAGIC = frozenset({0x377F0682, 0x377F0683})
WAL_PAGE_SIZE_OFFSET = 8
WAL_SALT_OFFSET = 16
WAL_SALT_BYTES = 8
WAL_FRAME_SALT_OFFSET = 8
WAL_MAX_PAGE_BYTES = 65536
# The only worker 3B runs. runs.worker has no CHECK, so 3C can add one.
FIXTURE_WORKER = "fixture"
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
EVENTS_DEFAULT_LIMIT = 100
EVENTS_MAX_LIMIT = 1000
# SQLite's largest INTEGER, so every accepted cursor binds as a query value.
EVENTS_MAX_CURSOR = 2**63 - 1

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

SCHEMA_STATEMENTS = (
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


@dataclass(frozen=True)
class CreateRunResult:
    claimed: bool
    turn_id: int | None = None
    replayed_run: dict[str, object] | None = None
    # The new run as this transaction committed it.
    created_run: dict[str, object] | None = None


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


@dataclass(frozen=True)
class ActiveRun:
    """A run left active in the store, as crash recovery reads it."""

    run_id: str
    turn_id: int
    repo: str
    state: str
    worktree_ready: bool
    base_sha: str
    # The scope a host worker ran in, as the launch recorded it. A local run
    # has none, and a host run has none before its launch.
    scope_unit: str | None = None
    scope_invocation_id: str | None = None


@dataclass(frozen=True)
class StopRequestResult:
    settled_run: dict[str, object] | None = None
    needs_wait: bool = False


def _whole_number_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _check_private_db_file(fd: int, state_fd: int, name: str) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OSError("runs database must be a private single-link regular file")
    entry = os.lstat(name, dir_fd=state_fd)
    if not stat.S_ISREG(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        raise OSError("runs database path changed while opening")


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


def _check_header_schema_version(database: Path) -> None:
    """Refuse a database whose header names another schema version.

    SQLite keeps `user_version` at a fixed offset in the file header, so this
    reads it without opening the database. A read that SQLite refuses until a
    writer rebuilds the WAL index has not checked the version yet, and the
    read-write open that rebuilds it writes to the file, which B6 forbids for
    a version this romper does not read. A header too short to hold a version
    belongs to a database with no schema, which that open cannot damage.
    """
    try:
        with open(database, "rb") as handle:
            header = handle.read(SQLITE_HEADER_BYTES)
    except OSError:
        raise RunError("store_unavailable", "runs database could not be read") from None
    if len(header) < SQLITE_HEADER_BYTES:
        return
    version = int.from_bytes(
        header[SQLITE_USER_VERSION_OFFSET : SQLITE_USER_VERSION_OFFSET + 4], "big"
    )
    if version != SCHEMA_VERSION:
        raise RunError(
            "store_unavailable",
            f"runs database has schema version {version}; this romper reads "
            f"version {SCHEMA_VERSION}",
        )


def _check_logged_schema_version(database: Path) -> None:
    """Refuse a database whose write-ahead log carries another schema version.

    The file header names the version of the last checkpoint, so a writer that
    changed the version and died leaves the new one in the log alone. Any open
    that may write checkpoints the log on its way out, which would put that
    version into a database this romper must leave as it found it (B6). So the
    log is read here as bytes: every frame this log still owns, up to the first
    whose salts say it belongs to an earlier one, and page one of any of them
    decides. A log this cannot read is one SQLite discards too.
    """
    try:
        with open(f"{database}{WAL_SUFFIX}", "rb") as handle:
            _refuse_logged_version(handle)
    except FileNotFoundError:
        return
    except OSError:
        raise RunError(
            "store_unavailable", "runs database log could not be read"
        ) from None


def _refuse_logged_version(handle: IO[bytes]) -> None:
    """Read one write-ahead log's frames and refuse a version in any of them
    that this romper does not read."""
    header = handle.read(WAL_HEADER_BYTES)
    if (
        len(header) < WAL_HEADER_BYTES
        or int.from_bytes(header[:4], "big") not in WAL_MAGIC
    ):
        return
    page_bytes = int.from_bytes(header[WAL_PAGE_SIZE_OFFSET:][:4], "big")
    if not SQLITE_HEADER_BYTES <= page_bytes <= WAL_MAX_PAGE_BYTES:
        return
    salt = header[WAL_SALT_OFFSET:][:WAL_SALT_BYTES]
    while True:
        frame = handle.read(WAL_FRAME_HEADER_BYTES)
        page = handle.read(page_bytes)
        if len(frame) < WAL_FRAME_HEADER_BYTES or len(page) < page_bytes:
            return
        if frame[WAL_FRAME_SALT_OFFSET:][:WAL_SALT_BYTES] != salt:
            return
        if int.from_bytes(frame[:4], "big") != 1:
            continue
        version = int.from_bytes(page[SQLITE_USER_VERSION_OFFSET:][:4], "big")
        if version != SCHEMA_VERSION:
            raise RunError(
                "store_unavailable",
                f"runs database log has schema version {version}; this romper "
                f"reads version {SCHEMA_VERSION}",
            )


def _check_schema_version_on_disk(database: Path) -> None:
    """Refuse another schema version before anything opens this database in a
    way that can write to it, reading only the bytes already on disk."""
    _check_header_schema_version(database)
    _check_logged_schema_version(database)


def _open_read_tx(database: Path) -> sqlite3.Connection:
    """Open one read-only transaction on the runs database."""
    conn = sqlite3.connect(
        f"{database.as_uri()}?mode=ro", uri=True, timeout=10, isolation_level=None
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("BEGIN DEFERRED")
        _schema_is_new(conn)
        return conn
    except BaseException:
        conn.close()
        raise


def _recover_wal(database: Path) -> None:
    """Let one read-write connection rebuild the WAL index a killed writer
    left behind, which a read-only connection may not do (#45). It opens an
    existing database and writes nothing itself."""
    conn = sqlite3.connect(
        f"{database.as_uri()}?mode=rw", uri=True, timeout=10, isolation_level=None
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    finally:
        conn.close()


def _is_sqlite_busy(error: sqlite3.OperationalError) -> bool:
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _begin_write_tx(conn: sqlite3.Connection) -> None:
    deadline = time.monotonic() + BUSY_RETRY_SECONDS
    delay = 0.01
    while True:
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            if mode_row is None or str(mode_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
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
    if not valid_idempotency_key(idempotency_key):
        raise RunError(
            "invalid_idempotency_key",
            f"idempotency key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} "
            "printable non-whitespace ASCII characters",
        )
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


def _optional_text(value: object) -> str | None:
    """One nullable text column, as the row holds it."""
    return None if value is None else str(value)


def check_worker(worker: object) -> None:
    """Refuse a stored worker this romper does not run."""
    if worker != FIXTURE_WORKER:
        raise RunError(
            "store_unavailable", "run names a worker this romper does not run"
        )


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


def _monotonic_timestamp(
    conn: sqlite3.Connection,
    run_id: str,
    candidate: str,
) -> str:
    candidate_dt = _parse_utc_timestamp(candidate)
    if candidate_dt is None:
        return candidate
    floor_dt = candidate_dt
    run_row = conn.execute(
        "SELECT created_at, started_at FROM runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if run_row is not None:
        for raw_ts in (run_row["created_at"], run_row["started_at"]):
            parsed = _parse_utc_timestamp(raw_ts)
            if parsed is not None and parsed > floor_dt:
                floor_dt = parsed
    event_row = conn.execute(
        "SELECT created_at FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if event_row is not None:
        parsed = _parse_utc_timestamp(event_row["created_at"])
        if parsed is not None and parsed > floor_dt:
            floor_dt = parsed
    return candidate if floor_dt == candidate_dt else floor_dt.isoformat()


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


def _stop_queued_run(
    conn: sqlite3.Connection, run_id: str, requested_at: str
) -> dict[str, object]:
    """Settle a queued run as stopped. It never started, so it has no worktree,
    no snapshot, and cannot resume."""
    finished_at = _monotonic_timestamp(conn, run_id, requested_at)
    conn.execute(
        "UPDATE runs SET state = 'stopped', resumable = 0, finished_at = ? "
        "WHERE run_id = ?",
        (finished_at, run_id),
    )
    turn_id = conn.execute(
        "SELECT turn_id FROM turns WHERE run_id = ? AND seq = 1", (run_id,)
    ).fetchone()["turn_id"]
    conn.execute(
        "UPDATE turns SET state = 'stopped', finished_at = ? WHERE turn_id = ?",
        (finished_at, turn_id),
    )
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    _insert_event(
        conn,
        run_id=run_id,
        turn_id=turn_id,
        event_type="run.finished",
        created_at=finished_at,
        payload={"status": "stopped", "snapshot_status": row["snapshot_status"]},
    )
    return _serialize_run(row)


ACTIVE_RUN_QUERY = """
    SELECT runs.run_id, runs.repo, runs.state, runs.worktree_ready,
           runs.base_sha, turns.turn_id, turns.scope_unit,
           turns.scope_invocation_id
    FROM runs JOIN turns
        ON turns.run_id = runs.run_id AND turns.seq = 1
    WHERE runs.state IN ('queued', 'starting', 'running', 'stopping')
"""


def _active_run(row: sqlite3.Row) -> ActiveRun:
    return ActiveRun(
        run_id=str(row["run_id"]),
        turn_id=int(row["turn_id"]),
        repo=str(row["repo"]),
        state=str(row["state"]),
        worktree_ready=bool(row["worktree_ready"]),
        base_sha=str(row["base_sha"]),
        scope_unit=_optional_text(row["scope_unit"]),
        scope_invocation_id=_optional_text(row["scope_invocation_id"]),
    )


def _schema_is_new(conn: sqlite3.Connection) -> bool:
    """True for an empty database. Refuse any schema version but ours.

    One statement reads the version and whether any table exists, so a writer
    that creates the schema cannot commit between the two reads.
    """
    version, has_tables = conn.execute(
        "SELECT user_version, EXISTS (SELECT 1 FROM sqlite_master) "
        "FROM pragma_user_version"
    ).fetchone()
    if version == SCHEMA_VERSION:
        return False
    if version == 0 and not has_tables:
        return True
    raise RunError(
        "store_unavailable",
        f"runs database has schema version {version}; this romper reads "
        f"version {SCHEMA_VERSION}",
    )


def _ensure_schema(conn: sqlite3.Connection) -> None:
    # Decide inside the write transaction: another writer may have created
    # the schema since this connection first checked it.
    if _schema_is_new(conn):
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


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
    def __init__(self, layout: RunsLayout) -> None:
        self.layout = layout

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        self.layout.verify_root()
        state_fd = self.layout.open_state_dir(create=True)
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            db_fd = os.open(
                DATABASE,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=state_fd,
            )
            try:
                _check_private_db_file(db_fd, state_fd, DATABASE)
            finally:
                os.close(db_fd)
        finally:
            os.close(state_fd)

        self.layout.verify_root()
        # Refuse another version before this open: it writes to the file, and
        # closing it checkpoints the log into the file as well (B6), so a
        # refusal that came from the connection would come too late.
        _check_schema_version_on_disk(self.layout.database)
        try:
            conn = sqlite3.connect(
                self.layout.database, timeout=10, isolation_level=None
            )
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be opened"
            ) from None
        conn.row_factory = sqlite3.Row
        committed = False
        try:
            # Refuse another version before WAL changes the header of the file.
            _schema_is_new(conn)
            _begin_write_tx(conn)
            _ensure_schema(conn)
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

    def _has_verified_read_db(self) -> bool:
        self.layout.verify_root()
        try:
            state_fd = self.layout.open_state_dir(create=False)
        except FileNotFoundError:
            return False
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            try:
                db_fd = os.open(
                    DATABASE,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=state_fd,
                )
            except FileNotFoundError:
                return False
            try:
                _check_private_db_file(db_fd, state_fd, DATABASE)
            finally:
                os.close(db_fd)
        finally:
            os.close(state_fd)
        return True

    @contextmanager
    def _maybe_read_conn(self) -> Iterator[sqlite3.Connection | None]:
        if not self._has_verified_read_db():
            yield None
            return

        self.layout.verify_root()
        try:
            try:
                conn = _open_read_tx(self.layout.database)
            except sqlite3.OperationalError as error:
                if not _needs_wal_recovery(error):
                    raise
                # The version check comes first: the open that rebuilds the
                # index writes to the file (B6).
                _check_schema_version_on_disk(self.layout.database)
                _recover_wal(self.layout.database)
                conn = _open_read_tx(self.layout.database)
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

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._maybe_read_conn() as conn:
            if conn is None:
                raise RunError("run_not_found", "run was not found")
            yield conn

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
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return None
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
        idempotency_key: str | None = None,
        request_sha256: str | None = None,
        actor: str = LOCAL_CLI_ACTOR,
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
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo, agent, state, snapshot_status,
                    resumable, worktree_ready, worktree, base_sha,
                    revision_sha, tree_sha, created_at, started_at, finished_at,
                    worker
                )
                VALUES (
                    ?, ?, ?, 'queued', 'pending', 0, 0, ?, ?, NULL, NULL, ?, NULL, NULL,
                    ?
                )
                """,
                (
                    run_id,
                    repo,
                    agent,
                    worktree,
                    base_sha,
                    created_at,
                    FIXTURE_WORKER,
                ),
            )
            cursor = conn.execute(
                """
                INSERT INTO turns (
                    run_id, seq, state, created_at, started_at, finished_at,
                    prompt_length, prompt_sha256
                )
                VALUES (?, 1, 'queued', ?, NULL, NULL, ?, ?)
                """,
                (
                    run_id,
                    created_at,
                    prompt_digest["length"],
                    prompt_digest["sha256"],
                ),
            )
            turn_id = int(cursor.lastrowid)
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.queued",
                created_at=created_at,
                payload={"repo": repo, "agent": agent, "base_sha": base_sha},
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

    def check_schema(self) -> None:
        """Create the schema in a new database; refuse another version."""
        with self._write_tx():
            pass

    def queued_run_ids(self) -> list[str]:
        """Daemon runs waiting to start, oldest first."""
        try:
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return []
                rows = conn.execute(
                    "SELECT run_id FROM runs WHERE state = 'queued' ORDER BY rowid"
                ).fetchall()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return [str(row["run_id"]) for row in rows]

    def active_runs(self) -> list[ActiveRun]:
        """Every run still active, oldest first, for crash recovery."""
        try:
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return []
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
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return None
                row = conn.execute(
                    f"{ACTIVE_RUN_QUERY} AND runs.run_id = ?", (run_id,)
                ).fetchone()
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return None if row is None else _active_run(row)

    def claim_run(self, run_id: str) -> RunClaim | None:
        """Move a queued daemon run to starting. None if it is no longer queued."""
        with self._write_tx() as conn:
            cursor = conn.execute(
                "UPDATE runs SET state = 'starting' WHERE run_id = ? "
                "AND state = 'queued'",
                (run_id,),
            )
            if cursor.rowcount != 1:
                return None
            row = conn.execute(
                """
                SELECT runs.repo, runs.worker, runs.base_sha, runs.created_at,
                       turns.turn_id, turns.seq,
                       turns.prompt_length, turns.prompt_sha256
                FROM runs JOIN turns ON turns.run_id = runs.run_id AND turns.seq = 1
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
            )

    def release_claim(self, run_id: str) -> bool:
        """Put a claim back in the queue, when nothing was built for it.

        A stop can arrive between a claim and the launch it was made for. No
        worker started and no workspace exists, so the run goes back to queued
        for the next daemon rather than failing work that never ran (B10).
        """
        with self._write_tx() as conn:
            cursor = conn.execute(
                "UPDATE runs SET state = 'queued' WHERE run_id = ? "
                "AND state = 'starting' AND worktree_ready = 0",
                (run_id,),
            )
            return cursor.rowcount == 1

    def mark_worktree_ready(self, run_id: str) -> None:
        with self._write_tx() as conn:
            cursor = conn.execute(
                "UPDATE runs SET worktree_ready = 1 WHERE run_id = ? "
                "AND state IN ('starting', 'stopping')",
                (run_id,),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable",
                    "run state changed before its worktree was ready",
                )

    def record_scope_unit(self, *, run_id: str, turn_id: int, unit: str) -> None:
        """Name the scope this run's worker is about to run in.

        It is written before the launch and only once in the run: a run whose
        worktree is ready and none of whose turns names a scope is a run no
        worker has started. A second scope anywhere in the run is refused,
        because recovery reads the scope of the run's first turn, so a unit
        recorded on any other turn would be one no stop can reach. A run has
        one turn in this slice; the slice that adds follow-up turns has to
        change this rule and that read together.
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
            recorded = conn.execute(
                "SELECT COUNT(*) AS taken FROM turns "
                "WHERE run_id = ? AND scope_unit IS NOT NULL",
                (run_id,),
            ).fetchone()
            if int(recorded["taken"]):
                raise RunError(
                    "store_unavailable", "run already recorded a worker scope"
                )
            cursor = conn.execute(
                "UPDATE turns SET scope_unit = ? WHERE turn_id = ? AND run_id = ?",
                (unit, turn_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "turn changed before its scope was recorded"
                )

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
        started_at: str,
        base_sha: str,
        message_at: str,
        prompt_digest: dict[str, int | str],
    ) -> dict[str, object]:
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT state FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is None:
                raise RunError("run_not_found", "run was not found")
            current_state = str(existing["state"])
            if current_state not in ("queued", "starting", "stopping"):
                raise RunError("store_unavailable", "run state changed before start")
            next_state = "stopping" if current_state == "stopping" else "running"
            effective_started_at = _monotonic_timestamp(conn, run_id, started_at)
            cursor = conn.execute(
                """
                UPDATE runs
                SET state = ?, worktree_ready = 1, started_at = ?
                WHERE run_id = ? AND state = ?
                """,
                (next_state, effective_started_at, run_id, current_state),
            )
            if cursor.rowcount != 1:
                raise RunError("store_unavailable", "run state changed before start")
            conn.execute(
                """
                UPDATE turns
                SET state = 'running', started_at = ?
                WHERE turn_id = ? AND run_id = ?
                """,
                (effective_started_at, turn_id, run_id),
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.started",
                created_at=effective_started_at,
                payload={"base_sha": base_sha},
            )
            effective_message_at = _monotonic_timestamp(conn, run_id, message_at)
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="message.user",
                created_at=effective_message_at,
                payload={"delivery": "initial", "prompt": prompt_digest},
            )
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return _serialize_run(row)

    def is_stop_requested(self, run_id: str) -> bool:
        try:
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return False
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
        if not self._has_verified_read_db():
            raise RunError("run_not_found", "run was not found")
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RunError("run_not_found", "run was not found")
            state = str(row["state"])
            if state == "stopped":
                # A run stopped before it started has no worktree to snapshot.
                if int(row["worktree_ready"]) == 1 and (
                    str(row["snapshot_status"]) != "verified"
                    or not valid_sha40(row["base_sha"])
                    or not valid_sha40(row["revision_sha"])
                    or not valid_sha40(row["tree_sha"])
                ):
                    raise RunError(
                        "run_failed",
                        f"stopped run {run_id} does not have a verified snapshot",
                        run_id=run_id,
                        state=state,
                    )
                return StopRequestResult(
                    settled_run=_serialize_run(row),
                    needs_wait=False,
                )
            if state == "completed":
                raise RunError(
                    "run_already_completed",
                    f"run {run_id} already completed",
                    run_id=run_id,
                    state=state,
                )
            if state == "interrupted":
                raise RunError(
                    "run_interrupted",
                    f"run {run_id} is already interrupted",
                    run_id=run_id,
                    state=state,
                )
            if state == "failed":
                raise RunError(
                    _failure_reason(conn, run_id),
                    f"run {run_id} already failed",
                    run_id=run_id,
                    state=state,
                )
            if state == "queued":
                # No daemon thread holds a queued run, so stop settles it here.
                return StopRequestResult(
                    settled_run=_stop_queued_run(conn, run_id, requested_at),
                    needs_wait=False,
                )
            if state in ("starting", "running"):
                conn.execute(
                    """
                    UPDATE runs
                    SET state = 'stopping'
                    WHERE run_id = ? AND state IN ('starting', 'running')
                    """,
                    (run_id,),
                )
                return StopRequestResult(needs_wait=True)
            if state == "stopping":
                return StopRequestResult(needs_wait=True)
            raise RunError(
                "store_unavailable",
                "run has an unsupported state",
                run_id=run_id,
                state=state,
            )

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
                created_at=created_at,
                payload=payload,
            )

    def settle_background_run(
        self,
        *,
        run_id: str,
        turn_id: int,
        revision_sha: str,
        tree_sha: str,
        finished_at: str,
        force_stopped: bool = False,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        if not valid_sha40(revision_sha) or not valid_sha40(tree_sha):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT state FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if existing is None:
                raise RunError("store_unavailable", "run disappeared before settlement")
            current_state = str(existing["state"])
            if current_state == "stopping":
                target_state = "stopped"
            elif current_state == "running" and not force_stopped:
                target_state = "completed"
            else:
                raise RunError(
                    "store_unavailable", "run state changed before settlement"
                )
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            cursor = conn.execute(
                """
                UPDATE runs
                SET state = ?,
                    snapshot_status = 'verified',
                    resumable = 1,
                    revision_sha = ?,
                    tree_sha = ?,
                    finished_at = ?
                WHERE run_id = ? AND state = ?
                """,
                (
                    target_state,
                    revision_sha,
                    tree_sha,
                    effective_finished_at,
                    run_id,
                    current_state,
                ),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "run state changed before settlement"
                )
            turn_cursor = conn.execute(
                """
                UPDATE turns
                SET state = ?, finished_at = ?
                WHERE turn_id = ?
                  AND run_id = ?
                  AND state IN ('queued', 'running', 'interrupting')
                """,
                (target_state, effective_finished_at, turn_id, run_id),
            )
            if turn_cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "turn state changed before settlement"
                )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.finished",
                created_at=effective_finished_at,
                payload={
                    "status": target_state,
                    "snapshot_status": "verified",
                    "revision_sha": revision_sha,
                    "tree_sha": tree_sha,
                },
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
        snapshot_status: str = "failed",
    ) -> None:
        with self._write_tx() as conn:
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            cursor = conn.execute(
                """
                UPDATE runs
                SET state = 'failed',
                    snapshot_status = ?,
                    resumable = 0,
                    revision_sha = NULL,
                    tree_sha = NULL,
                    finished_at = ?
                WHERE run_id = ? AND state IN ('queued', 'starting', 'running', 'stopping')
                """,
                (snapshot_status, effective_finished_at, run_id),
            )
            if cursor.rowcount != 1:
                return
            conn.execute(
                """
                UPDATE turns
                SET state = 'failed', finished_at = ?
                WHERE turn_id = ? AND run_id = ?
                """,
                (effective_finished_at, turn_id, run_id),
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.finished",
                created_at=effective_finished_at,
                payload={
                    "status": "failed",
                    "reason": reason,
                    "snapshot_status": snapshot_status,
                },
            )

    def settle_recovered_run(
        self,
        *,
        run_id: str,
        turn_id: int,
        expected_state: str,
        state: str,
        snapshot_status: str,
        resumable: int,
        finished_at: str,
        revision_sha: str | None = None,
        tree_sha: str | None = None,
        reason: str | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> str | None:
        """Write what recovery decided for one active run, under the state it
        decided from.

        Returns None when it wrote the decision, or the state the row holds
        instead, which is every answer the caller needs: a run that moved to
        another active state (a stop that commits `stopping` while the worker
        drains) has to be decided again, and a run that settled meanwhile has
        no decision left to write. One guarded write is the only place a
        recovered run changes state.
        """
        if revision_sha is not None and (
            not valid_sha40(revision_sha) or not valid_sha40(tree_sha)
        ):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT state FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is None:
                raise RunError("store_unavailable", "run disappeared before recovery")
            current_state = str(existing["state"])
            if current_state != expected_state:
                return current_state
            effective_finished_at = _monotonic_timestamp(conn, run_id, finished_at)
            cursor = conn.execute(
                """
                UPDATE runs
                SET state = ?,
                    snapshot_status = ?,
                    resumable = ?,
                    revision_sha = ?,
                    tree_sha = ?,
                    finished_at = ?
                WHERE run_id = ? AND state = ?
                """,
                (
                    state,
                    snapshot_status,
                    resumable,
                    revision_sha,
                    tree_sha,
                    effective_finished_at,
                    run_id,
                    current_state,
                ),
            )
            if cursor.rowcount != 1:
                raise RunError("store_unavailable", "run state changed during recovery")
            turn_cursor = conn.execute(
                """
                UPDATE turns
                SET state = ?, finished_at = ?
                WHERE turn_id = ?
                  AND run_id = ?
                  AND state IN ('queued', 'running', 'interrupting')
                """,
                (state, effective_finished_at, turn_id, run_id),
            )
            if turn_cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "turn state changed during recovery"
                )
            payload: dict[str, object] = {
                "status": state,
                "snapshot_status": snapshot_status,
            }
            if reason is not None:
                payload["reason"] = reason
            if revision_sha is not None:
                payload["revision_sha"] = revision_sha
                payload["tree_sha"] = tree_sha
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.finished",
                created_at=effective_finished_at,
                payload=payload,
            )
            if before_commit is not None:
                before_commit()
            return None

    def list_runs(
        self, *, repo: str | None, state: str | None
    ) -> list[dict[str, object]]:
        try:
            with self._maybe_read_conn() as conn:
                if conn is None:
                    return []
                rows = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE (:repo IS NULL OR repo = :repo)
                      AND (:state IS NULL OR state = :state)
                    ORDER BY created_at DESC, run_id DESC
                    """,
                    {"repo": repo, "state": state},
                ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be read"
            ) from None
        return [_serialize_run(row) for row in rows]

    def show_run(self, run_id: str) -> dict[str, object]:
        row, events = self._read_run(run_id, after_seq=0, limit=None)
        return {**_serialize_run(row), "events": events}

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
        _, events = self._read_run(run_id, after_seq=after_seq, limit=limit + 1)
        page = events[:limit]
        return {
            "run_id": run_id,
            "events": page,
            "next_cursor": page[-1]["seq"] if page else after_seq,
            "has_more": len(events) > limit,
        }

    def _read_run(
        self, run_id: str, *, after_seq: int, limit: int | None
    ) -> tuple[sqlite3.Row, list[dict[str, object]]]:
        """Read the run's row and its events after after_seq, in seq order,
        at most limit of them, in one read transaction."""
        try:
            with self._read_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if row is None:
                    raise RunError("run_not_found", "run was not found")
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
        return row, [
            {
                "seq": int(event["seq"]),
                "turn_id": event["turn_id"],
                "type": event["type"],
                "created_at": event["created_at"],
                "payload": json.loads(event["payload_json"]),
            }
            for event in event_rows
        ]
