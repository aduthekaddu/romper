"""Graceful shutdown: SIGTERM settles the runs the daemon owns, then it exits.

The daemon applies the same rule table here as a restart applies after a crash
(invariant 5), so these tests assert the same rows as
`tests/test_runs_recovery_e2e.py` and compare the two endings directly.
"""

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, SHUTDOWN_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    FIXTURE_PARTIAL_FILE,
    STUBBORN_HOLD,
    LocalRunsEnv,
    _cleanup_test_popen,
    _cli_output,
    _cli_payload,
    _create_args,
    _fault_launcher,
    _finish_cli,
    _git_store,
    _kill_leftover_group,
    _observer_lines,
    _ref_exists,
    _seed_hold_scratch_repo,
    _spawn_cli,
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
# Long enough for a create to commit while its daemon is held, and short of
# the store's busy wait, which a create blocked on the write lock outlasts.
CREATE_COMMIT_WAIT_SECONDS = 3.0
# What a stop gets when the fault driver has shortened its budget to 5 s: long
# enough to cover a slow host, far short of the 60 s hold it is racing.
BUDGET_EXIT_SECONDS = 20.0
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
    queued run waits, untouched, for the next daemon to claim it, and so does
    a run claimed as the stop arrived, because no worker ever started."""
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

    for run_id in (queued_id, claimed_id):
        waiting = _show(runs_env, run_id)
        assert waiting["state"] == "queued", waiting
        assert waiting["snapshot_status"] == "pending", waiting
        assert [event["type"] for event in waiting["events"]] == ["run.queued"], waiting
        assert not _run_dir(runs_env, run_id).exists(), "nothing was built for it"
    # Nothing was settled, so the stop recorded no settlement either.
    assert _recovery_records(runs_env) == []

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    for run_id in (queued_id, claimed_id):
        ran = _wait_for_run_state(
            runs_env, run_id, frozenset({"completed"}), timeout=RECOVERY_WAIT_SECONDS
        )
        assert ran["snapshot_status"] == "verified", ran


def test_sigterm_exits_in_budget_with_a_run_thread_still_held(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A run thread stuck in its capture does not hold the stop up: the daemon
    exits 0 inside the budget and leaves that run active for the next start,
    which settles it with the same table (invariant 5)."""
    observer = tmp_path / "hold-each-capture.jsonl"
    release = tmp_path / "release-capture"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_each_capture", observer, release),
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-HELD-THREAD")
    # The worker has finished its turn, and its thread is held in the capture.
    _wait_for_observer_line(observer, {"fault": "hold_each_capture", "calls": 1})
    assert _row(runs_env, run_id)["state"] == "running", _row(runs_env, run_id)

    began = time.monotonic()
    assert gated.stop() == 0, gated.output()
    assert time.monotonic() - began < PROMPT_SHUTDOWN_SECONDS, gated.output()
    gated.wait_for_notify("STOPPING=1")
    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["revision_sha"] is None, row

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert _latest_ref(runs_env, run_id) == payload["revision_sha"]


