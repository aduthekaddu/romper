"""What a turn cost reaches the usage ledger once, through the run's outbox.

The worker reports its running token totals; romper accepts an advance only
while the totals grow, keeps this turn's share on the turn row, and queues one
outbox row when the turn settles. Delivery sends that row to the ledger and
marks it delivered, so a crash in between resends the same bytes and the
ledger answers that nothing changed. Counts romper cannot trust, and a fixture
worker on a host, are skipped and never retried.
"""

import json
import os
import pwd
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _fault_launcher,
    _observer_lines,
    _read_events_for_run,
    _start_background_run,
    _wait_for_observer_line,
    _wait_for_run_state,
)
from test_runs_queue_e2e import (
    RUNNING,
    _gated_run,
    _queue,
    _release_turn,
    _run_id_args,
    _seed_gate,
    _start,
    _turn_states,
)
from test_runs_resume_e2e import _resume, _shown
from test_runs_worker_bounds_e2e import _RawFixture, _seed_marker

from romper.runs import RunsConfig
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.transitions import TurnOutcome
from romper.usage.model import MAX_COUNT, identity
from romper.usage.store import Ledger

pytest_plugins = ["test_runs_core_e2e"]

P1 = "SYNTHETIC-USAGE-FIRST-PROMPT"
P2 = "SYNTHETIC-USAGE-SECOND-PROMPT"
USAGE_MARKER = "fixture-usage.json"
USAGE_REPORT = "fixture-usage-report.json"
THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
USAGE_METHOD = "thread/tokenUsage/updated"
# A model name the marker names, to tell it from the fixture's default.
NAMED_MODEL = "fixture-usage-model"
FIXTURE_MODEL = "fixture"
# The machine every row of this host carries in the ledger.
MACHINE = "host"
WAIT_SECONDS = 60.0
# The first wait of the delivery backoff, which the retry test outwaits.
BACKOFF_FIRST_SECONDS = 5.0
# What the driver stores for one turn once the fault driver has scaled the
# per-turn event cap down.
SCALED_TURN_EVENT_CAP = 200
# More advances than that cap, so the stored events cannot hold them all.
CAPPED_ADVANCES = 300
RUN_USER = pwd.getpwuid(os.getuid()).pw_name
HOST_RUNS_PARTS = ("var", "lib", "romper", "runs")


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _usage_worktree(tmp_path: Path, marker: dict[str, object]) -> tuple[Path, Path]:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / USAGE_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    return worktree, home


def _breakdown(
    *, input: int, output: int = 0, cached: int = 0, cache_write: int = 0
) -> dict[str, object]:
    """One `TokenUsageBreakdown` as the pinned protocol shapes it. `input`
    holds the cached and written parts too, as Codex's own counters do."""
    return {
        "inputTokens": input,
        "outputTokens": output,
        "cachedInputTokens": cached,
        "cacheWriteInputTokens": cache_write,
        "reasoningOutputTokens": 0,
        "totalTokens": input + output,
    }


def _open_usage_thread(fixture: _RawFixture) -> dict[str, object]:
    """Hand-drive the handshake and return the thread reply, which carries the
    model every count of the turn is recorded under."""
    fixture.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "t", "version": "0"}},
        }
    )
    fixture.until({"id": 1})
    fixture.send({"jsonrpc": "2.0", "method": "initialized"})
    fixture.send({"jsonrpc": "2.0", "id": 2, "method": "thread/start", "params": {}})
    opened = fixture.until({"id": 2})
    result = opened["result"]
    assert isinstance(result, dict), opened
    return result


def _usage_frames(fixture: _RawFixture) -> list[dict[str, object]]:
    """Every usage notification the worker sends in one turn."""
    frames = []
    while True:
        frame = fixture.frame()
        if frame.get("method") == "turn/completed":
            return frames
        if frame.get("method") == USAGE_METHOD:
            params = frame.get("params")
            assert isinstance(params, dict), frame
            frames.append(params)


