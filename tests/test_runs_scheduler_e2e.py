"""Drive the scheduler with gated fixture workers and a real daemon."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _finish_cli,
    _run_git,
    _start_background_run,
    _wait_for_observer_line,
    _wait_for_run_state,
)
from test_runs_queue_e2e import (
    RUNNING,
    _gated,
    _gated_run,
    _release_turn,
    _seed_gate,
    _spawn_stop,
    _start,
    _worktree,
)
from test_runs_resume_e2e import P1, _resume, _shown

from romper.runs import RunError, RunsConfig
from romper.runs.audit import digest_text
from romper.runs.driver import MonotonicClock
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore

pytest_plugins = ["test_runs_core_e2e"]

COMPLETED = frozenset({"completed"})


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    _seed_gate(unserved_runs_env)
    env = unserved_runs_env
    base_sha = _run_git(
        env.scratch_repo, "rev-parse", "HEAD", ceiling=env.local_root
    ).stdout.strip()
    return replace(env, base_sha=base_sha)


def _reserve_fixture(runs: RunStore, env: LocalRunsEnv, agent: str) -> str:
    """Reserve a fixture run below the single-agent create boundary."""
    run_id = uuid4().hex[:16]
    reservation = runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent=agent,
        worktree=str(_worktree(env, run_id)),
        base_sha=env.base_sha,
        created_at=MonotonicClock().now(),
        prompt_digest=digest_text(P1),
    )
    assert reservation.claimed
    return run_id


def _fixture_run(env: LocalRunsEnv, agent: str) -> str:
    layout = RunsLayout.local(env.local_root)
    try:
        return _reserve_fixture(RunStore(layout), env, agent)
    finally:
        layout.close()


def _complete(env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    _wait_for_run_state(env, run_id, RUNNING)
    _release_turn(env, run_id)
    return _wait_for_run_state(env, run_id, COMPLETED)


def _event_time(run: dict[str, object], event_type: str) -> str:
    events = run["events"]
    assert isinstance(events, list)
    [event] = [event for event in events if event["type"] == event_type]
    return event["created_at"]


def _assert_queued(
    env: LocalRunsEnv, run_id: str, position: int, blocked_by: str | None
) -> None:
    run = _shown(env, run_id)
    assert run["state"] == "queued", run
    assert run["queue"] == {"position": position, "blocked_by": blocked_by}, run


def test_two_runs_run_at_once_under_the_global_limit(runs_env, run_daemon) -> None:
    config = runs_env.config_path
    config.write_text(
        "[runs]\nmax_concurrent = 2\n"
        "[runs.agents.codex]\nmax_concurrent = 2\n" + config.read_text("utf-8"),
        encoding="utf-8",
    )
    _start(run_daemon, runs_env)
    first = _gated_run(runs_env)
    second = _gated_run(runs_env)
    worktrees = [_worktree(runs_env, run_id) for run_id in (first, second)]
    assert not worktrees[0].samefile(worktrees[1])
    assert all((tree / "README.md").is_file() for tree in worktrees)
    finished = [_complete(runs_env, run_id) for run_id in (first, second)]
    assert max(_event_time(run, "run.started") for run in finished) < min(
        _event_time(run, "run.finished") for run in finished
    )


def test_a_third_run_waits_until_a_slot_frees(runs_env, run_daemon, tmp_path) -> None:
    _, observer, _ = _gated(run_daemon, runs_env, tmp_path, "record_claims")
    first = _gated_run(runs_env)
    second = _fixture_run(runs_env, "claude")
    _wait_for_run_state(runs_env, second, RUNNING)
    third = _fixture_run(runs_env, "grok")
    _wait_for_observer_line(observer, {"fault": "record_claims", "run_id": third})
    _assert_queued(runs_env, third, 0, "global_limit")
    _complete(runs_env, first)
    _complete(runs_env, third)
    _complete(runs_env, second)


def test_per_agent_limit_holds_while_another_agent_runs(runs_env, run_daemon) -> None:
    _start(run_daemon, runs_env)
    first = _gated_run(runs_env)
    waiting = _start_background_run(runs_env, P1)
    other = _fixture_run(runs_env, "claude")
    _wait_for_run_state(runs_env, other, RUNNING)
    _assert_queued(runs_env, waiting, 0, "agent_limit")
    _complete(runs_env, first)
    _complete(runs_env, waiting)
    _complete(runs_env, other)


def test_fifo_order_within_one_agent(runs_env, run_daemon, tmp_path) -> None:
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_claims")
    try:
        run_ids = [_start_background_run(runs_env, P1) for _ in range(3)]
        _wait_for_observer_line(
            observer, {"fault": "hold_claims", "run_id": run_ids[0]}
        )
        for position, run_id in enumerate(run_ids):
            _assert_queued(runs_env, run_id, position, None)
    finally:
        release.touch()

    finished = [_complete(runs_env, run_id) for run_id in run_ids]
    for earlier, later in pairwise(finished):
        assert _event_time(earlier, "run.finished") <= _event_time(later, "run.started")


def test_resumed_run_joins_the_tail_of_its_agent_queue(runs_env, run_daemon) -> None:
    _start(run_daemon, runs_env)
    old = _gated_run(runs_env)
    _complete(runs_env, old)
    blocker = _gated_run(runs_env)
    waiting = _start_background_run(runs_env, P1)

    resumed = _resume(runs_env, old, P1)
    assert resumed.returncode == 0, _cli_output(resumed)
    _assert_queued(runs_env, waiting, 0, "agent_limit")
    _assert_queued(runs_env, old, 1, "agent_limit")
    layout = RunsLayout.local(runs_env.local_root)
    try:
        assert RunStore(layout).read_daemon_work().queued_run_ids == [waiting, old]
    finally:
        layout.close()

    _complete(runs_env, blocker)
    _complete(runs_env, waiting)
    _wait_for_run_state(runs_env, old, COMPLETED)


def test_claim_refuses_to_skip_the_first_run_of_an_agent(runs_env) -> None:
    layout = RunsLayout.local(runs_env.local_root)
    try:
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
        runs.prepare_store()
        first = _reserve_fixture(runs, runs_env, "codex")
        second = _reserve_fixture(runs, runs_env, "codex")

        assert runs.claim_run(second) is None
        assert runs.claim_run(first) is not None
    finally:
        layout.close()


def test_claim_requires_the_daemons_scheduler(runs_env) -> None:
    layout = RunsLayout.local(runs_env.local_root)
    try:
        runs = RunStore(layout)
        runs.prepare_store()
        run_id = _reserve_fixture(runs, runs_env, "codex")

        with pytest.raises(RunError, match="scheduler"):
            runs.claim_run(run_id)
        assert runs.show_run(run_id)["state"] == "queued"
    finally:
        layout.close()


def test_limit_is_never_exceeded_under_a_burst(runs_env, run_daemon, tmp_path) -> None:
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_claims")
    layout = RunsLayout.local(runs_env.local_root)
    runs = RunStore(layout)
    barrier = Barrier(20)

    def create(index: int) -> tuple[str, str]:
        agent = ("codex", "claude", "grok")[index % 3]
        barrier.wait(timeout=10)
        return _reserve_fixture(runs, runs_env, agent), agent

    try:
        try:
            with ThreadPoolExecutor(max_workers=20) as pool:
                agents = dict(pool.map(create, range(20)))
            queued = runs.read_daemon_work().queued_run_ids
            assert len(queued) == 20
        finally:
            release.touch()
        _wait_for_observer_line(
            observer, {"fault": "record_claims", "run_id": queued[-1]}
        )
        # None can finish until a test releases its worker. This snapshot is
        # the peak after the last arrival has been considered for a claim.
        active = [run for run in runs.active_runs() if run.state != "queued"]
        assert len(active) == 2, [(run.run_id, run.state) for run in active]
        counts = Counter(agents[run.run_id] for run in active)
        assert max(counts.values()) == 1, counts
    finally:
        layout.close()


def test_stopping_run_still_holds_its_slot(
    runs_env, run_daemon, tmp_path: Path
) -> None:
    _gated(run_daemon, runs_env, tmp_path, "ignore_stop")
    first = _gated_run(runs_env)
    stop = _spawn_stop(runs_env, first)
    try:
        waiting = _start_background_run(runs_env, P1)
        other = _fixture_run(runs_env, "claude")
        _wait_for_run_state(runs_env, other, RUNNING)
        assert _shown(runs_env, first)["state"] == "stopping"
        _assert_queued(runs_env, waiting, 0, "agent_limit")
    finally:
        _release_turn(runs_env, first)
        try:
            stopped = _finish_cli(stop)
        finally:
            _end_cli_if_running(stop)
    assert stopped.returncode == 0, _cli_output(stopped)
    assert json.loads(stopped.stdout)["state"] == "stopped"
    _complete(runs_env, waiting)
    _complete(runs_env, other)


def test_show_of_completed_run_needs_no_scheduler_config(runs_env, run_daemon):
    _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    _complete(runs_env, run_id)
    runs_env.config_path.write_text("[runs\n")

    result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--json",
        "--local-root",
        str(runs_env.local_root),
        "--config",
        str(runs_env.config_path),
    )
    assert result.returncode == 0, _cli_output(result)
    shown = json.loads(result.stdout)
    assert shown["state"] == "completed"
    assert "queue" not in shown
