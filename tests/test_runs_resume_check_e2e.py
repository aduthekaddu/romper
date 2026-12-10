"""A resumed run between its claim and the check of its checkout.

The claim of a resumed run commits before the daemon checks the checkout the
last turn left. A crash or a stop in that window leaves the run resumable from
the revision it already had, with no snapshot of the turn that never ran and
no worker, and the next resume still checks the checkout.
"""

import json
import os
import signal
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _run_id_args,
    _spawn_cli,
    _wait_for_observer_line,
    _wait_for_run_state,
)
from test_runs_daemon_e2e import _held_daemon_lock
from test_runs_resume_e2e import (
    P1,
    P2,
    _completed_run,
    _fixture_turns,
    _missing_ref,
    _resume,
    _run_row,
    _shown,
    _snapshot_ref,
)

pytest_plugins = ["test_runs_core_e2e"]

P3 = "SYNTHETIC-RESUME-THIRD-PROMPT"
LATEST_REF = "refs/romper/latest"
SECOND_TURN_REF = "refs/romper/snapshots/2"


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    daemon: RunDaemon = run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


def _crash(daemon: RunDaemon) -> None:
    """SIGKILL one daemon by its exact PID."""
    assert daemon.proc.poll() is None, daemon.output()
    os.kill(daemon.proc.pid, signal.SIGKILL)
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)


def _settled_first_turn(runs_env: LocalRunsEnv, run_daemon) -> dict[str, object]:
    """One completed turn, with the daemon that ran it stopped again."""
    served = _start(run_daemon, runs_env)
    first = _completed_run(runs_env, P1)
    assert served.stop() == 0, served.output()
    return first


def _gated(
    run_daemon, runs_env: LocalRunsEnv, tmp_path: Path, fault: str
) -> tuple[RunDaemon, Path, Path]:
    observer = tmp_path / f"{fault}.jsonl"
    release = tmp_path / f"release-{fault}"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher(fault, observer, release)
    )
    return daemon, observer, release


def _tamper(runs_env: LocalRunsEnv, run_id: str) -> None:
    worktree = runs_env.state_dir / "runs" / run_id / "worktree"
    (worktree / "tamper.txt").write_text("edited after the run settled\n", "utf-8")


def _turn_states(shown: dict[str, object]) -> list[tuple[object, object, object]]:
    turns = shown["turns"]
    assert isinstance(turns, list), shown
    return [(turn["seq"], turn["state"], turn["reason"]) for turn in turns]


def _assert_first_revision_kept(
    runs_env: LocalRunsEnv, run_id: str, first: dict[str, object]
) -> None:
    """The run still names the revision its first turn verified, nothing was
    published for a later turn, and no second worker ever ran."""
    row = _run_row(runs_env, run_id)
    assert row["worktree_ready"] == 0, row
    assert (row["revision_sha"], row["tree_sha"], row["snapshot_status"]) == (
        first["revision_sha"],
        first["tree_sha"],
        "verified",
    ), row
    assert _snapshot_ref(runs_env, run_id, LATEST_REF) == first["revision_sha"]
    assert _missing_ref(runs_env, run_id, SECOND_TURN_REF)
    assert len(_fixture_turns(runs_env, run_id)) == 1