def test_fixture_usage_emits_the_steps_it_names(tmp_path: Path) -> None:
    """The fixture's usage mode: one notification per step, the model the
    marker names, a repeat that sends the same totals again, a step sent as
    many times as it asks, a total the marker overrides, and a report of what
    it sent."""
    worktree, home = _usage_worktree(
        tmp_path,
        {
            "model": NAMED_MODEL,
            "steps": [
                {"last": {"input": 170, "output": 20, "cached": 40, "cache_write": 10}},
                {"last": {"input": 5, "output": 1}, "repeat": True},
                {"last": {"input": 2}, "count": 3},
                {"last": {"input": 1}, "total": {"input": 4}},
            ],
        },
    )
    fixture = _RawFixture(worktree, home, tmp_path / "stderr.log")
    try:
        opened = _open_usage_thread(fixture)
        assert opened["model"] == NAMED_MODEL, opened
        fixture.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": THREAD_ID,
                    "input": [{"type": "text", "text": f"sha256:{P1}"}],
                },
            }
        )
        fixture.until({"method": "turn/started"})
        frames = _usage_frames(fixture)
    finally:
        fixture.close()

    assert [params["threadId"] for params in frames] == [THREAD_ID] * 7, frames
    assert [params["turnId"] for params in frames] == [TURN_ID] * 7, frames
    usage = [params["tokenUsage"] for params in frames]
    assert [entry["last"] for entry in usage] == [
        _breakdown(input=170, output=20, cached=40, cache_write=10),
        _breakdown(input=5, output=1),
        _breakdown(input=5, output=1),
        _breakdown(input=2),
        _breakdown(input=2),
        _breakdown(input=2),
        _breakdown(input=1),
    ], usage
    assert [entry["total"] for entry in usage] == [
        _breakdown(input=170, output=20, cached=40, cache_write=10),
        _breakdown(input=175, output=21, cached=40, cache_write=10),
        _breakdown(input=175, output=21, cached=40, cache_write=10),
        _breakdown(input=177, output=21, cached=40, cache_write=10),
        _breakdown(input=179, output=21, cached=40, cache_write=10),
        _breakdown(input=181, output=21, cached=40, cache_write=10),
        _breakdown(input=4),
    ], usage
    assert json.loads((worktree / USAGE_REPORT).read_text("utf-8")) == {
        "frames": 7,
        "total": {"input": 4, "output": 0, "cached": 0, "cache_write": 0},
    }


def _seed_usage(runs_env: LocalRunsEnv, **marker: object) -> None:
    """Every run made from here on reports the usage this marker names."""
    _seed_marker(runs_env, USAGE_MARKER, json.dumps(marker))


def _ledger_path(runs_env: LocalRunsEnv) -> Path:
    """Where this root's layout puts the usage ledger."""
    return runs_env.local_root / "usage" / "usage.sqlite3"


def _ledger_events(runs_env: LocalRunsEnv) -> list[dict[str, object]]:
    """Every accounting record in the ledger, read as a row of its own, so two
    turns that share a day and a model are still two records."""
    path = _ledger_path(runs_env)
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [
            dict(row) for row in conn.execute("SELECT * FROM events ORDER BY event_id")
        ]
    finally:
        conn.close()


def _ledger_counts(runs_env: LocalRunsEnv) -> list[dict[str, object]]:
    """What each ledger record says one turn cost."""
    return [
        {
            "machine": row["machine"],
            "agent": row["agent"],
            "event_id": row["event_id"],
            "model": row["model"],
            "input": row["input"],
            "output": row["output"],
            "cache_read": row["cache_read"],
            "cache_write": row["cache_write"],
        }
        for row in _ledger_events(runs_env)
    ]


def _ledger_totals(runs_env: LocalRunsEnv) -> dict[str, object]:
    """The totals `romper usage show` reports for this ledger's codex rows."""
    shown = runs_env.run_cli(
        "usage",
        "show",
        "--database",
        str(_ledger_path(runs_env)),
        "--agent",
        "codex",
        "--json",
    )
    assert shown.returncode == 0, _cli_output(shown)
    report = json.loads(shown.stdout)
    totals = report["totals"]
    return {
        key: totals[key] for key in ("input", "output", "cache_read", "cache_write")
    }


def _outbox_rows(runs_env: LocalRunsEnv) -> list[dict[str, object]]:
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM usage_outbox ORDER BY rowid")
        ]
    finally:
        conn.close()


def _wait_for_outbox(
    runs_env: LocalRunsEnv,
    *,
    count: int = 1,
    state: str | None = None,
    timeout: float = WAIT_SECONDS,
) -> list[dict[str, object]]:
    """Wait until the outbox holds this many rows, each in this state."""
    deadline = time.monotonic() + timeout
    while True:
        rows = _outbox_rows(runs_env)
        if len(rows) >= count and (
            state is None or all(row["state"] == state for row in rows)
        ):
            return rows
        assert time.monotonic() < deadline, rows
        time.sleep(0.1)


