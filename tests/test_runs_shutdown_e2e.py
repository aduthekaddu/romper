"""Graceful shutdown: SIGTERM settles the runs the daemon owns, then it exits.

The daemon applies the same rule table here as a restart applies after a crash
(invariant 5), so these tests assert the same rows as
`tests/test_runs_recovery_e2e.py` and compare the two endings directly.
"""

import json
import os
import signal
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, SHUTDOWN_TIMEOUT_SECONDS
from test_runs_core_e2e import (
    FIXTURE_PARTIAL_FILE,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_args,
    _fault_launcher,
    _git_store,
    _observer_lines,
    _ref_exists,
    _seed_hold_scratch_repo,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_observer_line,
    _wait_for_run_state,
    _wait_group_gone,
)
from test_runs_recovery_e2e import (
    LATEST_REF,
    RECOVERY_WAIT_SECONDS,
    _finished_event,
    _recovery_records,
    _row,
    _run_dir,
    _show,
    _start,
)

pytest_plugins = ["test_runs_core_e2e"]

# A shutdown that settles one held run has nothing to wait for but the worker
# and one snapshot, so it must not come near the 60 s budget.
PROMPT_SHUTDOWN_SECONDS = 30.0
# What a row records about one particular run, rather than about its ending.
VOLATILE_COLUMNS = frozenset(
    {
        "run_id",
        "worktree",
        "created_at",
        "started_at",
        "finished_at",
        # Two snapshots of the same work still differ: the commit carries its
        # own timestamp, and the fixture writes its own pids into the worktree.
        "revision_sha",
        "tree_sha",
    }
)


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemon and ends it with a signal."""
    return unserved_runs_env


def _snapshots_git(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return _run_dir(runs_env, run_id) / "snapshots.git"


def _latest_ref(runs_env: LocalRunsEnv, run_id: str) -> str:
    return _git_store(
        runs_env, _snapshots_git(runs_env, run_id), "rev-parse", "--verify", LATEST_REF
    ).strip()


def _ending(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """One row without the parts that name the run instead of its ending."""
    return {
        key: value
        for key, value in _row(runs_env, run_id).items()
        if key not in VOLATILE_COLUMNS
    }


def test_sigterm_interrupts_running_run_and_exits_zero(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A run still running when its daemon is asked to stop settles
    interrupted with a verified snapshot of the worker's partial work. The
    daemon reports STOPPING=1, releases its lock and exits 0."""
    _seed_hold_scratch_repo(runs_env)
    served = _start(run_daemon, runs_env)
    assert served.notify == "READY=1", served.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-RUNNING")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))

    began = time.monotonic()
    assert served.stop() == 0, served.output()
    assert time.monotonic() - began < PROMPT_SHUTDOWN_SECONDS, served.output()
    served.wait_for_notify("STOPPING=1")
    assert served.notified == ["READY=1", "STOPPING=1"], served.output()
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    revision = payload["revision_sha"]
    assert isinstance(revision, str), payload
    assert _latest_ref(runs_env, run_id) == revision
    listed = _git_store(
        runs_env, _snapshots_git(runs_env, run_id), "ls-tree", "--name-only", revision
    )
    assert FIXTURE_PARTIAL_FILE in listed.split(), listed
    assert _finished_event(payload) == {
        "status": "interrupted",
        "turn_seq": 1,
        "snapshot_status": "verified",
        "revision_sha": revision,
        "tree_sha": payload["tree_sha"],
    }
    records = _recovery_records(runs_env)
    assert [(record["action"], record["outcome"]) for record in records] == [
        ("recover", "interrupted")
    ], records

    # The daemon released the lock before it exited, so nothing owns this root.
    refused, error = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-SHUTDOWN-AFTER")
    )
    assert refused.returncode == 1, _cli_output(refused)
    assert error["error"] == "daemon_unavailable", error


