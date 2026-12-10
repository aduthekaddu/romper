"""Each turn's snapshot ref, and `latest`, follow the committed rows.

A resumed turn publishes `snapshots/<seq>` and moves `latest` from the
revision the run last verified. When its snapshot is refused, its settle
fails, or its daemon dies between the publish and the commit, the refs end up
naming what the committed rows say: the earlier turn's revision stays the
run's, and no ref names a snapshot no row claims.
"""

import json
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _fault_launcher,
    _git_store,
    _observer_lines,
    _run_id_args,
    _wait_for_run_state,
)
from test_runs_resume_e2e import (
    P1,
    P2,
    _completed_run,
    _missing_ref,
    _resume,
    _run_row,
    _shown,
    _snapshot_ref,
)

pytest_plugins = ["test_runs_core_e2e"]

LATEST_REF = "refs/romper/latest"
FIRST_TURN_REF = "refs/romper/snapshots/1"
SECOND_TURN_REF = "refs/romper/snapshots/2"
RECOVERY_WAIT_SECONDS = 60.0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    daemon: RunDaemon = run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


def _settled_first_turn(runs_env: LocalRunsEnv, run_daemon) -> dict[str, object]:
    """One completed turn, with the daemon that ran it stopped again."""
    served = _start(run_daemon, runs_env)
    first = _completed_run(runs_env, P1)
    assert served.stop() == 0, served.output()
    return first


def _gated(
    run_daemon, runs_env: LocalRunsEnv, tmp_path: Path, fault: str
) -> tuple[RunDaemon, Path]:
    observer = tmp_path / f"{fault}.jsonl"
    return _start(run_daemon, runs_env, launcher=_fault_launcher(fault, observer)), (
        observer
    )


def _assert_first_turn_is_the_run(
    runs_env: LocalRunsEnv, run_id: str, first: dict[str, object]
) -> None:
    """The run still names the first turn's revision, `latest` names it too,
    and no ref names the second turn's snapshot."""
    row = _run_row(runs_env, run_id)
    assert (row["revision_sha"], row["tree_sha"]) == (
        first["revision_sha"],
        first["tree_sha"],
    ), row
    assert _snapshot_ref(runs_env, run_id, LATEST_REF) == first["revision_sha"]
    assert _snapshot_ref(runs_env, run_id, FIRST_TURN_REF) == first["revision_sha"]
    assert _missing_ref(runs_env, run_id, SECOND_TURN_REF)


def test_turn_two_snapshot_refusal_keeps_turn_one_revision(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A second turn whose checkout cannot be captured safely fails the run
    closed, and the first turn's revision stays the run's."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    _, observer = _gated(run_daemon, runs_env, tmp_path, "capture_create_fifo")

    refused = _resume(runs_env, run_id, P2, "--wait")
    assert refused.returncode == 1, _cli_output(refused)
    assert json.loads(refused.stdout)["error"] == "snapshot_unsafe", refused.stdout
    assert [line["calls"] for line in _observer_lines(observer)] == [1]
    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
        "failed",
        "failed",
        False,
    ), shown
    assert [(turn["state"], turn["reason"]) for turn in shown["turns"]] == [
        ("completed", None),
        ("failed", "snapshot_unsafe"),
    ], shown
    _assert_first_turn_is_the_run(runs_env, run_id, first)


def test_settle_failure_restores_latest_from_committed_row(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A second turn whose settle fails after its refs moved puts `latest` back
    on the revision the committed row names, and removes its own ref."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    _, observer = _gated(run_daemon, runs_env, tmp_path, "publish_then_raise")

    failed = _resume(runs_env, run_id, P2, "--wait")
    assert failed.returncode == 1, _cli_output(failed)
    assert json.loads(failed.stdout)["error"] == "store_unavailable", failed.stdout
    assert _observer_lines(observer) == [{"fault": "publish_then_raise"}]
    shown = _shown(runs_env, run_id)
    assert shown["state"] == "failed", shown
    _assert_first_turn_is_the_run(runs_env, run_id, first)


def test_publish_from_a_moved_latest_moves_nothing(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """`latest` moves only from the revision the turn read. A `latest` that
    moved since then is never written over: the publish fails, the run fails
    closed, and no ref names the second turn's snapshot."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    _, observer = _gated(run_daemon, runs_env, tmp_path, "move_latest_before_publish")

    failed = _resume(runs_env, run_id, P2, "--wait")
    assert failed.returncode == 1, _cli_output(failed)
    [moved] = _observer_lines(observer)
    assert moved["fault"] == "move_latest_before_publish", moved
    assert _snapshot_ref(runs_env, run_id, LATEST_REF) == moved["latest"]
    assert moved["latest"] != first["revision_sha"], moved
    assert _missing_ref(runs_env, run_id, SECOND_TURN_REF)
    row = _run_row(runs_env, run_id)
    assert (row["state"], row["revision_sha"]) == ("failed", first["revision_sha"])


def test_crash_after_refs_move_reconciles_from_the_committed_row(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after a second turn moved `snapshots/2` and `latest` and
    before its settle committed leaves refs no row names. The next start puts
    them back on the committed rows first, then captures and settles the turn,
    so the final refs match the rows and `latest` builds on the first turn."""
    first = _settled_first_turn(runs_env, run_daemon)
    run_id = str(first["run_id"])
    observer = tmp_path / "sigkill-after-publish.jsonl"
    killed: RunDaemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("sigkill_after_publish", observer),
    )
    assert killed.notify == "READY=1", killed.output()
    queued = _resume(runs_env, run_id, P2)
    assert queued.returncode == 0, _cli_output(queued)
    assert killed.proc.wait(timeout=RECOVERY_WAIT_SECONDS) == -9, killed.output()
    assert _observer_lines(observer) == [{"fault": "sigkill_after_publish"}]
    row = _run_row(runs_env, run_id)
    assert (row["state"], row["revision_sha"]) == ("running", first["revision_sha"])
    orphan = _snapshot_ref(runs_env, run_id, SECOND_TURN_REF)
    assert (
        _snapshot_ref(runs_env, run_id, LATEST_REF) == orphan != first["revision_sha"]
    )

    _start(run_daemon, runs_env)
    shown = _wait_for_run_state(
        runs_env,
        run_id,
        frozenset({"interrupted", "failed"}),
        timeout=RECOVERY_WAIT_SECONDS,
    )
    assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
        "interrupted",
        "verified",
        True,
    ), shown
    revision = str(shown["revision_sha"])
    assert revision != first["revision_sha"], shown
    assert _snapshot_ref(runs_env, run_id, LATEST_REF) == revision
    assert _snapshot_ref(runs_env, run_id, SECOND_TURN_REF) == revision
    assert _snapshot_ref(runs_env, run_id, FIRST_TURN_REF) == first["revision_sha"]
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    parent = _git_store(runs_env, snapshots_git, "rev-parse", f"{revision}^").strip()
    assert parent == first["revision_sha"]
    diff = runs_env.run_cli(
        *_run_id_args(runs_env, "diff", run_id), timeout=CLI_TIMEOUT_SECONDS
    )
    assert diff.returncode == 0, _cli_output(diff)