def _shown_turns(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    turns = _shown(runs_env, run_id)["turns"]
    assert isinstance(turns, list)
    return turns


def _shown_usage(runs_env: LocalRunsEnv, run_id: str, seq: int) -> object:
    [turn] = [turn for turn in _shown_turns(runs_env, run_id) if turn["seq"] == seq]
    return turn["usage"]


def _wait_for_usage_state(
    runs_env: LocalRunsEnv, run_id: str, seq: int, state: str
) -> dict[str, object]:
    """Wait until the turn row says this much about its counts."""
    deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
    while True:
        usage = _shown_usage(runs_env, run_id, seq)
        if isinstance(usage, dict) and usage["state"] == state:
            return usage
        assert time.monotonic() < deadline, usage
        time.sleep(0.1)


def _wait_for_turn(
    runs_env: LocalRunsEnv, run_id: str, seq: int, states: frozenset[str]
) -> dict[str, object]:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        turns = [turn for turn in _shown_turns(runs_env, run_id) if turn["seq"] == seq]
        if turns and turns[0]["state"] in states:
            return turns[0]
        assert time.monotonic() < deadline, turns
        time.sleep(0.1)


def _completed(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    return _wait_for_run_state(
        runs_env, run_id, frozenset({"completed"}), timeout=WAIT_SECONDS
    )


def _usage_events(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    return [
        json.loads(event["payload_json"])
        for event in _read_events_for_run(runs_env.state_dir / "runs.sqlite3", run_id)
        if event["type"] == "usage.updated"
    ]


def _event_id(run_id: str, turn_seq: int) -> str:
    return identity("run", run_id, turn_seq)


def test_turn_usage_lands_in_the_ledger_once(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """One turn's counts reach the ledger once: the advances the worker
    reported, minus the totals its thread already carried, with the repeat it
    sent ignored, as one record the ledger holds under this turn's own id."""
    _start(run_daemon, runs_env)
    _seed_usage(
        runs_env,
        steps=[
            {"last": {"input": 170, "output": 20, "cached": 40, "cache_write": 10}},
            {"last": {"input": 5, "output": 2}, "repeat": True},
        ],
    )
    run_id = _start_background_run(runs_env, P1)
    _completed(runs_env, run_id)

    assert _shown_usage(runs_env, run_id, 1) == {
        "state": "counting",
        "model": FIXTURE_MODEL,
        "input": 125,
        "output": 22,
        "cache_read": 40,
        "cache_write": 10,
    }
    assert _usage_events(runs_env, run_id) == [
        {
            "turn_seq": 1,
            "model": FIXTURE_MODEL,
            "counts": {
                "input": 120,
                "output": 20,
                "cache_read": 40,
                "cache_write": 10,
            },
        },
        {
            "turn_seq": 1,
            "model": FIXTURE_MODEL,
            "counts": {
                "input": 125,
                "output": 22,
                "cache_read": 40,
                "cache_write": 10,
            },
        },
    ]
    [row] = _wait_for_outbox(runs_env, state="delivered")
    assert (
        row["event_id"],
        row["run_id"],
        row["agent"],
        row["model"],
        row["state"],
        row["reason"],
        row["attempts"],
    ) == (_event_id(run_id, 1), run_id, "codex", FIXTURE_MODEL, "delivered", None, 1)
    assert _ledger_counts(runs_env) == [
        {
            "machine": MACHINE,
            "agent": "codex",
            "event_id": _event_id(run_id, 1),
            "model": FIXTURE_MODEL,
            "input": 125,
            "output": 22,
            "cache_read": 40,
            "cache_write": 10,
        }
    ]
    assert _ledger_totals(runs_env) == {
        "input": 125,
        "output": 22,
        "cache_read": 40,
        "cache_write": 10,
    }


def test_resumed_turns_record_separate_rows_without_overlap(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A resumed thread reports totals that carry the turn before it. Each
    turn records its own advance, so the two records hold no count twice."""
    _start(run_daemon, runs_env)
    _seed_usage(runs_env, steps=[{"last": {"input": 100, "output": 10, "cached": 20}}])
    run_id = _start_background_run(runs_env, P1)
    _completed(runs_env, run_id)
    resumed = _resume(runs_env, run_id, P2)
    assert resumed.returncode == 0, _cli_output(resumed)
    _wait_for_turn(runs_env, run_id, 2, frozenset({"completed"}))

    turn_counts = {
        "model": FIXTURE_MODEL,
        "state": "counting",
        "input": 80,
        "output": 10,
        "cache_read": 20,
        "cache_write": 0,
    }
    assert [_shown_usage(runs_env, run_id, seq) for seq in (1, 2)] == [
        turn_counts,
        turn_counts,
    ]
    rows = _wait_for_outbox(runs_env, count=2, state="delivered")
    assert [(row["event_id"], row["input"], row["output"]) for row in rows] == [
        (_event_id(run_id, 1), 80, 10),
        (_event_id(run_id, 2), 80, 10),
    ]
    assert [(row["event_id"], row["input"]) for row in _ledger_events(runs_env)] == (
        sorted([(_event_id(run_id, 1), 80), (_event_id(run_id, 2), 80)])
    )
    assert _ledger_totals(runs_env) == {
        "input": 160,
        "output": 20,
        "cache_read": 40,
        "cache_write": 0,
    }


def test_a_thread_total_reported_before_the_turn_is_not_the_turns_own(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """The pinned app-server reports what a resumed thread has already counted
    before it starts the turn (measured on HOST at C16's Tier 2A). Those
    tokens were spent by the turns before this one, so the report sets this
    turn's baseline: it reaches neither the turn row nor the ledger, and the
    turn it arrives in front of still runs.
    """
    _start(run_daemon, runs_env)
    _seed_usage(
        runs_env,
        steps=[{"last": {"input": 100, "output": 10, "cached": 20}}],
        before_turn={"input": 100, "output": 10, "cached": 20},
    )
    run_id = _start_background_run(runs_env, P1)
    _completed(runs_env, run_id)
    resumed = _resume(runs_env, run_id, P2)
    assert resumed.returncode == 0, _cli_output(resumed)
    _wait_for_turn(runs_env, run_id, 2, frozenset({"completed"}))

    turn_counts = {
        "model": FIXTURE_MODEL,
        "state": "counting",
        "input": 80,
        "output": 10,
        "cache_read": 20,
        "cache_write": 0,
    }
    assert [_shown_usage(runs_env, run_id, seq) for seq in (1, 2)] == [
        turn_counts,
        turn_counts,
    ]
    # The ledger is read only once both turns have reached it: the report
    # before the turn adds no row of its own, so the two delivered rows are
    # the two turns, and the totals below are what the ledger holds for good.
    delivered = _wait_for_outbox(runs_env, count=2, state="delivered")
    assert [row["event_id"] for row in delivered] == [
        _event_id(run_id, 1),
        _event_id(run_id, 2),
    ]
    assert _ledger_totals(runs_env) == {
        "input": 160,
        "output": 20,
        "cache_read": 40,
        "cache_write": 0,
    }


def test_ledger_replay_after_crash_between_ingest_and_mark(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after the ledger took a record and before the row was
    marked sends the same bytes again at its next start, and the ledger answers
    that nothing changed. The counts land once."""
    observer = tmp_path / "kill-after-ingest.jsonl"
    killed = tmp_path / "ingest-killed"
    launcher = _fault_launcher("kill_after_ingest", observer, killed)
    daemon = _start(run_daemon, runs_env, launcher=launcher)
    _seed_usage(runs_env, steps=[{"last": {"input": 40, "output": 4}}])
    run_id = _start_background_run(runs_env, P1)
    _completed(runs_env, run_id)
    _wait_for_observer_line(observer, {"fault": "kill_after_ingest", "killed": True})
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    assert [row["state"] for row in _outbox_rows(runs_env)] == ["pending"]

    _start(run_daemon, runs_env, launcher=launcher)
    [row] = _wait_for_outbox(runs_env, state="delivered")

    assert row["attempts"] == 2, row
    assert [
        line["outcome"]
        for line in _observer_lines(observer)
        if line["fault"] == "kill_after_ingest" and "outcome" in line
    ] == [
        {"inserted": 1, "updated": 0, "unchanged": 0},
        {"inserted": 0, "updated": 0, "unchanged": 1},
    ]
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), 40)]


def _lock_ledger(runs_env: LocalRunsEnv) -> sqlite3.Connection:
    """Build the ledger the way its own writer does, then hold it locked, so
    no pass of the daemon can write to it."""
    Ledger(_ledger_path(runs_env)).set_plan("codex", Decimal(0))
    conn = sqlite3.connect(_ledger_path(runs_env), timeout=CLI_TIMEOUT_SECONDS)
    conn.execute("BEGIN EXCLUSIVE")
    return conn


def test_locked_ledger_is_retried_later(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A ledger another writer holds stops no run and no daemon: the row waits
    with its backoff, READY=1 still arrives while the lock is held, and the
    next pass after the lock goes delivers it."""
    locked = _lock_ledger(runs_env)
    try:
        daemon = _start(run_daemon, runs_env)
        _seed_usage(runs_env, steps=[{"last": {"input": 30, "output": 3}}])
        run_id = _start_background_run(runs_env, P1)
        _completed(runs_env, run_id)
        [row] = _wait_for_outbox(runs_env, state="pending")
        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        while row["attempts"] == 0:
            assert time.monotonic() < deadline, row
            time.sleep(0.1)
            [row] = _outbox_rows(runs_env)
        assert row["next_attempt_at"] is not None, row
        # Read through the connection that holds the lock: no other reader can
        # open a ledger under an exclusive write.
        assert locked.execute("SELECT count(*) FROM events").fetchone()[0] == 0
        assert daemon.stop() == 0, daemon.output()

        # A daemon that starts while the lock is held still reports readiness.
        _start(run_daemon, runs_env)
        assert [entry["state"] for entry in _outbox_rows(runs_env)] == ["pending"]
    finally:
        locked.rollback()
        locked.close()

    [row] = _wait_for_outbox(runs_env, state="delivered")
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), 30)]


def test_crash_mid_turn_records_partial_usage_once(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after one advance leaves that advance on the turn row.
    The next daemon settles the run it left and records the partial counts, one
    record and no more."""
    observer = tmp_path / "kill-after-usage.jsonl"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher("kill_after_usage", observer)
    )
    _seed_usage(
        runs_env,
        steps=[
            {"last": {"input": 11, "output": 1}},
            {"last": {"input": 22, "output": 2}},
        ],
    )
    run_id = _start_background_run(runs_env, P1)
    _wait_for_observer_line(observer, {"fault": "kill_after_usage"})
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    assert _outbox_rows(runs_env) == []

    _start(run_daemon, runs_env)
    _wait_for_run_state(
        runs_env, run_id, frozenset({"interrupted"}), timeout=WAIT_SECONDS
    )

    assert _shown_usage(runs_env, run_id, 1) == {
        "state": "counting",
        "model": FIXTURE_MODEL,
        "input": 11,
        "output": 1,
        "cache_read": 0,
        "cache_write": 0,
    }
    [row] = _wait_for_outbox(runs_env, state="delivered")
    assert (row["event_id"], row["input"], row["output"]) == (
        _event_id(run_id, 1),
        11,
        1,
    )
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), 11)]


