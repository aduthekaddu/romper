"""The v1 runs schema is frozen: changing the DDL must change the version too."""

import sqlite3
from pathlib import Path

from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _start_background_run,
    _wait_for_run_state,
)

pytest_plugins = ["test_runs_core_e2e"]

SCHEMA_VERSION = 1

# Every object `sqlite_master` holds after one run, in (type, name) order.
SCHEMA_V1_OBJECTS = (
    ("index", "sqlite_autoindex_events_1"),
    ("index", "sqlite_autoindex_idempotency_keys_1"),
    ("index", "sqlite_autoindex_idempotency_keys_2"),
    ("index", "sqlite_autoindex_runs_1"),
    ("index", "sqlite_autoindex_turns_1"),
    ("index", "turns_one_active"),
    ("table", "events"),
    ("table", "idempotency_keys"),
    ("table", "runs"),
    ("table", "sqlite_sequence"),
    ("table", "turns"),
)

# The DDL of each object SQLite records SQL for. An automatic index has none.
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
    "sqlite_sequence": "CREATE TABLE sqlite_sequence(name,seq)",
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


def test_schema_v1_is_frozen(runs_env: LocalRunsEnv) -> None:
    run_id = _start_background_run(runs_env, "SYNTHETIC-SCHEMA-FREEZE")
    completed = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert completed["state"] == "completed", completed

    version, objects = _read_schema(runs_env.state_dir / "runs.sqlite3")
    assert version == SCHEMA_VERSION
    assert [(kind, name) for kind, name, _ in objects] == list(SCHEMA_V1_OBJECTS)
    assert {name: sql for _, name, sql in objects} == {
        name: _words(SCHEMA_V1_SQL.get(name)) for _, name in SCHEMA_V1_OBJECTS
    }
