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
from pathlib import Path

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RunError,
    open_private_subdir,
    valid_idempotency_key,
    valid_sha40,
    verify_local_root_path,
)

STATE_DIR = "state"
DB_FILE = "runs.sqlite3"
DB_SIDECARS = (f"{DB_FILE}-wal", f"{DB_FILE}-shm", f"{DB_FILE}-journal")
LOCAL_CLI_ACTOR = "local-cli"
BUSY_TIMEOUT_MS = 10_000
BUSY_RETRY_SECONDS = 10.0
ACTIVE_RUN_STATES = frozenset({"queued", "starting", "running", "stopping"})
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")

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
        finished_at TEXT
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


def _check_sidecar(state_fd: int, name: str) -> bool:
    try:
        info = os.lstat(name, dir_fd=state_fd)
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise OSError("runs database sidecar must be a private single-link file")
    return True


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
    existing_run_id = str(row["run_id"])
    if str(row["repo"]) != expected_repo:
        raise RunError(
            "store_unavailable",
            "idempotency record does not match the persisted run repository",
        )
    state = str(row["state"])
    snapshot_status = str(row["snapshot_status"])
    if state == "completed":
        if (
            snapshot_status != "verified"
            or not valid_sha40(row["base_sha"])
            or not valid_sha40(row["revision_sha"])
            or not valid_sha40(row["tree_sha"])
        ):
            raise RunError(
                "run_failed",
                f"existing run {existing_run_id} does not have a verified snapshot; "
                "bounded --wait never auto-relaunches existing claims "
                "(inspect with 'romper run show')",
                run_id=existing_run_id,
                state=state,
            )
        return _serialize_run(row)
    if state in ACTIVE_RUN_STATES:
        raise RunError(
            "run_in_progress",
            f"idempotency key is already claimed by {state} run {existing_run_id}; "
            "bounded --wait does not attach to or relaunch existing claims "
            "(inspect with 'romper run show' or replay after completion)",
            run_id=existing_run_id,
            state=state,
        )
    if state == "interrupted":
        raise RunError(
            "run_interrupted",
            f"idempotency key is already bound to interrupted run {existing_run_id}; "
            "bounded --wait never auto-relaunches interrupted claims "
            "(inspect with 'romper run show')",
            run_id=existing_run_id,
            state=state,
        )
    if state == "stopped":
        raise RunError(
            "run_stopped",
            f"idempotency key is already bound to stopped run {existing_run_id}; "
            "bounded --wait never auto-relaunches stopped claims "
            "(inspect with 'romper run show')",
            run_id=existing_run_id,
            state=state,
        )
    raise RunError(
        "run_failed",
        f"idempotency key is already bound to failed run {existing_run_id}; "
        "bounded --wait never auto-relaunches failed claims "
        "(inspect with 'romper run show')",
        run_id=existing_run_id,
        state=state,
    )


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