def test_usage_past_the_event_cap_still_lands_whole(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The counts live on the turn row, not in the events, so a turn that
    reported more advances than it may store still records every one of them.
    The daemon is killed before its settle, so nothing but that row is left."""
    observer = tmp_path / "kill-before-settle.jsonl"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher("kill_before_settle", observer)
    )
    _wait_for_observer_line(observer, {"fault": "kill_before_settle", "armed": True})
    _seed_usage(
        runs_env, steps=[{"last": {"input": 1, "output": 1}, "count": CAPPED_ADVANCES}]
    )
    run_id = _start_background_run(runs_env, P1)
    _wait_for_observer_line(observer, {"fault": "kill_before_settle", "killed": True})
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)

    _start(run_daemon, runs_env)
    _wait_for_run_state(
        runs_env, run_id, frozenset({"interrupted"}), timeout=WAIT_SECONDS
    )

    assert _shown_usage(runs_env, run_id, 1) == {
        "state": "counting",
        "model": FIXTURE_MODEL,
        "input": CAPPED_ADVANCES,
        "output": CAPPED_ADVANCES,
        "cache_read": 0,
        "cache_write": 0,
    }
    assert len(_usage_events(runs_env, run_id)) == SCALED_TURN_EVENT_CAP
    [row] = _wait_for_outbox(runs_env, state="delivered")
    assert (row["input"], row["output"]) == (CAPPED_ADVANCES, CAPPED_ADVANCES)
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), CAPPED_ADVANCES)]


def test_a_stop_leaves_no_row_for_the_turns_it_never_ran(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A stop settles the turn that ran and the turns still queued behind it in
    one go. The turn that ran leaves what its worker counted; a turn that never
    ran counted nothing and leaves no row at all, not even an empty one."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_usage(runs_env, steps=[{"last": {"input": 60, "output": 6}}])
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    stopped = runs_env.run_cli(*_run_id_args(runs_env, "stop", run_id))
    assert stopped.returncode == 0, _cli_output(stopped)
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "stopped", "run_stopped"),
        (2, "stopped", "run_stopped"),
    ]

    [row] = _wait_for_outbox(runs_env, state="delivered")
    assert (row["event_id"], row["input"], row["output"]) == (
        _event_id(run_id, 1),
        60,
        6,
    )
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), 60)]


@pytest.mark.parametrize(
    "steps",
    (
        [
            {"last": {"input": 50, "output": 5}},
            {"last": {"input": 1}, "total": {"input": 10}},
            {"last": {"input": 7, "output": 7}},
            # Totals that grow again, and past what the turn had accepted: a
            # turn whose fault were not durable would take this advance.
            {"last": {"input": 7, "output": 7}, "total": {"input": 500}},
        ],
        [
            {"last": {"input": 50, "output": 5}},
            # The totals grow by 5, and the worker calls 40 of that this
            # turn's own: more than the thread advanced.
            {
                "last": {"input": 40, "output": 4},
                "total": {"input": 55, "output": 6},
            },
            {"last": {"input": 7, "output": 7}},
        ],
    ),
    ids=("backwards", "past-the-advance"),
)
def test_inconsistent_usage_is_not_ingested(
    runs_env: LocalRunsEnv, run_daemon, steps: list[dict[str, object]]
) -> None:
    """Either half of the accept rule broken ends the counting: totals that go
    backwards, and a `last` larger than the advance the totals made. The turn
    keeps what it had accepted, takes no later advance, and its row is skipped
    rather than sent."""
    _start(run_daemon, runs_env)
    _seed_usage(runs_env, steps=steps)
    run_id = _start_background_run(runs_env, P1)
    _completed(runs_env, run_id)

    assert _shown_usage(runs_env, run_id, 1) == {
        "state": "inconsistent",
        "model": FIXTURE_MODEL,
        "input": 50,
        "output": 5,
        "cache_read": 0,
        "cache_write": 0,
    }
    [row] = _wait_for_outbox(runs_env)
    assert (row["state"], row["reason"], row["attempts"]) == (
        "skipped",
        "usage_inconsistent",
        0,
    )
    assert _ledger_counts(runs_env) == []


@pytest.mark.parametrize(
    ("label", "steps", "model"),
    (
        ("model", [{"last": {"input": 9, "output": 1}}], "bad\u0001model"),
        ("count", [{"last": {"input": MAX_COUNT + 1}}], FIXTURE_MODEL),
    ),
)
def test_invalid_worker_usage_is_skipped_not_retried(
    runs_env: LocalRunsEnv,
    run_daemon,
    label: str,
    steps: list[dict[str, object]],
    model: str,
) -> None:
    """A model name or a count the ledger would refuse makes the turn's counts
    invalid before it settles. The row says why it was skipped, and no pass
    ever retries it."""
    daemon = _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_usage(runs_env, model=model, steps=steps)
    run_id = _start_background_run(runs_env, P1)
    _wait_for_run_state(runs_env, run_id, RUNNING, timeout=WAIT_SECONDS)
    assert _wait_for_usage_state(runs_env, run_id, 1, "invalid") == {
        "state": "invalid",
        "model": None,
        "input": None,
        "output": None,
        "cache_read": None,
        "cache_write": None,
    }
    _release_turn(runs_env, run_id)
    _completed(runs_env, run_id)

    [row] = _wait_for_outbox(runs_env)
    assert (row["state"], row["reason"], row["attempts"], row["model"]) == (
        "skipped",
        "usage_invalid",
        0,
        "",
    )
    assert _ledger_counts(runs_env) == []
    assert daemon.stop() == 0, daemon.output()

    # A second daemon's pass before READY=1 leaves a skipped row alone.
    _start(run_daemon, runs_env)
    [row] = _wait_for_outbox(runs_env)
    assert (row["state"], row["attempts"]) == ("skipped", 0)
    assert _ledger_counts(runs_env) == []


def test_shutdown_delivers_usage_of_turns_it_settles(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A stop settles the turn its worker was still running and sends what that
    turn cost before it exits, so nothing waits for the next start."""
    daemon = _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_usage(runs_env, steps=[{"last": {"input": 60, "output": 6, "cached": 10}}])
    run_id = _start_background_run(runs_env, P1)
    _wait_for_run_state(runs_env, run_id, RUNNING, timeout=WAIT_SECONDS)
    _wait_for_usage_state(runs_env, run_id, 1, "counting")

    assert daemon.stop() == 0, daemon.output()

    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "daemon_restart")
    ]
    [row] = _outbox_rows(runs_env)
    assert (row["state"], row["input"], row["output"], row["cache_read"]) == (
        "delivered",
        50,
        6,
        10,
    )
    assert [
        (entry["event_id"], entry["input"]) for entry in _ledger_counts(runs_env)
    ] == [(_event_id(run_id, 1), 50)]


