"""Which thread a turn's worker opens, and what a failure to open it leaves.

A turn resumes the run's stored thread when there is one, and starts a new one
when there is none. The id is stored only when the worker reports the turn
started, so a launch that failed or died before that leaves no id behind, and
a thread with no rollout left clears the one that was stored.
"""

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from conftest import RunDaemon
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _create_args,
    _create_scratch_run,
    _fault_launcher,
    _observer_lines,
    _run_git,
    _wait_for_run_state,
)
from test_runs_resume_e2e import (
    P1,
    P2,
    _completed_run,
    _fixture_turns,
    _resume,
    _run_row,
    _shown,
)

pytest_plugins = ["test_runs_core_e2e"]

TURN_START_REJECT_MARKER = "fixture-turn-start-reject.txt"
RESUME_REJECT_MARKER = "fixture-resume-reject.txt"
THREAD_ID_MARKER = "fixture-thread-id.txt"
RECOVERY_WAIT_SECONDS = 60.0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    daemon: RunDaemon = run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)
    return daemon


def _served(run_daemon, runs_env: LocalRunsEnv) -> RunDaemon:
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


def _seed_marker(runs_env: LocalRunsEnv, name: str, content: str) -> None:
    """Commit a fixture mode marker into the base, so every turn's checkout,
    and the tree each check compares, holds it."""
    (runs_env.scratch_repo / name).write_text(content, encoding="utf-8")
    for args in (("add", name), ("commit", "--quiet", "-m", f"Seed {name}")):
        _run_git(runs_env.scratch_repo, *args, ceiling=runs_env.local_root)


def _only_run_id(runs_env: LocalRunsEnv) -> str:
    listed = runs_env.run_cli(
        "run", "list", "--local-root", str(runs_env.local_root), "--json"
    )
    assert listed.returncode == 0, _cli_output(listed)
    [run] = json.loads(listed.stdout)["runs"]
    return str(run["run_id"])


def _failed_launch(
    runs_env: LocalRunsEnv, created: subprocess.CompletedProcess[str], code: str
) -> str:
    """The run a create left failed at its launch, with the code it gave."""
    assert created.returncode == 1, _cli_output(created)
    assert json.loads(created.stdout)["error"] == code, created.stdout
    run_id = _only_run_id(runs_env)
    shown = _shown(runs_env, run_id)
    [turn] = shown["turns"]
    assert (turn["state"], turn["reason"]) == ("failed", code), shown
    return run_id


def _assert_resume_opens_a_new_thread(
    runs_env: LocalRunsEnv, run_id: str, *, launches: int
) -> None:
    """With no stored id, the next turn starts a thread, the id it reports is
    stored with the turn, and the run completes. No worker ever resumed."""
    assert _run_row(runs_env, run_id)["adapter_thread_id"] is None
    again = _resume(runs_env, run_id, P2, "--wait")
    assert again.returncode == 0, _cli_output(again)
    assert json.loads(again.stdout)["state"] == "completed", again.stdout
    logged = _fixture_turns(runs_env, run_id)
    assert len(logged) == launches, logged
    assert [line["opened_by"] for line in logged] == ["start"] * launches, logged
    assert _run_row(runs_env, run_id)["adapter_thread_id"] == logged[-1]["thread_id"]


def _forget_thread(runs_env: LocalRunsEnv, run_id: str) -> None:
    """Leave a settled run with no thread id, as every run the v1 store held
    comes out of the upgrade: v1 had no thread column."""
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        with conn:
            conn.execute(
                "UPDATE runs SET adapter_thread_id = NULL WHERE run_id = ?", (run_id,)
            )
    finally:
        conn.close()


def test_resume_without_thread_id_starts_a_new_thread_after_the_upgrade(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    served = _served(run_daemon, runs_env)
    run_id = str(_completed_run(runs_env, P1)["run_id"])
    assert served.stop() == 0, served.output()
    _forget_thread(runs_env, run_id)

    _served(run_daemon, runs_env)
    _assert_resume_opens_a_new_thread(runs_env, run_id, launches=2)


def test_resume_without_thread_id_starts_a_new_thread_after_a_refused_turn(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that refuses `turn/start` never started the turn, so the thread
    it opened is not the run's: the launch fails, resumable from its capture,
    and no id is stored."""
    _seed_marker(runs_env, TURN_START_REJECT_MARKER, "refuse once\n")
    _served(run_daemon, runs_env)
    run_id = _failed_launch(
        runs_env, _create_scratch_run(runs_env, P1), "worker_failed"
    )
    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("failed", True), shown

    _assert_resume_opens_a_new_thread(runs_env, run_id, launches=1)


def test_resume_without_thread_id_starts_a_new_thread_after_a_crash(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after the worker opened its thread and before it sent
    `turn/start` stored no id, so the run's next turn starts a new thread."""
    observer = tmp_path / "kill-before-turn-start.jsonl"
    killed = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("kill_before_turn_start", observer),
    )
    assert killed.notify == "READY=1", killed.output()
    created = runs_env.run_cli(*_create_args(runs_env, P1))
    assert created.returncode == 0, _cli_output(created)
    run_id = str(json.loads(created.stdout)["run_id"])
    assert killed.proc.wait(timeout=RECOVERY_WAIT_SECONDS) == -9, killed.output()
    assert _observer_lines(observer) == [{"fault": "kill_before_turn_start"}]
    assert _run_row(runs_env, run_id)["adapter_thread_id"] is None

    _served(run_daemon, runs_env)
    shown = _wait_for_run_state(runs_env, run_id, frozenset({"interrupted"}))
    assert shown["resumable"] is True, shown
    _assert_resume_opens_a_new_thread(runs_env, run_id, launches=1)


def test_missing_rollout_fails_thread_missing_and_clears_the_thread(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that finds no rollout for the stored thread fails the launch
    `thread_missing` and clears the id, and the run stays resumable: the next
    turn starts a new thread."""
    _seed_marker(runs_env, RESUME_REJECT_MARKER, "no rollout\n")
    _served(run_daemon, runs_env)
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])
    assert _run_row(runs_env, run_id)["adapter_thread_id"] is not None

    refused = _resume(runs_env, run_id, P2, "--wait")
    assert refused.returncode == 1, _cli_output(refused)
    assert json.loads(refused.stdout)["error"] == "thread_missing", refused.stdout
    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("failed", True), shown
    assert [(turn["state"], turn["reason"]) for turn in shown["turns"]] == [
        ("completed", None),
        ("failed", "thread_missing"),
    ], shown

    _assert_resume_opens_a_new_thread(runs_env, run_id, launches=2)


def test_malformed_thread_id_is_refused(runs_env: LocalRunsEnv, run_daemon) -> None:
    """An id the protocol does not allow fails the launch
    `worker_protocol_error` and is never stored."""
    _seed_marker(runs_env, THREAD_ID_MARKER, "--help\n")
    _served(run_daemon, runs_env)
    run_id = _failed_launch(
        runs_env, _create_scratch_run(runs_env, P1), "worker_protocol_error"
    )
    assert _run_row(runs_env, run_id)["adapter_thread_id"] is None