def _serialize_run(row: sqlite3.Row) -> dict[str, object]:
    return {
        "run_id": row["run_id"],
        "repo": row["repo"],
        "agent": row["agent"],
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
    def __init__(self, root_fd: int, resolved_root: Path) -> None:
        self.root_fd = root_fd
        self.resolved_root = resolved_root
        self.db_path = resolved_root / STATE_DIR / DB_FILE

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        verify_local_root_path(self.root_fd, self.resolved_root)
        state_fd = open_private_subdir(self.root_fd, STATE_DIR, create=True)
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            db_fd = os.open(
                DB_FILE,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=state_fd,
            )
            try:
                _check_private_db_file(db_fd, state_fd, DB_FILE)
            finally:
                os.close(db_fd)
        finally:
            os.close(state_fd)

        verify_local_root_path(self.root_fd, self.resolved_root)
        try:
            conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be opened"
            ) from None
        conn.row_factory = sqlite3.Row
        committed = False
        try:
            _begin_write_tx(conn)
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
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
        verify_local_root_path(self.root_fd, self.resolved_root)
        try:
            state_fd = open_private_subdir(self.root_fd, STATE_DIR, create=False)
        except FileNotFoundError:
            return False
        try:
            for sidecar in DB_SIDECARS:
                _check_sidecar(state_fd, sidecar)
            try:
                db_fd = os.open(
                    DB_FILE,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=state_fd,
                )
            except FileNotFoundError:
                return False
            try:
                _check_private_db_file(db_fd, state_fd, DB_FILE)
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

        verify_local_root_path(self.root_fd, self.resolved_root)
        try:
            conn = sqlite3.connect(
                f"{self.db_path.as_uri()}?mode=ro",
                uri=True,
                timeout=10,
                isolation_level=None,
            )
        except sqlite3.Error:
            raise RunError(
                "store_unavailable", "runs database could not be opened"
            ) from None
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("BEGIN DEFERRED")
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
        idempotency_key: str | None = None,
        request_sha256: str | None = None,
        actor: str = LOCAL_CLI_ACTOR,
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
                    revision_sha, tree_sha, created_at, started_at, finished_at
                )
                VALUES (?, ?, ?, 'queued', 'pending', 0, 0, ?, ?, NULL, NULL, ?, NULL, NULL)
                """,
                (run_id, repo, agent, worktree, base_sha, created_at),
            )
            cursor = conn.execute(
                """
                INSERT INTO turns (run_id, seq, state, created_at, started_at, finished_at)
                VALUES (?, 1, 'queued', ?, NULL, NULL)
                """,
                (run_id, created_at),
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
            return CreateRunResult(claimed=True, turn_id=turn_id)

    def mark_running(
        self,
        *,
        run_id: str,
        turn_id: int,
        started_at: str,
        base_sha: str,
        message_at: str,
        prompt_digest: dict[str, int | str],
    ) -> None:
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE runs
                SET state = 'running', worktree_ready = 1, started_at = ?
                WHERE run_id = ?
                """,
                (started_at, run_id),
            )
            conn.execute(
                """
                UPDATE turns
                SET state = 'running', started_at = ?
                WHERE turn_id = ? AND run_id = ?
                """,
                (started_at, turn_id, run_id),
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.started",
                created_at=started_at,
                payload={"base_sha": base_sha},
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="message.user",
                created_at=message_at,
                payload={"delivery": "initial", "prompt": prompt_digest},
            )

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

    def complete_run(
        self,
        *,
        run_id: str,
        turn_id: int,
        revision_sha: str,
        tree_sha: str,
        finished_at: str,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        if not valid_sha40(revision_sha) or not valid_sha40(tree_sha):
            raise RunError("git_failed", "snapshot identifiers are invalid")
        with self._write_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE runs
                SET state = 'completed',
                    snapshot_status = 'verified',
                    resumable = 1,
                    revision_sha = ?,
                    tree_sha = ?,
                    finished_at = ?
                WHERE run_id = ? AND state = 'running'
                """,
                (revision_sha, tree_sha, finished_at, run_id),
            )
            if cursor.rowcount != 1:
                raise RunError(
                    "store_unavailable", "run state changed before settlement"
                )
            turn_cursor = conn.execute(
                """
                UPDATE turns
                SET state = 'completed', finished_at = ?
                WHERE turn_id = ? AND run_id = ? AND state = 'running'
                """,
                (finished_at, turn_id, run_id),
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
                created_at=finished_at,
                payload={
                    "status": "completed",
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
            conn.execute(
                """
                UPDATE runs
                SET state = 'failed',
                    snapshot_status = ?,
                    resumable = 0,
                    revision_sha = NULL,
                    tree_sha = NULL,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (snapshot_status, finished_at, run_id),
            )
            conn.execute(
                """
                UPDATE turns
                SET state = 'failed', finished_at = ?
                WHERE turn_id = ? AND run_id = ?
                """,
                (finished_at, turn_id, run_id),
            )
            _insert_event(
                conn,
                run_id=run_id,
                turn_id=turn_id,
                event_type="run.finished",
                created_at=finished_at,
                payload={
                    "status": "failed",
                    "reason": reason,
                    "snapshot_status": snapshot_status,
                },
            )

    def show_run(self, run_id: str) -> dict[str, object]:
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
                    WHERE run_id = ?
                    ORDER BY seq ASC
                    """,
                    (run_id,),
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
        result = _serialize_run(row)
        result["events"] = [
            {
                "seq": int(event["seq"]),
                "turn_id": event["turn_id"],
                "type": event["type"],
                "created_at": event["created_at"],
                "payload": json.loads(event["payload_json"]),
            }
            for event in event_rows
        ]
        return result