@pytest.mark.parametrize("edited", (True, False), ids=("edited", "unedited"))
def test_crash_before_resume_check_keeps_changed_worktree_unverified(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, edited: bool
) -> None:
    """A daemon killed after it claimed a resumed run and before it checked the
    checkout leaves the run interrupted and resumable from its first turn,
    with the checkout still unverified: the next resume checks it again, so an
    edit made while the run was settled still fails closed."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    if edited:
        _tamper(runs_env, run_id)
    gated, observer, _ = _gated(run_daemon, runs_env, tmp_path, "hold_after_claim")
    queued = _resume(runs_env, run_id, P2)
    assert queued.returncode == 0, _cli_output(queued)
    _wait_for_observer_line(observer, {"fault": "hold_after_claim", "run_id": run_id})
    assert _run_row(runs_env, run_id)["state"] == "starting"
    _crash(gated)

    _start(run_daemon, runs_env)
    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("interrupted", True), shown
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "interrupted", "daemon_restart"),
    ], shown
    _assert_first_revision_kept(runs_env, run_id, first)

    again = _resume(runs_env, run_id, P3, "--wait")
    shown = _shown(runs_env, run_id)
    if edited:
        assert again.returncode == 1, _cli_output(again)
        assert json.loads(again.stdout)["error"] == "worktree_changed", again.stdout
        assert (shown["state"], shown["resumable"]) == ("failed", False), shown
        assert _turn_states(shown)[-1] == (3, "failed", "worktree_changed"), shown
        assert shown["revision_sha"] == first["revision_sha"], shown
        assert len(_fixture_turns(runs_env, run_id)) == 1
    else:
        assert again.returncode == 0, _cli_output(again)
        assert shown["state"] == "completed", shown
        assert _turn_states(shown)[-1] == (3, "completed", None), shown
        assert len(_fixture_turns(runs_env, run_id)) == 2


def test_stop_on_a_queued_resumed_run_keeps_it_resumable(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A stop that reaches a resumed run before any daemon claims it cancels
    the turn and keeps the run resumable from the revision it had. A later
    resume checks the checkout and runs."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    with _held_daemon_lock(runs_env):
        queued = _resume(runs_env, run_id, P2)
        assert queued.returncode == 0, _cli_output(queued)
        assert json.loads(queued.stdout)["state"] == "queued", queued.stdout
        stopped, payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
    assert stopped.returncode == 0, _cli_output(stopped)
    assert (payload["state"], payload["resumable"]) == ("stopped", True), payload
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "completed", None),
        (2, "stopped", "run_stopped"),
    ]
    _assert_first_revision_kept(runs_env, run_id, first)

    _start(run_daemon, runs_env)
    again = _resume(runs_env, run_id, P3, "--wait")
    assert again.returncode == 0, _cli_output(again)
    assert json.loads(again.stdout)["state"] == "completed", again.stdout
    assert len(_fixture_turns(runs_env, run_id)) == 2


def test_stop_during_resume_check_stops_without_a_worker(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits while the daemon checks a resumed checkout settles
    the run stopped once the check passes, and no worker starts for the turn.
    The run stays resumable from the same checkout."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_resume_check")
    queued = _resume(runs_env, run_id, P2)
    assert queued.returncode == 0, _cli_output(queued)
    _wait_for_observer_line(observer, {"fault": "hold_resume_check"})
    stopper = None
    try:
        stopper = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
        _wait_for_run_state(runs_env, run_id, frozenset({"stopping"}))
    except BaseException:
        _end_cli_if_running(stopper)
        raise
    finally:
        release.touch()
    result = _finish_cli(stopper)
    assert result.returncode == 0, _cli_output(result)
    stopped = json.loads(result.stdout)
    assert (stopped["state"], stopped["resumable"]) == ("stopped", True), stopped
    assert stopped["tree_sha"] == first["tree_sha"], stopped
    shown = _shown(runs_env, run_id)
    # Turn 2 never started: no worker took its input.
    assert [turn["started_at"] is None for turn in shown["turns"]] == [False, True]
    assert [event["type"] for event in shown["events"]].count("run.started") == 1
    assert len(_fixture_turns(runs_env, run_id)) == 1
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "stopped", "run_stopped"),
    ]


def test_restart_after_stop_before_the_check_settles_stopped(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed while a stopped resumed run waits for its checkout check
    leaves the run for the next start, which settles it stopped with no
    snapshot: the revision and `latest` stay the first turn's, and a later
    resume checks the checkout and runs."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    gated, observer, _ = _gated(run_daemon, runs_env, tmp_path, "hold_resume_check")
    queued = _resume(runs_env, run_id, P2)
    assert queued.returncode == 0, _cli_output(queued)
    _wait_for_observer_line(observer, {"fault": "hold_resume_check"})
    stopper = None
    try:
        stopper = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
        _wait_for_run_state(runs_env, run_id, frozenset({"stopping"}))
        _crash(gated)
        # The stop committed; with its daemon gone it reports the run as it
        # left it, and the next start settles it.
        left = _finish_cli(stopper)
    except BaseException:
        _end_cli_if_running(stopper)
        raise
    assert json.loads(left.stdout)["state"] == "stopping", _cli_output(left)
    _start(run_daemon, runs_env)

    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("stopped", True), shown
    _assert_first_revision_kept(runs_env, run_id, first)
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "stopped", "run_stopped"),
    ], shown

    again = _resume(runs_env, run_id, P3, "--wait")
    assert again.returncode == 0, _cli_output(again)
    assert json.loads(again.stdout)["state"] == "completed", again.stdout
    assert len(_fixture_turns(runs_env, run_id)) == 2
