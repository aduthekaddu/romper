"""Schema v5: one path builds a store or brings an older one forward, and it
is frozen.

A v1, a v2, a v3 and a v4 store are built here from the frozen DDL each had on
disk, not
from the code under test, so a migration is read against what is really there.
Every opener is checked against the one version gate: only the current version
opens, the daemon alone builds or migrates, and a CLI command never creates the
file.
"""

import json
import os
import sqlite3
import time
from pathlib import Path

from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _cli_output,
    _fault_launcher,
    _seed_scratch_repo,
    _start_background_run,
    _wait_for_observer_line,
    _wait_for_run_state,
    _write_runs_config,
)
from test_runs_daemon_e2e import _held_daemon_lock

from romper.runs import driver
from romper.runs.layout import RunsLayout

pytest_plugins = ["test_runs_core_e2e"]

SCHEMA_VERSION = 5
DATABASE = "runs.sqlite3"

# B8's frozen v1 DDL, the shape a store on disk has before this upgrade.
SCHEMA_V1_SQL = {
    "turns_one_active": """
        CREATE UNIQUE INDEX turns_one_active
            ON turns(run_id)
            WHERE state IN ('running', 'interrupting')
    """,
    "events": """
        CREATE TABLE events (
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            seq INTEGER NOT NULL,
            turn_id INTEGER,
            type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(run_id, seq)
        )
    """,
    "idempotency_keys": """
        CREATE TABLE idempotency_keys (
            actor TEXT NOT NULL,
            repo TEXT NOT NULL,
            key TEXT NOT NULL,
            request_sha256 TEXT NOT NULL,
            run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
            created_at TEXT NOT NULL,
            PRIMARY KEY(actor, repo, key)
        )
    """,
    "runs": """
        CREATE TABLE runs (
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
    "turns": """
        CREATE TABLE turns (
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
}

# Every object `sqlite_master` holds at version 2, in (type, name) order.
SCHEMA_V2_OBJECTS = (
    ("index", "sqlite_autoindex_events_1"),
    ("index", "sqlite_autoindex_idempotency_keys_1"),
    ("index", "sqlite_autoindex_idempotency_keys_2"),
    ("index", "sqlite_autoindex_message_keys_1"),
    ("index", "sqlite_autoindex_runs_1"),
    ("index", "sqlite_autoindex_steers_1"),
    ("index", "sqlite_autoindex_turns_1"),
    ("index", "sqlite_autoindex_usage_outbox_1"),
    ("index", "sqlite_autoindex_usage_outbox_2"),
    ("index", "turns_one_active"),
    ("table", "events"),
    ("table", "idempotency_keys"),
    ("table", "message_keys"),
    ("table", "runs"),
    ("table", "sqlite_sequence"),
    ("table", "steers"),
    ("table", "store_scrub"),
    ("table", "turns"),
    ("table", "usage_outbox"),
)

# The DDL of each object SQLite records SQL for. An automatic index has none.
# `runs` and `turns` read as v1's text with v2's columns added after the last
# column of each, which is where SQLite writes a column an ALTER added.
SCHEMA_V2_SQL = {
    "turns_one_active": """
        CREATE UNIQUE INDEX turns_one_active
            ON turns(run_id)
            WHERE state IN ('running', 'interrupting')
    """,
    "events": SCHEMA_V1_SQL["events"],
    "idempotency_keys": SCHEMA_V1_SQL["idempotency_keys"],
    "sqlite_sequence": "CREATE TABLE sqlite_sequence(name,seq)",
    "runs": """
        CREATE TABLE runs (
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
            , adapter_thread_id TEXT)
    """,
    "turns": """
        CREATE TABLE turns (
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
            delivery TEXT NOT NULL DEFAULT 'initial',
            prompt TEXT,
            revision_sha TEXT,
            tree_sha TEXT,
            snapshot_status TEXT NOT NULL DEFAULT 'pending',
            reason TEXT,
            usage_state TEXT NOT NULL DEFAULT 'none',
            usage_model TEXT,
            usage_input INTEGER,
            usage_output INTEGER,
            usage_cache_read INTEGER,
            usage_cache_write INTEGER,
            UNIQUE(run_id, seq)
        )
    """,
    "steers": """
        CREATE TABLE steers (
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
    "usage_outbox": """
        CREATE TABLE usage_outbox (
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
    "message_keys": """
        CREATE TABLE message_keys (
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
    "store_scrub": """
        CREATE TABLE store_scrub (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            pending INTEGER NOT NULL
        )
    """,
}

# Every object `sqlite_master` holds at version 3, in (type, name) order: v2's
# objects, the two webhook tables and the indexes their keys bring.
SCHEMA_V3_OBJECTS = tuple(
    sorted(
        (
            *SCHEMA_V2_OBJECTS,
            ("index", "sqlite_autoindex_webhook_cursor_1"),
            ("index", "sqlite_autoindex_webhook_outbox_1"),
            ("index", "sqlite_autoindex_webhook_outbox_2"),
            ("table", "webhook_cursor"),
            ("table", "webhook_outbox"),
        )
    )
)

# v3 adds two tables and changes no column of any other, so every other
# object's DDL is v2's text.
SCHEMA_V3_SQL = {
    **SCHEMA_V2_SQL,
    "webhook_cursor": """
        CREATE TABLE webhook_cursor (
            run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
            last_seq INTEGER NOT NULL
        )
    """,
    "webhook_outbox": """
        CREATE TABLE webhook_outbox (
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
}

# v4 adds three columns to `runs` and one table, so the object list is v3's
# plus `artifacts` and the two indexes SQLite builds for its primary key and
# its unique key. SQLite writes each ALTER column after the last column of the
# table.
SCHEMA_V4_OBJECTS = tuple(
    sorted(
        (
            *SCHEMA_V3_OBJECTS,
            ("index", "sqlite_autoindex_artifacts_1"),
            ("index", "sqlite_autoindex_artifacts_2"),
            ("table", "artifacts"),
        )
    )
)
SCHEMA_V4_SQL = {
    **SCHEMA_V3_SQL,
    "runs": SCHEMA_V3_SQL["runs"].replace(
        ", adapter_thread_id TEXT)",
        ", adapter_thread_id TEXT, gui INTEGER NOT NULL DEFAULT 0"
        ", display INTEGER, display_generation TEXT)",
    ),
    "artifacts": """
        CREATE TABLE artifacts (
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
}

# v5 adds one column each to `runs`, `turns` and `artifacts` and no object of
# its own, and SQLite writes an added column after the table's last column and
# before its table constraints.
SCHEMA_V5_OBJECTS = SCHEMA_V4_OBJECTS
SCHEMA_V5_SQL = {
    **SCHEMA_V4_SQL,
    "runs": SCHEMA_V4_SQL["runs"].replace(
        ", display_generation TEXT)",
        ", display_generation TEXT, worker_held INTEGER NOT NULL DEFAULT 0)",
    ),
    "turns": SCHEMA_V4_SQL["turns"].replace(
        "usage_cache_write INTEGER,",
        "usage_cache_write INTEGER, claimed_at TEXT,",
    ),
    "artifacts": SCHEMA_V4_SQL["artifacts"].replace(
        "finished_at TEXT,",
        "finished_at TEXT, recorder TEXT NOT NULL DEFAULT 'stopped',",
    ),
}
# What v5 puts on an artifact row: the claim on a recorder's stop, held by a
# row that was still recording and dropped by a row that had settled, which is
# where v4's own recovery looked. The column as SQLite reports it, after the
# table's v4 columns.
V5_ARTIFACT_CLAIMS = {"running.mp4": "running", "settled.mp4": "stopped"}
V5_ARTIFACTS_TABLE_INFO = (("recorder", "TEXT", 1, "'stopped'", 0),)

# What v4 puts on every run row, and what each column reads as before a run
# asks for a display.
V4_RUN_COLUMNS = {"gui": 0, "display": None, "display_generation": None}
# The same three as SQLite reports them on `runs`: name, type, nullability,
# default and primary-key position. The column ids are the end of the table, so
# the test that reads them puts them after v2's last column.
V4_RUNS_TABLE_INFO = (
    ("gui", "INTEGER", 1, "0", 0),
    ("display", "INTEGER", 0, None, 0),
    ("display_generation", "TEXT", 0, None, 0),
)

# What v5 puts on a run row that settled with its worker proved gone, and on
# every run the daemon that migrates settles itself before it claims anything.
V5_RUN_COLUMNS = {"worker_held": 0}
V5_RUNS_TABLE_INFO = (("worker_held", "INTEGER", 1, "0", 0),)
# When a turn's claim took its slot, which no older version recorded.
V5_TURNS_TABLE_INFO = (("claimed_at", "TEXT", 0, None, 0),)
# Every key v5 adds to a row, on any table.
V5_ADDED_KEYS = {*V5_RUN_COLUMNS, "claimed_at", "recorder"}

# The two reasons a store before v5 recorded for a run it settled closed
# without proving its worker gone, and the run each is written on here: one the
# driver failed on its own undrained scope, one a recovery failed after its
# wait for the worker lock ran out. v4 had no column to mark them with, so the
# upgrade has to, or their live workers are counted by nothing.
V4_UNPROVED_RUNS = {
    "scope_undrained": "00000000000000e1",
    "worker_unavailable": "00000000000000e2",
}

# Every column the steps above v2 add to `runs`, in the order SQLite reports
# them: each ALTER lands after the table's last column.
ADDED_RUN_COLUMNS = {**V4_RUN_COLUMNS, **V5_RUN_COLUMNS}
ADDED_RUNS_TABLE_INFO = (*V4_RUNS_TABLE_INFO, *V5_RUNS_TABLE_INFO)
# The columns v4 and v5 add to the tables a v2 or v3 store already has.
ADDED_TABLE_INFO = {"runs": ADDED_RUNS_TABLE_INFO, "turns": V5_TURNS_TABLE_INFO}
ADDED_KEYS = {*V4_RUN_COLUMNS, *V5_ADDED_KEYS}

# The order a v2 store is built in: each table before the index over it.
# `sqlite_sequence` is left out, because SQLite creates it for the AUTOINCREMENT
# column of `turns`.
V2_BUILD_ORDER = (
    "runs",
    "turns",
    "events",
    "idempotency_keys",
    "steers",
    "usage_outbox",
    "message_keys",
    "store_scrub",
    "turns_one_active",
)

# The tables a v2 store holds rows in, so a migration can be checked to leave
# every row of every one of them alone.
V2_ROW_TABLES = (
    "runs",
    "turns",
    "events",
    "steers",
    "usage_outbox",
    "message_keys",
    "idempotency_keys",
    "store_scrub",
)

# The tables a v3 store holds rows in: v2's, plus the two the webhook sweep
# writes, so the step to v4 is read against a store with a row everywhere.
V3_ROW_TABLES = (*V2_ROW_TABLES, "webhook_cursor", "webhook_outbox")

# The tables a v4 store holds rows in: v3's, plus the one a run's artifacts go
# in, so the step to v5 is read against a store with a row everywhere.
V4_ROW_TABLES = (*V3_ROW_TABLES, "artifacts")

# The columns v1 holds for a run and for its turn, so the upgrade can be
# checked to leave every one of them alone.
V1_RUN_COLUMNS = (
    "run_id",
    "repo",
    "agent",
    "state",
    "snapshot_status",
    "resumable",
    "worktree_ready",
    "worktree",
    "base_sha",
    "revision_sha",
    "tree_sha",
    "created_at",
    "started_at",
    "finished_at",
    "worker",
)
V1_TURN_COLUMNS = (
    "turn_id",
    "run_id",
    "seq",
    "state",
    "created_at",
    "started_at",
    "finished_at",
    "prompt_length",
    "prompt_sha256",
)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
AT = "2026-01-01T00:00:00+00:00"


def _words(sql: object) -> str:
    """The DDL with its layout dropped, so only a real schema change fails."""
    return " ".join(str(sql or "").split())


def _read_schema(db_path: Path) -> tuple[int, list[tuple[str, str, str]]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()
    return version, [(str(row[0]), str(row[1]), _words(row[2])) for row in rows]


def _read_table_info(db_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Every table's columns as SQLite reports them, name, type, nullability,
    default and primary-key position included."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        names = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        ]
        return {
            name: [
                tuple(row)
                for row in conn.execute(f"PRAGMA table_info({name})").fetchall()
            ]
            for name in names
        }
    finally:
        conn.close()


def _query(db_path: Path, sql: str, *params: object) -> list[dict[str, object]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _v1_columns(db_path: Path) -> dict[str, object]:
    """Every v1 column of every run and turn, so an upgrade can be checked to
    leave each one exactly as it was."""
    runs = _query(
        db_path,
        f"SELECT {', '.join(V1_RUN_COLUMNS)} FROM runs ORDER BY run_id",
    )
    turns = _query(
        db_path,
        f"SELECT {', '.join(V1_TURN_COLUMNS)} FROM turns ORDER BY turn_id",
    )
    events = _query(
        db_path,
        "SELECT run_id, seq, turn_id, type, created_at, payload_json "
        "FROM events ORDER BY run_id, seq",
    )
    return {"runs": runs, "turns": turns, "events": events}


V1_RUNS = {
    "done": {
        "run_id": "00000000000000d1",
        "repo": "scratch",
        "agent": "codex",
        "state": "completed",
        "snapshot_status": "verified",
        "resumable": 1,
        "worktree_ready": 1,
        "base_sha": SHA_A,
        "revision_sha": SHA_B,
        "tree_sha": SHA_C,
        "turn_state": "completed",
    },
    "lost": {
        "run_id": "00000000000000f1",
        "repo": "scratch",
        "agent": "codex",
        "state": "failed",
        "snapshot_status": "failed",
        "resumable": 0,
        "worktree_ready": 1,
        "base_sha": SHA_A,
        "revision_sha": None,
        "tree_sha": None,
        "turn_state": "failed",
    },
}


def _write_v1_store(runs_env: LocalRunsEnv, *, with_scope_columns: bool = True) -> Path:
    """Build a v1 store from B8's own frozen DDL, with one completed and one
    failed run and the events each left behind.

    With `with_scope_columns` off the two turn columns B19 added to the v1 DDL
    without bumping the version are left out, which is the shape a store built
    before B19 still has on disk.
    """
    runs_env.state_dir.mkdir(mode=0o700, exist_ok=True)
    db_path = runs_env.state_dir / DATABASE
    turns_ddl = SCHEMA_V1_SQL["turns"]
    if not with_scope_columns:
        turns_ddl = turns_ddl.replace("scope_unit TEXT,", "").replace(
            "scope_invocation_id TEXT,", ""
        )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(SCHEMA_V1_SQL["runs"])
        conn.execute(turns_ddl)
        conn.execute(SCHEMA_V1_SQL["events"])
        conn.execute(SCHEMA_V1_SQL["idempotency_keys"])
        conn.execute(SCHEMA_V1_SQL["turns_one_active"])
        for run in V1_RUNS.values():
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo, agent, state, snapshot_status, resumable,
                    worktree_ready, worktree, base_sha, revision_sha, tree_sha,
                    created_at, started_at, finished_at, worker
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fixture')
                """,
                (
                    run["run_id"],
                    run["repo"],
                    run["agent"],
                    run["state"],
                    run["snapshot_status"],
                    run["resumable"],
                    run["worktree_ready"],
                    str(runs_env.local_root / "runs" / str(run["run_id"]) / "worktree"),
                    run["base_sha"],
                    run["revision_sha"],
                    run["tree_sha"],
                    AT,
                    AT,
                    AT,
                ),
            )
            cursor = conn.execute(
                """
                INSERT INTO turns (
                    run_id, seq, state, created_at, started_at, finished_at,
                    prompt_length, prompt_sha256
                ) VALUES (?, 1, ?, ?, ?, ?, 7, ?)
                """,
                (
                    run["run_id"],
                    run["turn_state"],
                    AT,
                    AT,
                    AT,
                    "d" * 64,
                ),
            )
            turn_id = int(cursor.lastrowid)
            for seq, event_type, payload in (
                (1, "run.queued", {"repo": run["repo"], "agent": run["agent"]}),
                (
                    2,
                    "run.finished",
                    {
                        "status": run["state"],
                        "snapshot_status": run["snapshot_status"],
                        **(
                            {"reason": "worker_failed"}
                            if run["state"] == "failed"
                            else {}
                        ),
                    },
                ),
            ):
                conn.execute(
                    """
                    INSERT INTO events (
                        run_id, seq, turn_id, type, created_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["run_id"],
                        seq,
                        turn_id,
                        event_type,
                        AT,
                        json.dumps(payload, separators=(",", ":")),
                    ),
                )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    db_path.chmod(0o600)
    return db_path


def _write_v2_store(runs_env: LocalRunsEnv) -> Path:
    """Build a v2 store from the frozen v2 DDL, with a row in every table a v2
    store keeps rows in, so the step to v3 can be read against real bytes.

    Each usage row is already delivered, so the daemon's own outbox flush has
    nothing to do and every row a migration test reads afterwards changed only
    if the migration changed it.
    """
    runs_env.state_dir.mkdir(mode=0o700, exist_ok=True)
    db_path = runs_env.state_dir / DATABASE
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        for name in V2_BUILD_ORDER:
            conn.execute(SCHEMA_V2_SQL[name])
        for run in V1_RUNS.values():
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo, agent, state, snapshot_status, resumable,
                    worktree_ready, worktree, base_sha, revision_sha, tree_sha,
                    created_at, started_at, finished_at, worker,
                    adapter_thread_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fixture', NULL)
                """,
                (
                    run["run_id"],
                    run["repo"],
                    run["agent"],
                    run["state"],
                    run["snapshot_status"],
                    run["resumable"],
                    run["worktree_ready"],
                    str(runs_env.local_root / "runs" / str(run["run_id"]) / "worktree"),
                    run["base_sha"],
                    run["revision_sha"],
                    run["tree_sha"],
                    AT,
                    AT,
                    AT,
                ),
            )
            cursor = conn.execute(
                """
                INSERT INTO turns (
                    run_id, seq, state, created_at, started_at, finished_at,
                    prompt_length, prompt_sha256, delivery, revision_sha,
                    tree_sha, snapshot_status
                ) VALUES (?, 1, ?, ?, ?, ?, 7, ?, 'initial', ?, ?, ?)
                """,
                (
                    run["run_id"],
                    run["turn_state"],
                    AT,
                    AT,
                    AT,
                    "d" * 64,
                    run["revision_sha"],
                    run["tree_sha"],
                    run["snapshot_status"],
                ),
            )
            turn_id = int(cursor.lastrowid)
            for seq, event_type, payload in (
                (1, "run.queued", {"repo": run["repo"], "agent": run["agent"]}),
                (2, "run.finished", {"status": run["state"]}),
            ):
                conn.execute(
                    """
                    INSERT INTO events (
                        run_id, seq, turn_id, type, created_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["run_id"],
                        seq,
                        turn_id,
                        event_type,
                        AT,
                        json.dumps(payload, separators=(",", ":")),
                    ),
                )
            conn.execute(
                """
                INSERT INTO steers (
                    run_id, seq, turn_id, state, prompt_length, prompt_sha256,
                    created_at, settled_at
                ) VALUES (?, 1, ?, 'delivered', 5, ?, ?, ?)
                """,
                (run["run_id"], turn_id, "e" * 64, AT, AT),
            )
            conn.execute(
                """
                INSERT INTO usage_outbox (
                    event_id, run_id, turn_id, agent, model, timestamp,
                    observed_at, input, output, cache_read, cache_write, state,
                    delivered_at
                ) VALUES (
                    ?, ?, ?, 'codex', 'synthetic', ?, ?, 1, 2, 3, 4,
                    'delivered', ?
                )
                """,
                (f"usage-{run['run_id']}", run["run_id"], turn_id, AT, AT, AT),
            )
            conn.execute(
                """
                INSERT INTO message_keys (
                    actor, run_id, key, request_sha256, action, target_seq,
                    created_at
                ) VALUES ('local-cli', ?, 'synthetic-key', ?, 'message', 1, ?)
                """,
                (run["run_id"], "f" * 64, AT),
            )
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    actor, repo, key, request_sha256, run_id, created_at
                ) VALUES ('local-cli', ?, ?, ?, ?, ?)
                """,
                (
                    run["repo"],
                    f"key-{run['run_id']}",
                    "a" * 64,
                    run["run_id"],
                    AT,
                ),
            )
        conn.execute("INSERT INTO store_scrub (id, pending) VALUES (1, 0)")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()
    db_path.chmod(0o600)
    return db_path


def _write_v3_store(runs_env: LocalRunsEnv) -> Path:
    """Build a v3 store: the v2 one, plus v3's own two webhook tables from the
    frozen v3 DDL and a row in each, so the step to v4 is read against a store
    that holds a row in every table its version keeps rows in."""
    db_path = _write_v2_store(runs_env)
    run_id = str(V1_RUNS["done"]["run_id"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(SCHEMA_V3_SQL["webhook_cursor"])
        conn.execute(SCHEMA_V3_SQL["webhook_outbox"])
        conn.execute(
            "INSERT INTO webhook_cursor (run_id, last_seq) VALUES (?, 2)", (run_id,)
        )
        conn.execute(
            """
            INSERT INTO webhook_outbox (
                delivery, run_id, seq, type, state, created_at, delivered_at
            ) VALUES ('v3-delivery', ?, 2, 'run.finished', 'delivered', ?, ?)
            """,
            (run_id, AT, AT),
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    finally:
        conn.close()
    return db_path


def _write_v4_store(runs_env: LocalRunsEnv) -> Path:
    """Build a v4 store: the v3 one, plus v4's own column set and its
    `artifacts` table from the frozen v4 DDL, with one artifact row that was
    still recording and one that had settled. The step to v5 is then read
    against a store that holds a row in every table its version keeps rows in,
    and against the pair of artifact rows it has to tell apart.

    It also holds the two failures a version without `worker_held` settled
    with a process of the run possibly still alive, which is the state v5's
    other column exists to record.
    """
    db_path = _write_v3_store(runs_env)
    run_id = str(V1_RUNS["done"]["run_id"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        for column, definition in (
            ("gui", "INTEGER NOT NULL DEFAULT 0"),
            ("display", "INTEGER"),
            ("display_generation", "TEXT"),
        ):
            conn.execute(f"ALTER TABLE runs ADD COLUMN {column} {definition}")
        conn.execute(SCHEMA_V4_SQL["artifacts"])
        for state, name in (("recording", "running.mp4"), ("failed", "settled.mp4")):
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, run_id, kind, name, media_type, state, unit,
                    created_at
                ) VALUES (?, ?, 'recording', ?, 'video/mp4', ?, ?, ?)
                """,
                (state[:4] * 8, run_id, name, state, f"romper-run-record-{state}", AT),
            )
        for reason, unproved_id in V4_UNPROVED_RUNS.items():
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, repo, agent, state, snapshot_status, resumable,
                    worktree_ready, worktree, base_sha, revision_sha, tree_sha,
                    created_at, started_at, finished_at, worker,
                    adapter_thread_id
                ) VALUES (?, 'scratch', 'codex', 'failed', 'failed', 0, 1, ?,
                          ?, NULL, NULL, ?, ?, ?, 'fixture', NULL)
                """,
                (
                    unproved_id,
                    str(runs_env.local_root / "runs" / unproved_id / "worktree"),
                    SHA_A,
                    AT,
                    AT,
                    AT,
                ),
            )
            cursor = conn.execute(
                """
                INSERT INTO turns (
                    run_id, seq, state, created_at, started_at, finished_at,
                    prompt_length, prompt_sha256, delivery, revision_sha,
                    tree_sha, snapshot_status
                ) VALUES (?, 1, 'failed', ?, ?, ?, 7, ?, 'initial', NULL, NULL,
                          'failed')
                """,
                (unproved_id, AT, AT, AT, "d" * 64),
            )
            turn_id = int(cursor.lastrowid)
            for seq, event_type, payload in (
                (1, "run.queued", {"repo": "scratch", "agent": "codex"}),
                (2, "run.started", {"turn_seq": 1}),
                (
                    3,
                    "run.finished",
                    {
                        "status": "failed",
                        "snapshot_status": "failed",
                        "reason": reason,
                    },
                ),
            ):
                conn.execute(
                    """
                    INSERT INTO events (
                        run_id, seq, turn_id, type, created_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        unproved_id,
                        seq,
                        turn_id,
                        event_type,
                        AT,
                        json.dumps(payload, separators=(",", ":")),
                    ),
                )
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
    finally:
        conn.close()
    return db_path


def _rows_of(
    db_path: Path, tables: tuple[str, ...]
) -> dict[str, list[dict[str, object]]]:
    return {table: _query(db_path, f"SELECT * FROM {table}") for table in tables}


def _all_rows(db_path: Path) -> dict[str, list[dict[str, object]]]:
    """Every row of every table a v2 store keeps rows in."""
    return _rows_of(db_path, V2_ROW_TABLES)


def _shown(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    result = runs_env.run_cli(
        "run", "show", run_id, "--local-root", str(runs_env.local_root), "--json"
    )
    assert result.returncode == 0, _cli_output(result)
    return json.loads(result.stdout)


def _second_root(tmp_path: Path) -> LocalRunsEnv:
    """A second local root, so a fresh store and an upgraded one can be read
    side by side in one test."""
    local_root = (tmp_path / "second-root").resolve()
    local_root.mkdir(mode=0o700)
    local_root.chmod(0o700)
    scratch_repo = local_root / "repos" / "scratch"
    base_sha = _seed_scratch_repo(scratch_repo, ceiling=local_root)
    config_path = _write_runs_config(
        local_root / "romper.toml", {"scratch": scratch_repo}
    )
    return LocalRunsEnv(
        local_root=local_root,
        config_path=config_path,
        scratch_repo=scratch_repo,
        base_sha=base_sha,
    )


def test_daemon_upgrades_v1_store_in_place(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A v1 store on disk becomes v2 in place: every v1 column keeps its
    value, each run's single turn gains the snapshot the run row held, and
    `show` reports the turn and the revision it can be read from."""
    runs_env = unserved_runs_env
    db_path = _write_v1_store(runs_env)
    before = _v1_columns(db_path)

    daemon = run_daemon(runs_env.local_root, runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()

    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    assert _v1_columns(db_path) == before
    assert _query(db_path, "PRAGMA foreign_key_check") == []
    assert _query(db_path, "SELECT pending FROM store_scrub") == [{"pending": 0}]

    done = V1_RUNS["done"]
    shown = _shown(runs_env, str(done["run_id"]))
    assert shown["turns"] == [
        {
            "seq": 1,
            "state": "completed",
            "delivery": "initial",
            "reason": None,
            "prompt": {"length": 7, "sha256": "d" * 64},
            "revision_sha": SHA_B,
            "tree_sha": SHA_C,
            "snapshot_status": "verified",
            "created_at": AT,
            "started_at": AT,
            "finished_at": AT,
            "usage": None,
            "steers": [],
        }
    ], shown
    assert shown["last_verified_revision"] == {
        "turn_seq": 1,
        "revision_sha": SHA_B,
        "tree_sha": SHA_C,
    }, shown

    lost = _shown(runs_env, str(V1_RUNS["lost"]["run_id"]))
    assert [turn["snapshot_status"] for turn in lost["turns"]] == ["failed"], lost
    assert [turn["revision_sha"] for turn in lost["turns"]] == [None], lost
    assert [turn["state"] for turn in lost["turns"]] == ["failed"], lost
    assert lost["last_verified_revision"] is None, lost


def test_daemon_upgrades_a_v1_store_that_predates_the_scope_columns(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """B19 added two turn columns to the v1 DDL without bumping the version,
    so a store built before it sits at version 1 without them. The upgrade
    adds every column the v2 shape needs that the store lacks, so one path
    brings both shapes to the same v2 store."""
    runs_env = unserved_runs_env
    db_path = _write_v1_store(runs_env, with_scope_columns=False)
    columns_before = {str(column[1]) for column in _read_table_info(db_path)["turns"]}
    assert "scope_unit" not in columns_before, columns_before

    daemon = run_daemon(runs_env.local_root, runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()

    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    columns = {str(column[1]) for column in _read_table_info(db_path)["turns"]}
    assert {"scope_unit", "scope_invocation_id", "delivery", "prompt"} <= columns
    run_id = str(V1_RUNS["done"]["run_id"])
    assert [turn["seq"] for turn in _shown(runs_env, run_id)["turns"]] == [1]


def test_daemon_builds_a_fresh_store_at_v5(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """One path builds a store and upgrades a v1 one, so the two are the same
    store down to every column SQLite reports."""
    fresh = unserved_runs_env
    assert not fresh.state_dir.exists()
    fresh_daemon = run_daemon(fresh.local_root, fresh.config_path)
    assert fresh_daemon.notify == "READY=1", fresh_daemon.output()

    upgraded_env = _second_root(tmp_path)
    upgraded_db = _write_v1_store(upgraded_env)
    upgraded_daemon = run_daemon(upgraded_env.local_root, upgraded_env.config_path)
    assert upgraded_daemon.notify == "READY=1", upgraded_daemon.output()

    fresh_db = fresh.state_dir / DATABASE
    fresh_version, fresh_objects = _read_schema(fresh_db)
    upgraded_version, upgraded_objects = _read_schema(upgraded_db)
    assert (fresh_version, upgraded_version) == (SCHEMA_VERSION, SCHEMA_VERSION)
    assert fresh_objects == upgraded_objects
    assert _read_table_info(fresh_db) == _read_table_info(upgraded_db)


def test_schema_v5_is_frozen(runs_env: LocalRunsEnv) -> None:
    """Changing the DDL must change the version too."""
    run_id = _start_background_run(runs_env, "SYNTHETIC-SCHEMA-FREEZE")
    completed = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert completed["state"] == "completed", completed

    version, objects = _read_schema(runs_env.state_dir / DATABASE)
    assert version == SCHEMA_VERSION
    assert [(kind, name) for kind, name, _ in objects] == list(SCHEMA_V5_OBJECTS)
    assert {name: sql for _, name, sql in objects} == {
        name: _words(SCHEMA_V5_SQL.get(name)) for _, name in SCHEMA_V5_OBJECTS
    }


def test_cli_never_creates_the_store(unserved_runs_env: LocalRunsEnv) -> None:
    """Only the daemon builds the store, so a command on a root that has none
    refuses and leaves the root exactly as it was."""
    runs_env = unserved_runs_env
    assert not runs_env.state_dir.exists()

    listed = runs_env.run_cli(
        "run", "list", "--local-root", str(runs_env.local_root), "--json"
    )
    assert listed.returncode == 1, _cli_output(listed)
    assert json.loads(listed.stdout)["error"] == "store_unavailable", listed.stdout
    assert not runs_env.state_dir.exists()

    # A writer gets no further than a reader. The daemon lock is held here, so
    # create passes its daemon probe and reaches the store it may not build.
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(
            "run",
            "create",
            "--repo",
            "scratch",
            "--agent",
            "codex",
            "--prompt",
            "SYNTHETIC-NO-STORE",
            "--config",
            str(runs_env.config_path),
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
    assert created.returncode == 1, _cli_output(created)
    assert json.loads(created.stdout)["error"] == "store_unavailable", created.stdout
    assert not (runs_env.state_dir / DATABASE).exists()


def test_interrupted_upgrade_leaves_v1_and_retries(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The upgrade is one transaction: a daemon killed inside it leaves a v1
    store with the same rows, and the next start upgrades it."""
    runs_env = unserved_runs_env
    db_path = _write_v1_store(runs_env)
    before = _v1_columns(db_path)
    before_tables = _read_table_info(db_path)
    observer = tmp_path / "migration.jsonl"

    killed = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("kill_in_migration", observer),
        expect_ready=False,
    )
    assert killed.proc.wait(timeout=30) != 0, killed.output()
    _wait_for_observer_line(observer, {"fault": "kill_in_migration"})
    assert _read_schema(db_path)[0] == 1
    assert _v1_columns(db_path) == before
    # Every statement of the upgrade is rolled back together, so no table and
    # no column of version 2 is left behind either.
    assert _read_table_info(db_path) == before_tables

    retried = run_daemon(runs_env.local_root, runs_env.config_path)
    assert retried.notify == "READY=1", retried.output()
    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    assert _v1_columns(db_path) == before


def test_every_command_refuses_a_v1_store(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """While a daemon holds the lock and has not migrated yet, every command
    refuses the store it cannot read and changes none of its bytes."""
    runs_env = unserved_runs_env
    db_path = _write_v1_store(runs_env)
    before = db_path.read_bytes()
    observer = tmp_path / "hold.jsonl"
    release = tmp_path / "release-migration"

    held = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("hold_before_migrate", observer, release),
        expect_ready=False,
    )
    run_id = str(V1_RUNS["done"]["run_id"])
    try:
        _wait_for_observer_line(observer, {"fault": "hold_before_migrate"})
        commands = (
            ("show", run_id),
            ("list",),
            ("events", run_id),
            ("diff", run_id),
            (
                "create",
                "--repo",
                "scratch",
                "--agent",
                "codex",
                "--prompt",
                "SYNTHETIC-V1-GATE",
                "--config",
                str(runs_env.config_path),
            ),
            ("stop", run_id),
        )
        for command in commands:
            refused = runs_env.run_cli(
                "run", *command, "--local-root", str(runs_env.local_root), "--json"
            )
            assert refused.returncode == 1, (command, _cli_output(refused))
            assert json.loads(refused.stdout)["error"] == "store_unavailable", (
                command,
                refused.stdout,
            )
        assert db_path.read_bytes() == before
    finally:
        release.write_text("go\n", encoding="utf-8")

    held.wait_for_notify("READY=1")
    assert _read_schema(db_path)[0] == SCHEMA_VERSION


def test_daemon_migrates_a_v2_store_to_v5_once(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A v2 store becomes v5 in place: v3's two webhook tables arrive empty,
    v4's three display columns and v5's held-worker column arrive empty on
    every run, and every value the store already held stays exactly as it was.
    A second start migrates nothing again, so a row written between the two
    survives."""
    runs_env = unserved_runs_env
    db_path = _write_v2_store(runs_env)
    before = _all_rows(db_path)
    tables_before = _read_table_info(db_path)

    first = run_daemon(runs_env.local_root, runs_env.config_path)
    assert first.notify == "READY=1", first.output()

    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    after = _all_rows(db_path)
    assert {
        table: [
            {key: value for key, value in row.items() if key not in ADDED_KEYS}
            for row in rows
        ]
        for table, rows in after.items()
    } == before
    assert all(
        {key: row[key] for key in ADDED_RUN_COLUMNS} == ADDED_RUN_COLUMNS
        for row in after["runs"]
    )
    assert _query(db_path, "PRAGMA foreign_key_check") == []
    assert _query(db_path, "SELECT * FROM webhook_outbox") == []
    assert _query(db_path, "SELECT * FROM webhook_cursor") == []
    assert _query(db_path, "SELECT * FROM artifacts") == []
    # The migration adds v3's two tables, v4's own table and the columns v4 and
    # v5 add to `runs` and `turns`, and changes no other column of any v2 table.
    after_tables = _read_table_info(db_path)
    assert {
        name: columns
        for name, columns in after_tables.items()
        if name in tables_before and name not in ADDED_TABLE_INFO
    } == {
        name: columns
        for name, columns in tables_before.items()
        if name not in ADDED_TABLE_INFO
    }
    for name, added in ADDED_TABLE_INFO.items():
        kept = len(tables_before[name])
        assert after_tables[name][:kept] == tables_before[name]
        assert tuple(column[1:] for column in after_tables[name][kept:]) == added
    assert set(after_tables) - set(tables_before) == {
        "artifacts",
        "webhook_cursor",
        "webhook_outbox",
    }

    assert first.stop() == 0, first.output()
    run_id = str(V1_RUNS["done"]["run_id"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO webhook_outbox (
                delivery, run_id, seq, type, state, created_at
            ) VALUES ('synthetic-delivery', ?, 2, 'run.finished', 'pending', ?)
            """,
            (run_id, AT),
        )
        conn.execute(
            "INSERT INTO webhook_cursor (run_id, last_seq) VALUES (?, 2)", (run_id,)
        )
        conn.commit()
    finally:
        conn.close()

    second = run_daemon(runs_env.local_root, runs_env.config_path)
    assert second.notify == "READY=1", second.output()
    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    assert [
        row["delivery"] for row in _query(db_path, "SELECT * FROM webhook_outbox")
    ] == ["synthetic-delivery"]
    assert _query(db_path, "SELECT * FROM webhook_cursor") == [
        {"run_id": run_id, "last_seq": 2}
    ]


def test_cli_refuses_a_v2_store_without_changing_bytes(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """While a daemon holds the lock and has not migrated yet, every command
    refuses a v2 store and leaves its bytes and its timestamps alone."""
    runs_env = unserved_runs_env
    db_path = _write_v2_store(runs_env)
    before = db_path.read_bytes()
    before_stat = db_path.lstat()
    observer = tmp_path / "hold-v2.jsonl"
    release = tmp_path / "release-v2-migration"

    held = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("hold_before_migrate", observer, release),
        expect_ready=False,
    )
    run_id = str(V1_RUNS["done"]["run_id"])
    try:
        _wait_for_observer_line(observer, {"fault": "hold_before_migrate"})
        commands = (
            ("show", run_id),
            ("list",),
            ("events", run_id),
            ("diff", run_id),
            (
                "create",
                "--repo",
                "scratch",
                "--agent",
                "codex",
                "--prompt",
                "SYNTHETIC-V2-GATE",
                "--config",
                str(runs_env.config_path),
            ),
            ("stop", run_id),
            ("message", run_id, "--prompt", "SYNTHETIC-V2-GATE-TURN"),
        )
        for command in commands:
            refused = runs_env.run_cli(
                "run", *command, "--local-root", str(runs_env.local_root), "--json"
            )
            assert refused.returncode == 1, (command, _cli_output(refused))
            assert json.loads(refused.stdout)["error"] == "store_unavailable", (
                command,
                refused.stdout,
            )
        assert db_path.read_bytes() == before
        after_stat = db_path.lstat()
        assert (after_stat.st_size, after_stat.st_mtime_ns) == (
            before_stat.st_size,
            before_stat.st_mtime_ns,
        )
    finally:
        release.write_text("go\n", encoding="utf-8")

    held.wait_for_notify("READY=1")
    assert _read_schema(db_path)[0] == SCHEMA_VERSION


def test_daemon_migrates_a_v3_store_to_v5_once(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A v3 store becomes v5 in place: the `artifacts` table arrives empty,
    the three display columns and the held-worker column arrive empty on every
    run, and every value the store already held stays exactly as it was. A
    second start migrates nothing again, so an artifact row written between the
    two survives."""
    runs_env = unserved_runs_env
    db_path = _write_v3_store(runs_env)
    assert _read_schema(db_path)[0] == 3
    before = _rows_of(db_path, V3_ROW_TABLES)
    tables_before = _read_table_info(db_path)

    first = run_daemon(runs_env.local_root, runs_env.config_path)
    assert first.notify == "READY=1", first.output()

    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    after = _rows_of(db_path, V3_ROW_TABLES)
    assert {
        table: [
            {key: value for key, value in row.items() if key not in ADDED_KEYS}
            for row in rows
        ]
        for table, rows in after.items()
    } == before
    assert all(
        {key: row[key] for key in ADDED_RUN_COLUMNS} == ADDED_RUN_COLUMNS
        for row in after["runs"]
    )
    assert _query(db_path, "PRAGMA foreign_key_check") == []
    assert _query(db_path, "SELECT * FROM artifacts") == []

    # The migration adds one table and the columns v4 and v5 add to `runs` and
    # `turns`, and changes no other column of any v3 table.
    after_tables = _read_table_info(db_path)
    assert {
        name: columns
        for name, columns in after_tables.items()
        if name in tables_before and name not in ADDED_TABLE_INFO
    } == {
        name: columns
        for name, columns in tables_before.items()
        if name not in ADDED_TABLE_INFO
    }
    for name, added in ADDED_TABLE_INFO.items():
        kept = len(tables_before[name])
        assert after_tables[name][:kept] == tables_before[name]
        assert tuple(column[1:] for column in after_tables[name][kept:]) == added
    assert set(after_tables) - set(tables_before) == {"artifacts"}

    assert first.stop() == 0, first.output()
    run_id = str(V1_RUNS["done"]["run_id"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO artifacts (
                artifact_id, run_id, kind, name, media_type, state, created_at
            ) VALUES (?, ?, 'recording', 'synthetic.mp4', 'video/mp4', 'failed', ?)
            """,
            ("a" * 32, run_id, AT),
        )
        conn.commit()
    finally:
        conn.close()

    second = run_daemon(runs_env.local_root, runs_env.config_path)
    assert second.notify == "READY=1", second.output()
    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    assert [
        row["artifact_id"] for row in _query(db_path, "SELECT * FROM artifacts")
    ] == ["a" * 32]


def test_daemon_migrates_a_v4_store_to_v5_once(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A v4 store becomes v5 in place. By the time the daemon is ready no run
    holds a slot: every worker of this store is long gone, so the rows the
    upgrade marked are released again by the pass that proves it, and the test
    below holds the case where one of those workers is still alive. Every
    artifact row gains the claim on its recorder's stop, held by the row that
    was still recording and dropped by the row that had settled, which is where
    v4's own recovery looked. Every value the store already held stays exactly
    as it was, but for the recording its settled run left unfinished, which the
    same start fails (3E-V-3), and a second start migrates nothing again."""
    runs_env = unserved_runs_env
    db_path = _write_v4_store(runs_env)
    assert _read_schema(db_path)[0] == 4
    before = _rows_of(db_path, V4_ROW_TABLES)
    tables_before = _read_table_info(db_path)

    first = run_daemon(runs_env.local_root, runs_env.config_path)
    assert first.notify == "READY=1", first.output()

    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    after = _rows_of(db_path, V4_ROW_TABLES)
    [outlived] = [row for row in before["artifacts"] if row["state"] == "recording"]
    [failed] = [
        row
        for row in after["artifacts"]
        if row["artifact_id"] == outlived["artifact_id"]
    ]
    assert failed["finished_at"] is not None
    outlived.update(
        state="failed", reason="daemon_restarted", finished_at=failed["finished_at"]
    )
    assert {
        table: [
            {key: value for key, value in row.items() if key not in V5_ADDED_KEYS}
            for row in rows
        ]
        for table, rows in after.items()
    } == before
    assert all(
        {key: row[key] for key in V5_RUN_COLUMNS} == V5_RUN_COLUMNS
        for row in after["runs"]
    )
    assert {str(row["name"]): row["recorder"] for row in after["artifacts"]} == (
        V5_ARTIFACT_CLAIMS
    )
    assert _query(db_path, "PRAGMA foreign_key_check") == []

    # The step adds one column to each of these tables, and touches nothing
    # else.
    added = {
        "runs": V5_RUNS_TABLE_INFO,
        "turns": V5_TURNS_TABLE_INFO,
        "artifacts": V5_ARTIFACTS_TABLE_INFO,
    }
    assert all(row["claimed_at"] is None for row in after["turns"])
    after_tables = _read_table_info(db_path)
    assert set(after_tables) == set(tables_before)
    assert {
        name: columns for name, columns in after_tables.items() if name not in added
    } == {name: columns for name, columns in tables_before.items() if name not in added}
    for name, columns in added.items():
        kept = tables_before[name]
        assert after_tables[name][: len(kept)] == kept
        assert tuple(column[1:] for column in after_tables[name][len(kept) :]) == (
            columns
        )

    assert first.stop() == 0, first.output()
    second = run_daemon(runs_env.local_root, runs_env.config_path)
    assert second.notify == "READY=1", second.output()
    assert _read_schema(db_path)[0] == SCHEMA_VERSION
    assert _rows_of(db_path, V4_ROW_TABLES) == after


def _held_run_ids(db_path: Path) -> list[str]:
    return [
        str(row["run_id"])
        for row in _query(
            db_path, "SELECT run_id FROM runs WHERE worker_held = 1 ORDER BY run_id"
        )
    ]


def test_an_upgrade_keeps_the_slot_of_a_v4_run_whose_worker_outlived_it(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that outlived the version that settled its run is counted
    again after the upgrade.

    v4 recorded nothing for a run it failed closed without proving its worker
    gone: the row went terminal, which the scheduler stops counting at once,
    and no later pass revisits a terminal run, so the upgrade is the only
    place left to mark it. Both runs here still hold their worker lock when
    the daemon migrates, so its release pass can prove neither worker gone and
    both keep their agent's slot. Dropping the lock is what frees them, which
    is the same pass a v5 settle relies on.

    The run this store failed with a worker that did exit holds its lock too,
    so an upgrade that marked every settled run would keep a slot of its own
    that nothing could ever free.
    """
    runs_env = unserved_runs_env
    db_path = _write_v4_store(runs_env)
    assert _read_schema(db_path)[0] == 4
    layout = RunsLayout.local(runs_env.local_root)
    proved_id = str(V1_RUNS["lost"]["run_id"])
    locks: list[int] = []
    try:
        for run_id in (*V4_UNPROVED_RUNS.values(), proved_id):
            run_dir_fd = layout.open_run_dir(run_id, create=True)
            try:
                locks.append(driver.take_worker_lock(layout, run_dir_fd))
            finally:
                os.close(run_dir_fd)

        first = run_daemon(runs_env.local_root, runs_env.config_path)
        assert first.notify == "READY=1", first.output()
        assert _read_schema(db_path)[0] == SCHEMA_VERSION
        # Exactly the two unproved failures, and neither of the runs this
        # store settled with nothing left of them.
        assert _held_run_ids(db_path) == sorted(V4_UNPROVED_RUNS.values())

        while locks:
            os.close(locks.pop())
        deadline = time.monotonic() + 30
        while _held_run_ids(db_path) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _held_run_ids(db_path) == [], first.output()
        assert first.stop() == 0, first.output()
    finally:
        for lock_fd in locks:
            os.close(lock_fd)
        layout.close()


def test_cli_refuses_a_v3_store_without_changing_bytes(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """While a daemon holds the lock and has not migrated yet, every command
    refuses a v3 store and leaves its bytes and its timestamps alone."""
    runs_env = unserved_runs_env
    db_path = _write_v3_store(runs_env)
    before = db_path.read_bytes()
    before_stat = db_path.lstat()
    observer = tmp_path / "hold-v3.jsonl"
    release = tmp_path / "release-v3-migration"

    held = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("hold_before_migrate", observer, release),
        expect_ready=False,
    )
    run_id = str(V1_RUNS["done"]["run_id"])
    try:
        _wait_for_observer_line(observer, {"fault": "hold_before_migrate"})
        commands = (
            ("show", run_id),
            ("list",),
            ("events", run_id),
            ("diff", run_id),
            ("artifacts", run_id),
            (
                "create",
                "--repo",
                "scratch",
                "--agent",
                "codex",
                "--prompt",
                "SYNTHETIC-V3-GATE",
                "--config",
                str(runs_env.config_path),
            ),
            ("stop", run_id),
            ("message", run_id, "--prompt", "SYNTHETIC-V3-GATE-TURN"),
        )
        for command in commands:
            refused = runs_env.run_cli(
                "run", *command, "--local-root", str(runs_env.local_root), "--json"
            )
            assert refused.returncode == 1, (command, _cli_output(refused))
            assert json.loads(refused.stdout)["error"] == "store_unavailable", (
                command,
                refused.stdout,
            )
        assert db_path.read_bytes() == before
        after_stat = db_path.lstat()
        assert (after_stat.st_size, after_stat.st_mtime_ns) == (
            before_stat.st_size,
            before_stat.st_mtime_ns,
        )
    finally:
        release.write_text("go\n", encoding="utf-8")

    held.wait_for_notify("READY=1")
    assert _read_schema(db_path)[0] == SCHEMA_VERSION


def test_fresh_store_is_built_at_v5_in_one_transaction(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A fresh store is built and brought to v5 inside one transaction: a
    daemon killed before that transaction commits leaves no schema at all, and
    the next start builds the whole thing."""
    runs_env = unserved_runs_env
    assert not runs_env.state_dir.exists()
    observer = tmp_path / "fresh-migration.jsonl"

    killed = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("kill_in_migration", observer),
        expect_ready=False,
    )
    assert killed.proc.wait(timeout=30) != 0, killed.output()
    _wait_for_observer_line(observer, {"fault": "kill_in_migration"})

    db_path = runs_env.state_dir / DATABASE
    version, objects = _read_schema(db_path)
    assert version == 0, (version, objects)
    assert [name for _, name, _ in objects] == [], objects

    retried = run_daemon(runs_env.local_root, runs_env.config_path)
    assert retried.notify == "READY=1", retried.output()
    version, objects = _read_schema(db_path)
    assert version == SCHEMA_VERSION
    assert [(kind, name) for kind, name, _ in objects] == list(SCHEMA_V5_OBJECTS)