def test_sigterm_leaves_queued_runs_for_next_start(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop claims nothing more and settles nothing that never started: a
    queued run waits, untouched, for the next daemon to claim it."""
    observer = tmp_path / "hold-after-claim.jsonl"
    release = tmp_path / "release-the-claim"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_after_claim", observer, release),
    )
    assert gated.notify == "READY=1", gated.output()
    claimed_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-CLAIMED")
    _wait_for_observer_line(
        observer, {"fault": "hold_after_claim", "run_id": claimed_id}
    )
    queued_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-QUEUED")
    assert _row(runs_env, queued_id)["state"] == "queued", _row(runs_env, queued_id)

    os.kill(gated.proc.pid, signal.SIGTERM)
    # The gate holds the claim in the daemon's own loop, which reads no flag.
    # Let the handler run before releasing it, so the loop sees the stop.
    time.sleep(0.5)
    release.touch()
    assert gated.proc.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS) == 0, gated.output()
    gated.wait_for_notify("STOPPING=1")

    queued = _show(runs_env, queued_id)
    assert queued["state"] == "queued", queued
    assert queued["snapshot_status"] == "pending", queued
    assert [event["type"] for event in queued["events"]] == ["run.queued"], queued
    assert not _run_dir(runs_env, queued_id).exists(), "nothing was built for it"

    # The claimed run never reached a ready worktree, so the table fails it.
    claimed = _show(runs_env, claimed_id)
    assert claimed["state"] == "failed", claimed
    assert claimed["snapshot_status"] == "failed", claimed
    assert claimed["resumable"] is False, claimed
    assert _finished_event(claimed) == {
        "status": "failed",
        "turn_seq": 1,
        "reason": "daemon_stopping",
        "snapshot_status": "failed",
    }
    assert [record["outcome"] for record in _recovery_records(runs_env)] == ["failed"]

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    ran = _wait_for_run_state(
        runs_env, queued_id, frozenset({"completed"}), timeout=RECOVERY_WAIT_SECONDS
    )
    assert ran["snapshot_status"] == "verified", ran


def test_sigterm_and_crash_settle_runs_the_same_way(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """Invariant 5: one rule table serves both endings. The same held run,
    ended by SIGTERM or by SIGKILL and a restart, leaves the same row."""
    _seed_hold_scratch_repo(runs_env)
    prompt = "SYNTHETIC-SHUTDOWN-SAME-RULES"

    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    stopped_id = _start_background_run(runs_env, prompt)
    stopped_pids = _wait_for_hold_ready(runs_env, stopped_id)
    _wait_for_run_state(runs_env, stopped_id, frozenset({"running"}))
    assert first.stop() == 0, first.output()
    assert _wait_group_gone(stopped_pids, timeout=CLI_TIMEOUT_SECONDS) == []

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    crashed_id = _start_background_run(runs_env, prompt)
    crashed_pids = _wait_for_hold_ready(runs_env, crashed_id)
    _wait_for_run_state(runs_env, crashed_id, frozenset({"running"}))
    os.kill(second.proc.pid, signal.SIGKILL)
    second.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    assert _wait_group_gone(crashed_pids, timeout=CLI_TIMEOUT_SECONDS) == []
    third = _start(run_daemon, runs_env)
    assert third.notify == "READY=1", third.output()

    assert _ending(runs_env, stopped_id) == _ending(runs_env, crashed_id)
    stopped, crashed = _show(runs_env, stopped_id), _show(runs_env, crashed_id)
    assert stopped["state"] == "interrupted", stopped
    assert stopped["resumable"] is True, stopped
    for payload in (stopped, crashed):
        event = _finished_event(payload)
        del event["revision_sha"], event["tree_sha"]
        assert event == {
            "status": "interrupted",
            "turn_seq": 1,
            "snapshot_status": "verified",
        }
    assert _latest_ref(runs_env, stopped_id) == stopped["revision_sha"]
    assert _latest_ref(runs_env, crashed_id) == crashed["revision_sha"]
    assert [record["outcome"] for record in _recovery_records(runs_env)] == [
        "interrupted",
        "interrupted",
    ]


def test_sigterm_after_a_settle_commit_keeps_the_committed_run(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Cleanup after a commit decides from the committed row (#51). A stop that
    arrives between a run's settle commit and that cleanup leaves the run
    completed, with the refs the settle published."""
    observer = tmp_path / "sigterm-after-settle.jsonl"
    served = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("sigterm_after_settle", observer),
    )
    assert served.notify == "READY=1", served.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-POST-COMMIT")
    _wait_for_observer_line(
        observer, {"fault": "sigterm_after_settle", "run_id": run_id}
    )
    assert served.proc.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS) == 0, served.output()

    payload = _show(runs_env, run_id)
    assert payload["state"] == "completed", payload
    assert payload["snapshot_status"] == "verified", payload
    revision = payload["revision_sha"]
    assert isinstance(revision, str), payload
    assert _ref_exists(runs_env, _snapshots_git(runs_env, run_id), LATEST_REF), (
        f"the completed run lost the refs its settle published: {revision}"
    )
    assert _latest_ref(runs_env, run_id) == revision
    assert _finished_event(payload)["status"] == "completed"
    # The run settled itself, so the shutdown had nothing left to settle.
    assert _recovery_records(runs_env) == []


def test_sigterm_settle_that_fails_after_publishing_stages_no_ref(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A shutdown settle that fails after publishing its refs clears them and
    leaves the run active, so no caller sees an unsettled snapshot. The next
    start settles the run with the same table."""
    _seed_hold_scratch_repo(runs_env)
    observer = tmp_path / "publish-then-raise.jsonl"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("publish_then_raise", observer),
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-PUBLISH-RAISE")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))

    assert gated.stop() == 1, gated.output()
    assert json.loads(gated.stdout())["error"] == "store_unavailable", gated.output()
    assert _observer_lines(observer) == [{"fault": "publish_then_raise"}]
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["snapshot_status"] == "pending", row
    assert row["revision_sha"] is None, row
    assert not _ref_exists(runs_env, _snapshots_git(runs_env, run_id), LATEST_REF)

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    assert _latest_ref(runs_env, run_id) == payload["revision_sha"]