def test_sigterm_keeps_the_lock_while_a_run_thread_can_still_write(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop gives `state/daemon.lock` back only once no thread of its daemon
    can write to a run. While one thread is held in its capture, the root still
    has an owner: a second daemon is refused `daemon_running`, so nothing
    recovers a row that thread is about to commit (invariant 5, B8)."""
    observer = tmp_path / "hold-capture-and-exit.jsonl"
    release = tmp_path / "release"
    exit_gate = release.with_name(f"{release.name}.exit")
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_capture_and_exit", observer, release),
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-LOCK-HELD")
    # The worker has finished its turn, and its thread is held in the capture,
    # one call short of committing the run.
    _wait_for_observer_line(
        observer, {"fault": "hold_capture_and_exit", "step": "capture"}
    )

    os.kill(gated.proc.pid, signal.SIGTERM)
    gated.wait_for_notify("STOPPING=1")
    # The stop has settled what it owned and decided about its lock. The run's
    # own thread is still in its capture.
    _wait_for_observer_line(
        observer, {"fault": "hold_capture_and_exit", "step": "served", "code": 0}
    )
    assert gated.proc.poll() is None, gated.output()

    second = _start(run_daemon, runs_env)
    assert second.notify is None, second.output()
    assert second.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 1, second.output()
    assert json.loads(second.stdout())["error"] == "daemon_running", second.output()
    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["revision_sha"] is None, row
    assert _recovery_records(runs_env) == [], "a second daemon settled a held run"

    # The daemon keeps the store's write lock to its exit as well, so a create
    # that finds the lock held cannot commit while the process lives, and
    # once it ends, probes a free lock and stores nothing (Q5).
    creator = _spawn_cli(runs_env, _create_args(runs_env, "SYNTHETIC-HELD-EXIT"))
    try:
        deadline = time.monotonic() + CREATE_COMMIT_WAIT_SECONDS
        while creator.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        # The lock goes with the process, so the next daemon serves this root
        # and settles the run by the same table.
        exit_gate.touch()
        created = _finish_cli(creator)
    finally:
        exit_gate.touch()
        if creator.poll() is None:
            _cleanup_test_popen(creator)
    assert gated.proc.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS) == 0, gated.output()
    refused = json.loads(created.stdout).get("error")
    assert refused == "daemon_unavailable", _cli_output(created)
    third = _start(run_daemon, runs_env)
    assert third.notify == "READY=1", third.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert _latest_ref(runs_env, run_id) == payload["revision_sha"]


def test_sigterm_during_recovery_reports_stopping_without_finishing_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that arrives while a start is recovering ends that pass: the
    daemon reports STOPPING=1 without recovering the runs it will never
    serve, and its budget starts there."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_ids = [
        _start_background_run(runs_env, f"SYNTHETIC-SHUTDOWN-IN-RECOVERY-{index}")
        for index in range(2)
    ]
    pids = [_wait_for_hold_ready(runs_env, run_id) for run_id in run_ids]
    for run_id in run_ids:
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    os.kill(first.proc.pid, signal.SIGKILL)
    first.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    for group in pids:
        assert _wait_group_gone(group, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "hold-each-capture.jsonl"
    release = tmp_path / "release-capture"
    second = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_each_capture", observer, release),
        expect_ready=False,
    )
    _wait_for_observer_line(observer, {"fault": "hold_each_capture", "calls": 1})
    os.kill(second.proc.pid, signal.SIGTERM)
    # Let the first run's recovery finish. The capture of the second run is
    # held until this test releases it below, so a stop that waited for the
    # rest of the recovery pass could not report STOPPING=1 here at all.
    release.with_name(f"{release.name}.1").touch()
    second.wait_for_notify("STOPPING=1", timeout=CLI_TIMEOUT_SECONDS)
    # Readiness never came: this daemon served nothing.
    assert second.notified == ["STOPPING=1"], second.output()

    release.with_name(f"{release.name}.2").touch()
    assert second.proc.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS) == 0, second.output()
    for run_id in run_ids:
        payload = _show(runs_env, run_id)
        assert payload["state"] == "interrupted", payload
        assert payload["snapshot_status"] == "verified", payload


def _crashed_run_with_a_worktree_to_capture(runs_env: LocalRunsEnv, run_daemon) -> str:
    """A run left active by a dead daemon, with work on disk, so the next
    start has a worktree to capture for it."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-IN-CAPTURE")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    os.kill(first.proc.pid, signal.SIGKILL)
    first.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []
    return run_id