def _mkdir(path: Path, mode: int) -> Path:
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    path.chmod(mode)
    return path


def _host_root(tmp_path: Path) -> Path:
    """A root laid out the way the installer leaves a host: the runs directory
    is owned by the trusted user, group `romper-run`, mode 0710."""
    root = _mkdir(tmp_path.resolve() / "host", 0o755)
    current = root
    for part in HOST_RUNS_PARTS:
        current = _mkdir(current / part, 0o755)
    current.chmod(0o710)
    os.chown(current, os.getuid(), pwd.getpwuid(os.getuid()).pw_gid)
    return root


def test_fixture_usage_is_skipped_on_a_host_layout(tmp_path: Path) -> None:
    """On a host a fixture worker's counts are synthetic, so the settle writes
    a skipped row instead of queueing one, and no pass can send it.

    Host mode needs root and the host's own paths, so this reaches it the only
    way Tier 1 can, as tests/test_runs_host_layout.py does: a host layout
    built in process on a temporary root, with this test user standing in for
    the trusted owner and the run account.
    """
    layout = RunsLayout.host(
        root=_host_root(tmp_path), trusted_uid=os.getuid(), run_user=RUN_USER
    )
    try:
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
        runs.prepare_store()
        run_id = "hostusage1"
        created = runs.create_run(
            run_id=run_id,
            repo="scratch",
            agent="codex",
            worktree=str(layout.run_dir(run_id) / WORKTREE),
            base_sha="a" * 40,
            created_at="2026-01-01T00:00:00+00:00",
            prompt_digest=digest_text("SYNTHETIC-HOST-USAGE"),
        )
        claim = runs.claim_run(run_id)
        assert claim is not None and created.turn_id is not None
        runs.mark_worktree_ready(run_id)
        runs.mark_running(
            run_id=run_id,
            turn_id=claim.turn_id,
            turn_seq=1,
            delivery="initial",
            started_at="2026-01-01T00:00:01+00:00",
            base_sha=claim.base_sha,
            message_at="2026-01-01T00:00:01+00:00",
            prompt_digest=claim.prompt_digest,
            thread_id=THREAD_ID,
        )
        runs.record_turn_usage(
            run_id=run_id,
            turn_id=claim.turn_id,
            state="counting",
            model=FIXTURE_MODEL,
            counts=(7, 8, 9, 10),
            created_at="2026-01-01T00:00:02+00:00",
            event=None,
        )
        runs.settle_background_run(
            run_id=run_id,
            turn_id=claim.turn_id,
            revision_sha="b" * 40,
            tree_sha="c" * 40,
            finished_at="2026-01-01T00:00:03+00:00",
            turn_outcome=TurnOutcome.COMPLETED,
        )

        conn = sqlite3.connect(layout.database)
        try:
            conn.row_factory = sqlite3.Row
            [row] = [
                dict(entry) for entry in conn.execute("SELECT * FROM usage_outbox")
            ]
        finally:
            conn.close()
        assert (row["state"], row["reason"], row["attempts"]) == (
            "skipped",
            "fixture_worker",
            0,
        )
        assert not layout.usage_database.exists()
    finally:
        layout.close()
