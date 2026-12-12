"""Steer and interrupt through the CLI, the run store and a real fixture process."""

import os
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from test_runs_adapter_rows_e2e import _setup
from test_runs_codex_protocol_e2e import _frame_launcher
from test_runs_core_e2e import (
    _fault_launcher,
    _kill_leftover_group,
    _observer_lines,
    _read_audit_records,
    _run_git,
    _seed_hold_scratch_repo,
    _wait_for_hold_ready,
    _wait_for_run_state,
    _wait_group_gone,
)
from test_runs_interrupt_e2e import _interrupt, _interrupted, _snapshot_files
from test_runs_ndjson_e2e import _create
from test_runs_queue_e2e import (
    RUNNING,
    _release_turn,
    _seed_gate,
    _settled,
    _start,
    _turn_states,
    _worktree,
)
from test_runs_resume_e2e import _events, _shown
from test_runs_steer_e2e import _steer, _steer_rows

from romper.runs import FIXTURE_WORKER
from romper.runs.adapters import ADAPTERS, SIGNAL_FIXTURE, Steer, Transport
from romper.runs.audit import digest_text
from romper.runs.driver import MonotonicClock
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore

pytest_plugins = ["test_runs_adapter_rows_e2e", "test_runs_core_e2e"]

PROMPT = "Synthetic E2 turn"
STEER_PROMPT = "Synthetic E2 steer"


def _reserve(env, worker, base_sha):
    run_id = uuid4().hex[:16]
    layout = RunsLayout.local(env.local_root)
    try:
        created = RunStore(layout).create_run(
            run_id=run_id,
            repo="scratch",
            agent="codex",
            worker=worker,
            worktree=str(_worktree(env, run_id)),
            base_sha=base_sha,
            created_at=MonotonicClock().now(),
            prompt_digest=digest_text(PROMPT),
            prompt=PROMPT,
        )
    finally:
        layout.close()
    assert created.claimed
    return run_id


def _gated_fixture(env, worker):
    _seed_gate(env)
    base_sha = _run_git(
        env.scratch_repo, "rev-parse", "HEAD", ceiling=env.local_root
    ).stdout.strip()
    run_id = _reserve(env, worker, base_sha)
    _wait_for_run_state(env, run_id, RUNNING)
    return run_id


def _assert_refused(env, run_id, code, payload):
    assert _steer_rows(env, run_id) == [], payload
    assert (code, payload.get("error")) == (1, "steer_unsupported"), payload


def test_steer_on_an_adapter_without_steering_refuses_and_writes_no_row(
    unserved_runs_env, run_daemon
):
    env = unserved_runs_env
    _start(run_daemon, env)
    run_id = _gated_fixture(env, SIGNAL_FIXTURE)
    try:
        _assert_refused(env, run_id, *_steer(env, run_id, STEER_PROMPT))
        raw, records = _read_audit_records(env.audit_log)
        assert STEER_PROMPT not in raw
        request, denial = [
            row
            for row in records
            if row["action"] == "steer" and row["run_id"] == run_id
        ]
        assert (request["outcome"], request["prompt"]) == (
            "requested",
            digest_text(STEER_PROMPT),
        )
        assert (denial["outcome"], denial["reason"]) == ("denied", "steer_unsupported")
    finally:
        _release_turn(env, run_id)
        assert _settled(env, run_id)["state"] == "completed"


def test_interrupt_without_a_protocol_frame_settles_interrupted(
    unserved_runs_env, run_daemon, tmp_path
):
    env = unserved_runs_env
    launches = tmp_path / "launches.jsonl"
    frames = tmp_path / "frames.jsonl"
    daemon = _start(run_daemon, env, launcher=_frame_launcher(launches, frames))
    base_sha = _seed_hold_scratch_repo(env, "sigint\n")
    run_id = _reserve(env, SIGNAL_FIXTURE, base_sha)
    pids = _wait_for_hold_ready(env, run_id)
    assert pids["parent_pid"] == daemon.proc.pid
    [launch] = _observer_lines(launches)
    assert pids["worker_pid"] == launch["pid"] == pids["pgid"] > 1
    assert os.getpgid(pids["child_pid"]) == pids["pgid"]
    try:
        code, payload = _interrupt(env, run_id)
        _interrupted(code, payload, "operator")
        assert _wait_group_gone(pids, timeout=0) == []
        shown = _shown(env, run_id)
        assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
            "interrupted",
            "verified",
            True,
        )
        assert _turn_states(shown) == [(1, "interrupted", "operator")]
        assert {"fixture-partial.txt", "fixture-sigint-child.txt"} <= set(
            _snapshot_files(env, run_id)
        )
        requests = {
            row["frame"].get("method")
            for row in _observer_lines(frames)
            if row["direction"] == "to_worker"
        }
        assert "turn/start" in requests
        assert "turn/interrupt" not in requests
    finally:
        _kill_leftover_group(pids)


def _set_worker(env, run_id, worker):
    with closing(sqlite3.connect(env.state_dir / "runs.sqlite3")) as conn, conn:
        conn.execute("UPDATE runs SET worker = ? WHERE run_id = ?", (worker, run_id))


@pytest.mark.parametrize("worker", ADAPTERS)
def test_steer_refusal_comes_from_the_capability_row(
    unserved_runs_env, run_daemon, tmp_path, worker, request
):
    spec = ADAPTERS[worker]
    if spec.steer is Steer.STDIN:
        env = request.getfixturevalue("row_env")
        _setup(env, worker)
        _seed_gate(env)
        _start(run_daemon, env, launcher=env.launcher())
        run_id = _create(env, "catalog turn", agent=worker)
        _wait_for_run_state(env, run_id, RUNNING)
        code, payload = _steer(env, run_id, STEER_PROMPT)
        assert code == 0 and payload["steer"]["state"] == "delivered", payload
        assert _settled(env, run_id)["state"] == "completed"
        assert any(
            event["type"] == "message.assistant"
            and event["payload"]["text"] == STEER_PROMPT
            for event in _events(env, run_id)
        )
        return

    env = unserved_runs_env
    _start(
        run_daemon,
        env,
        launcher=_fault_launcher("use_bundled_worker", tmp_path / "bundled.jsonl"),
    )
    fixture = worker if spec.transport is Transport.APP_SERVER else FIXTURE_WORKER
    run_id = _gated_fixture(env, fixture)
    try:
        # Exercise refusal against the stored row while a fixture holds the
        # turn open. A refusal must happen before the worker sees the steer.
        if fixture != worker:
            _set_worker(env, run_id, worker)
        code, payload = _steer(env, run_id, STEER_PROMPT)
        if spec.steer is Steer.NONE:
            _assert_refused(env, run_id, code, payload)
        else:
            assert code == 0, payload
            assert payload["steer"]["state"] == "delivered", payload
    finally:
        if fixture != worker:
            _set_worker(env, run_id, fixture)
        _release_turn(env, run_id)
        assert _settled(env, run_id)["state"] == "completed"