def test_sigterm_reports_stopping_while_a_capture_still_runs(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop reports STOPPING=1 when it is asked to stop, not when the daemon
    next comes up for air. A capture of the start this stop interrupted is
    still running here, and the report does not wait for it: the unit's stop
    timeout runs from the signal, so what the daemon reports has to as well."""
    run_id = _crashed_run_with_a_worktree_to_capture(runs_env, run_daemon)

    observer = tmp_path / "hold-each-capture.jsonl"
    release = tmp_path / "release-capture"
    second = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_each_capture", observer, release),
        expect_ready=False,
    )
    _wait_for_observer_line(observer, {"fault": "hold_each_capture", "calls": 1})
    os.kill(second.proc.pid, signal.SIGTERM)
    second.wait_for_notify("STOPPING=1", timeout=CLI_TIMEOUT_SECONDS)
    assert second.notified == ["STOPPING=1"], second.output()
    # Nothing has been settled: the capture this stop interrupted is still
    # held, and this daemon never served.
    assert _row(runs_env, run_id)["state"] == "running", _row(runs_env, run_id)
    assert _recovery_records(runs_env) == []

    release.with_name(f"{release.name}.1").touch()
    assert second.proc.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS) == 0, second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload


def test_sigterm_exits_in_budget_while_a_capture_outlasts_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A capture that outlasts the whole budget does not hold the stop past it.

    One capture waits on a worker's files, a walker and several git calls, and
    no sum of their own limits fits a 60 s budget. So the budget is what ends
    the stop: the daemon exits 0 inside it and leaves the run it did not
    settle active for the next start, which settles it by the same table
    (invariant 5). The gate here shortens the budget and holds the capture
    past it.
    """
    run_id = _crashed_run_with_a_worktree_to_capture(runs_env, run_daemon)

    observer = tmp_path / "hold-capture-past-budget.jsonl"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_capture_past_budget", observer),
        expect_ready=False,
    )
    _wait_for_observer_line(observer, {"fault": "hold_capture_past_budget", "calls": 1})
    began = time.monotonic()
    os.kill(gated.proc.pid, signal.SIGTERM)
    try:
        code: int | None = gated.proc.wait(timeout=BUDGET_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        code = None
    assert code == 0, (
        f"the stop did not finish inside {BUDGET_EXIT_SECONDS} s: {gated.output()}"
    )
    assert time.monotonic() - began < BUDGET_EXIT_SECONDS, gated.output()
    gated.wait_for_notify("STOPPING=1")

    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["revision_sha"] is None, row
    assert _recovery_records(runs_env) == [], "a stop out of budget settled a run"

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert _latest_ref(runs_env, run_id) == payload["revision_sha"]


def test_sigterm_kills_a_worker_that_ignores_cancel(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that ignores every hint to leave is killed by its own run
    thread, so the stop still settles the run and exits 0."""
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    try:
        served = _start(run_daemon, runs_env)
        assert served.notify == "READY=1", served.output()
        run_id = _start_background_run(runs_env, "SYNTHETIC-SHUTDOWN-STUBBORN")
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
        # The worker outlives a SIGTERM of its own, so only a kill ends it.
        assert _wait_group_gone(pids, timeout=1.0) != [], pids

        began = time.monotonic()
        assert served.stop() == 0, served.output()
        assert time.monotonic() - began < PROMPT_SHUTDOWN_SECONDS, served.output()
        assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == [], (
            f"the stubborn worker group {pids} outlived the stop"
        )
        payload = _show(runs_env, run_id)
        assert payload["state"] == "interrupted", payload
        assert payload["snapshot_status"] == "verified", payload
        assert payload["resumable"] is True, payload
        assert _latest_ref(runs_env, run_id) == payload["revision_sha"]
    finally:
        _kill_leftover_group(pids)


@pytest.mark.parametrize("held_at", ["worker", "final_capture"])
def test_sigterm_and_crash_settle_runs_the_same_way(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, held_at: str
) -> None:
    """Invariant 5: one rule table serves both endings. The same running run,
    held in its worker's turn or in the capture after a finished turn, and
    ended by SIGTERM or by SIGKILL and a restart, leaves the same row and the
    same daemon audit record. A turn that finished but had not committed when
    the stop came is not completed by the stop."""
    prompt = "SYNTHETIC-SHUTDOWN-SAME-RULES"
    if held_at == "worker":
        _seed_hold_scratch_repo(runs_env)

    def held_run(name: str) -> tuple[RunDaemon, str, dict[str, int] | None]:
        observer = tmp_path / f"{name}.jsonl"
        served = _start(
            run_daemon,
            runs_env,
            launcher=(
                _fault_launcher("hold_capture_until_stop", observer)
                if held_at == "final_capture"
                else ()
            ),
        )
        assert served.notify == "READY=1", served.output()
        run_id = _start_background_run(runs_env, prompt)
        pids = None
        if held_at == "worker":
            pids = _wait_for_hold_ready(runs_env, run_id)
        else:
            _wait_for_observer_line(observer, {"fault": "hold_capture_until_stop"})
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
        return served, run_id, pids

    first, stopped_id, stopped_pids = held_run("sigterm")
    assert first.stop() == 0, first.output()
    if stopped_pids is not None:
        assert _wait_group_gone(stopped_pids, timeout=CLI_TIMEOUT_SECONDS) == []

    second, crashed_id, crashed_pids = held_run("sigkill")
    os.kill(second.proc.pid, signal.SIGKILL)
    second.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    if crashed_pids is not None:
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
    assert [
        (record["action"], record["run_id"], record["outcome"])
        for record in _recovery_records(runs_env)
    ] == [
        ("recover", stopped_id, "interrupted"),
        ("recover", crashed_id, "interrupted"),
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
