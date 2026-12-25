"""Crash recovery: a restarted run daemon settles what the dead one owned."""

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    FIXTURE_HOLD_MARKER,
    FIXTURE_PARTIAL_FILE,
    STUBBORN_HOLD,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _git_store,
    _is_sha40,
    _json_payload,
    _kill_leftover_group,
    _observer_lines,
    _read_audit_records,
    _read_runs_table,
    _ref_exists,
    _run_git,
    _run_git_bytes,
    _run_id_args,
    _seed_hold_scratch_repo,
    _spawn_cli,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_observer_line,
    _wait_for_run_state,
    _wait_group_gone,
)
from test_runs_daemon_e2e import _build_store, _held_daemon_lock

from romper.runs import daemon as daemon_mod

pytest_plugins = ["test_runs_core_e2e"]

LATEST_REF = "refs/romper/latest"
SENTINEL = "SYNTHETIC-OUTSIDE-SECRET"
RECOVERY_WAIT_SECONDS = 60.0
# How long a stop that can commit gets to commit. A stop held off by a settle's
# own write transaction waits this long instead, which is the point of the test
# that uses it.
STOP_COMMIT_SECONDS = 2.0
# Longer than the one-second budget the fault driver gives a stop.
EXPIRED_BUDGET_WAIT_SECONDS = 2.0
# The fault's budget plus its hard stop grace, with room for a loaded host.
HARD_STOP_WAIT_SECONDS = 15.0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemon, crashes it, and starts another."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    return run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)


def _crash(served: RunDaemon) -> None:
    """Crash one daemon: SIGKILL its exact PID, never a pattern."""
    assert served.proc.poll() is None, served.output()
    os.kill(served.proc.pid, signal.SIGKILL)
    served.proc.wait(timeout=CLI_TIMEOUT_SECONDS)


def _run_dir(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return runs_env.state_dir / "runs" / run_id


def _row(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    rows = [
        row
        for row in _read_runs_table(runs_env.state_dir / "runs.sqlite3")
        if row["run_id"] == run_id
    ]
    assert len(rows) == 1, rows
    return rows[0]


def _show(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    result, payload = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert result.returncode == 0, _cli_output(result)
    return payload


def _finished_event(payload: dict[str, object]) -> dict[str, object]:
    events = payload["events"]
    assert isinstance(events, list) and events, payload
    last = events[-1]
    assert isinstance(last, dict) and last["type"] == "run.finished", events
    body = last["payload"]
    assert isinstance(body, dict), last
    return body


def _recovery_records(runs_env: LocalRunsEnv) -> list[dict[str, object]]:
    _, records = _read_audit_records(runs_env.audit_log)
    return [record for record in records if record.get("actor") == "daemon"]


def _all_objects(runs_env: LocalRunsEnv, snapshots_git: Path) -> bytes:
    return _run_git_bytes(
        runs_env.local_root,
        "--git-dir",
        str(snapshots_git),
        "cat-file",
        "--batch-all-objects",
        "--batch",
        ceiling=runs_env.local_root,
    )


def test_restart_interrupts_running_run_with_verified_snapshot(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A run still running when its daemon dies becomes interrupted with a
    verified snapshot of the worker's partial work, and can resume."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-RUNNING")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))

    _crash(first)
    # The worker reads EOF on its stdin when the daemon's pipe closes, so it
    # drains its own child and exits. That frees the run's worker lock.
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()

    # Recovery runs before READY=1, so the run is already settled.
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    revision = payload["revision_sha"]
    assert isinstance(revision, str), payload

    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert (
        _git_store(runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF).strip()
        == revision
    )
    listed = _git_store(runs_env, snapshots_git, "ls-tree", "--name-only", revision)
    assert FIXTURE_PARTIAL_FILE in listed.split(), listed
    assert _finished_event(payload) == {
        "status": "interrupted",
        "turn_seq": 1,
        "cancelled_turns": [],
        "snapshot_status": "verified",
        "revision_sha": revision,
        "tree_sha": payload["tree_sha"],
    }
    records = _recovery_records(runs_env)
    assert [record["action"] for record in records] == ["recover"], records
    assert records[0]["run_id"] == run_id, records
    assert records[0]["outcome"] == "interrupted", records
    assert records[0]["repo"] == "scratch", records


def test_restart_fails_run_that_died_before_worktree_ready(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A run whose daemon died before its worktree was ready has nothing to
    snapshot, so it fails and cannot resume."""
    observer = tmp_path / "hold-after-claim.jsonl"
    never = tmp_path / "release-that-never-appears"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_after_claim", observer, never),
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-STARTING")
    _wait_for_observer_line(observer, {"fault": "hold_after_claim", "run_id": run_id})
    _wait_for_run_state(runs_env, run_id, frozenset({"starting"}))
    assert _row(runs_env, run_id)["worktree_ready"] == 0, _row(runs_env, run_id)

    _crash(gated)
    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()

    payload = _show(runs_env, run_id)
    assert payload["state"] == "failed", payload
    assert payload["snapshot_status"] == "failed", payload
    assert payload["resumable"] is False, payload
    assert payload["revision_sha"] is None, payload
    assert payload["tree_sha"] is None, payload
    assert _finished_event(payload) == {
        "status": "failed",
        "turn_seq": 1,
        "cancelled_turns": [],
        "reason": "daemon_crashed",
        "snapshot_status": "failed",
    }
    assert not _run_dir(runs_env, run_id).exists(), "no workspace was ever built"
    assert [record["outcome"] for record in _recovery_records(runs_env)] == ["failed"]


def test_restart_settles_stopping_run_as_stopped(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that the dead daemon never served is honoured by the next one:
    the run snapshots and settles stopped."""
    _seed_hold_scratch_repo(runs_env)
    observer = tmp_path / "ignore-stop.jsonl"
    gated = _start(
        run_daemon, runs_env, launcher=_fault_launcher("ignore_stop", observer)
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-STOPPING")
    pids = _wait_for_hold_ready(runs_env, run_id)

    stop = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
    try:
        _wait_for_run_state(runs_env, run_id, frozenset({"stopping"}))
        _wait_for_observer_line(observer, {"fault": "ignore_stop"})
        _crash(gated)
        assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
        _kill_leftover_group(pids)
    assert stopped.returncode == 1, _cli_output(stopped)
    assert _json_payload(stopped)["error"] == "worker_unavailable"

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "stopped", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    revision = payload["revision_sha"]
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert (
        _git_store(runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF).strip()
        == revision
    )
    assert _finished_event(payload)["status"] == "stopped"
    assert [record["outcome"] for record in _recovery_records(runs_env)] == ["stopped"]


def test_restart_fails_closed_on_unsafe_recovery_snapshot(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A worktree that cannot be snapshotted safely fails the run and
    publishes nothing."""
    _seed_hold_scratch_repo(runs_env)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text(f"{SENTINEL}\n", encoding="utf-8")
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-UNSAFE")
    pids = _wait_for_hold_ready(runs_env, run_id)

    worktree = _run_dir(runs_env, run_id) / "worktree"
    (worktree / "escape.txt").symlink_to(outside)

    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []
    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()

    payload = _show(runs_env, run_id)
    assert payload["state"] == "failed", payload
    assert payload["snapshot_status"] == "failed", payload
    assert payload["resumable"] is False, payload
    assert payload["revision_sha"] is None, payload
    assert _finished_event(payload) == {
        "status": "failed",
        "turn_seq": 1,
        "cancelled_turns": [],
        "reason": "snapshot_unsafe",
        "snapshot_status": "failed",
    }
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert not _ref_exists(runs_env, snapshots_git, LATEST_REF)
    assert SENTINEL.encode("utf-8") not in _all_objects(runs_env, snapshots_git)
    assert str(outside).encode("utf-8") not in _all_objects(runs_env, snapshots_git)


def test_restart_fails_a_run_whose_worker_is_still_alive(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that outlives its daemon still holds the run's worker lock, so
    the restart refuses to touch that worktree and fails the run."""
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    try:
        first = _start(run_daemon, runs_env)
        assert first.notify == "READY=1", first.output()
        run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-UNDRAINED")
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
        _crash(first)
        # The stubborn worker ignores every hint to leave, so it is still
        # running, and still holding the lock, when the next daemon starts.
        assert _wait_group_gone(pids, timeout=1.0) != []

        second = _start(run_daemon, runs_env)
        assert second.notify == "READY=1", second.output()
        payload = _show(runs_env, run_id)
        assert payload["state"] == "failed", payload
        assert payload["snapshot_status"] == "failed", payload
        assert payload["resumable"] is False, payload
        assert payload["revision_sha"] is None, payload
        assert _finished_event(payload) == {
            "status": "failed",
            "turn_seq": 1,
            "cancelled_turns": [],
            "reason": "worker_unavailable",
            "snapshot_status": "failed",
        }
        snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
        assert not _ref_exists(runs_env, snapshots_git, LATEST_REF)
        assert [record["outcome"] for record in _recovery_records(runs_env)] == [
            "failed"
        ]
        _run_git(
            runs_env.scratch_repo,
            "rm",
            FIXTURE_HOLD_MARKER,
            ceiling=runs_env.local_root,
        )
        _run_git(
            runs_env.scratch_repo,
            "commit",
            "-qm",
            "Remove hold marker for the next run",
            ceiling=runs_env.local_root,
        )
        waiting = _start_background_run(runs_env, "SYNTHETIC-WAITS-FOR-DRAIN")
        queued, waiting_run = _cli_payload(
            runs_env,
            [
                *_run_id_args(runs_env, "show", waiting),
                "--config",
                str(runs_env.config_path),
            ],
        )
        assert queued.returncode == 0, _cli_output(queued)
        assert waiting_run["state"] == "queued", waiting_run
        assert waiting_run["queue"]["blocked_by"] == "agent_limit", waiting_run

        _kill_leftover_group(pids)
        assert _wait_group_gone(pids) == []
        _wait_for_run_state(runs_env, waiting, frozenset({"completed"}))
    finally:
        _kill_leftover_group(pids)


def test_restart_fails_a_run_whose_run_directory_is_gone(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A run whose directory no longer exists has nothing to capture, so the
    restart fails it closed and serves the root. A refusal here would refuse
    every later start as well."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-NO-RUN-DIR")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []
    shutil.rmtree(_run_dir(runs_env, run_id))

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "failed", payload
    assert payload["snapshot_status"] == "failed", payload
    assert payload["resumable"] is False, payload
    assert payload["revision_sha"] is None, payload
    assert _finished_event(payload) == {
        "status": "failed",
        "turn_seq": 1,
        "cancelled_turns": [],
        "reason": "snapshot_unsafe",
        "snapshot_status": "failed",
    }
    assert [record["outcome"] for record in _recovery_records(runs_env)] == ["failed"]
    # The daemon serves the root it could not recover that run on. Every run
    # of this repository holds its turn open, so reaching its worker is as far
    # as the control run goes.
    served = _start_background_run(runs_env, "SYNTHETIC-AFTER-NO-RUN-DIR")
    _wait_for_hold_ready(runs_env, served)
    running = _wait_for_run_state(runs_env, served, frozenset({"running"}))
    assert running["snapshot_status"] == "pending", running


def test_restart_settles_a_stop_that_arrives_while_it_captures(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits while recovery captures the worktree still decides
    the run: it settles stopped, not interrupted, and the stop exits 0."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-STOP-RACE")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "hold-each-capture.jsonl"
    release = tmp_path / "release-capture"
    stop: subprocess.Popen[str] | None = None
    _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_each_capture", observer, release),
        expect_ready=False,
    )
    try:
        # The daemon recovers before it reports ready, so it is held inside
        # the capture of this run and has decided nothing yet.
        _wait_for_observer_line(observer, {"fault": "hold_each_capture", "calls": 1})
        assert _row(runs_env, run_id)["state"] == "running", _row(runs_env, run_id)
        stop = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
        _wait_for_run_state(runs_env, run_id, frozenset({"stopping"}))
    except BaseException:
        _end_cli_if_running(stop)
        raise
    finally:
        release.with_name(f"{release.name}.1").touch()

    stopped = _finish_cli(stop)
    assert stopped.returncode == 0, _cli_output(stopped)
    payload = _json_payload(stopped)
    assert payload["run_id"] == run_id, payload
    assert payload["state"] == "stopped", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    shown = _show(runs_env, run_id)
    assert shown["state"] == "stopped", shown
    assert _finished_event(shown)["status"] == "stopped"
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert (
        _git_store(runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF).strip()
        == shown["revision_sha"]
    )
    assert [record["outcome"] for record in _recovery_records(runs_env)] == ["stopped"]


def _killed_after_publishing(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> tuple[str, str]:
    """A run whose recovery died between publishing its snapshot refs and
    committing the row that would have named them. Returns the run id and the
    published commit, which no row claims."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-STAGED-REF")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "sigkill-after-publish.jsonl"
    killed = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("sigkill_after_publish", observer),
    )
    assert killed.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == -9, killed.output()
    assert _observer_lines(observer) == [{"fault": "sigkill_after_publish"}]
    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["revision_sha"] is None, row
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    staged = _git_store(
        runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF
    ).strip()
    assert _is_sha40(staged), staged
    return run_id, staged


def test_restart_settles_a_run_whose_killed_recovery_left_refs(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Refs a killed settle left name a snapshot no row claims. The next start
    replaces them with the snapshot it settles, instead of failing the run on
    refs it cannot publish over."""
    run_id, _ = _killed_after_publishing(runs_env, run_daemon, tmp_path)

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert payload["resumable"] is True, payload
    revision = payload["revision_sha"]
    # The second capture of the same worktree can land on the same commit as
    # the killed one, inside the second its timestamp names, which is why the
    # refs have to be replaced rather than created.
    assert isinstance(revision, str), payload
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert (
        _git_store(runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF).strip()
        == revision
    )
    listed = _git_store(runs_env, snapshots_git, "ls-tree", "--name-only", revision)
    assert FIXTURE_PARTIAL_FILE in listed.split(), listed


def test_restart_clears_refs_a_killed_recovery_left_when_it_fails_closed(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """An unsafe worktree fails the run closed and leaves no latest ref, even
    when a killed settle had already published one."""
    run_id, _ = _killed_after_publishing(runs_env, run_daemon, tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text(f"{SENTINEL}\n", encoding="utf-8")
    (_run_dir(runs_env, run_id) / "worktree" / "escape.txt").symlink_to(outside)

    second = _start(run_daemon, runs_env)
    assert second.notify == "READY=1", second.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "failed", payload
    assert payload["snapshot_status"] == "failed", payload
    assert payload["resumable"] is False, payload
    assert payload["revision_sha"] is None, payload
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert not _ref_exists(runs_env, snapshots_git, LATEST_REF), (
        "a failed run kept the refs of a snapshot no row names"
    )
    assert SENTINEL.encode("utf-8") not in _all_objects(runs_env, snapshots_git)


def test_restart_fails_a_run_whose_stale_refs_it_cannot_clear(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Refs a killed settle left are refs no row may name. When git refuses to
    delete them, the run still fails closed, and the reason it records says the
    refs are still there instead of reading like a settle that cleaned up."""
    run_id, staged = _killed_after_publishing(runs_env, run_daemon, tmp_path)

    observer = tmp_path / "clear-refs-fails.jsonl"
    second = _start(
        run_daemon, runs_env, launcher=_fault_launcher("clear_refs_fails", observer)
    )
    assert second.notify == "READY=1", second.output()
    assert _observer_lines(observer) == [{"fault": "clear_refs_fails"}]

    payload = _show(runs_env, run_id)
    assert payload["state"] == "failed", payload
    assert payload["snapshot_status"] == "failed", payload
    assert payload["resumable"] is False, payload
    assert payload["revision_sha"] is None, payload
    assert _finished_event(payload) == {
        "status": "failed",
        "turn_seq": 1,
        "cancelled_turns": [],
        "reason": "snapshot_refs_stale",
        "snapshot_status": "failed",
    }
    assert [
        (record["outcome"], record.get("reason"))
        for record in _recovery_records(runs_env)
    ] == [("failed", "snapshot_refs_stale")]
    # The refs are still there, which is what that reason says about them.
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert (
        _git_store(runs_env, snapshots_git, "rev-parse", "--verify", LATEST_REF).strip()
        == staged
    )
    # No reader takes the revision they name: show reports none, and diff
    # refuses the run as unverified rather than reading the refs (Q4).
    assert staged not in json.dumps(payload), payload
    diffed, refused = _cli_payload(runs_env, _run_id_args(runs_env, "diff", run_id))
    assert diffed.returncode == 1, _cli_output(diffed)
    assert refused["error"] == "snapshot_unverified", refused
    assert staged not in diffed.stdout + diffed.stderr, _cli_output(diffed)


def test_recovery_records_the_one_outcome_its_row_takes(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """One settle writes one audit record, and that record names the state the
    row took.

    A stop can commit in the moment between what a settle decided and the
    guarded write that lands it, which sends the settle back to decide again. A
    settle that recorded its first decision would then say one run ended twice,
    in two different ways, and only one of them would be in the store.
    """
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-AUDIT-RACE")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "hold-after-recovery-audit.jsonl"
    release = tmp_path / "release-audit"
    stop: subprocess.Popen[str] | None = None
    second = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_after_recovery_audit", observer, release),
        expect_ready=False,
    )
    try:
        try:
            _wait_for_observer_line(
                observer,
                {
                    "fault": "hold_after_recovery_audit",
                    "outcome": "interrupted",
                    "run_id": run_id,
                },
            )
            stop = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
            # A stop that can commit here commits at once. One that cannot is
            # waiting on the settle's own write, which is what keeps the two
            # in step.
            time.sleep(STOP_COMMIT_SECONDS)
        finally:
            release.touch()
        assert second.read_notify(CLI_TIMEOUT_SECONDS) == "READY=1", second.output()
        # The stop's own answer depends on which side of the settle it landed
        # on, and either is allowed. What is not allowed is two endings for
        # one run.
        _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    row = _row(runs_env, run_id)
    assert row["state"] in {"interrupted", "stopped"}, row
    assert [
        (record["action"], record["outcome"]) for record in _recovery_records(runs_env)
    ] == [("recover", row["state"])], _recovery_records(runs_env)
    assert _finished_event(_show(runs_env, run_id))["status"] == row["state"]


def test_budget_that_runs_out_inside_a_settle_write_leaves_record_and_row_agreeing(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The stop's budget can run out after a settle has written its audit
    record and before its row commits. Ending the settle there would leave a
    record of an ending the row never took, and the next start would record
    a second one. So the expiry waits for that write to end: the record and
    the row land together, or neither does."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-BUDGET-IN-WRITE")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "expire-after-recovery-audit.jsonl"
    release = tmp_path / "release-audit"
    second = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("expire_after_recovery_audit", observer, release),
        expect_ready=False,
    )
    try:
        _wait_for_observer_line(observer, {"fault": "hold_after_recovery_audit"})
        os.kill(second.proc.pid, signal.SIGTERM)
        second.wait_for_notify("STOPPING=1")
        # The stop's budget is one second here, so it runs out while held.
        time.sleep(EXPIRED_BUDGET_WAIT_SECONDS)
    finally:
        release.touch()
    assert second.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 0, second.output()

    row = _row(runs_env, run_id)
    recorded = [record["outcome"] for record in _recovery_records(runs_env)]
    if row["state"] in {"queued", "starting", "running", "stopping"}:
        assert recorded == [], (row, recorded)
    else:
        assert recorded == [row["state"]], (row, recorded)


def test_settle_write_that_outlasts_the_hard_stop_ends_the_process(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A settle write the budget lets finish can itself hang. At the budget
    plus the hard stop grace the daemon exits non-zero at once, as a crash
    does, and the next start settles the run by the table. The audit log then
    holds the held settle's record as an attempt, and the record of the
    ending the row took last (invariant 1)."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-HARD-STOP")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    observer = tmp_path / "hold-audit-past-hard-stop.jsonl"
    release = tmp_path / "release-audit"
    second = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_audit_past_hard_stop", observer, release),
        expect_ready=False,
    )
    try:
        _wait_for_observer_line(observer, {"fault": "hold_after_recovery_audit"})
        os.kill(second.proc.pid, signal.SIGTERM)
        second.wait_for_notify("STOPPING=1")
        deadline = time.monotonic() + HARD_STOP_WAIT_SECONDS
        while second.proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert second.proc.poll() == 1, second.output()
    finally:
        release.touch()
        if second.proc.poll() is None:
            second.proc.kill()
            second.proc.wait(timeout=CLI_TIMEOUT_SECONDS)

    third = _start(run_daemon, runs_env)
    assert third.notify == "READY=1", third.output()
    row = _row(runs_env, run_id)
    assert row["state"] == "interrupted", row
    recorded = [record["outcome"] for record in _recovery_records(runs_env)]
    assert recorded[-1] == row["state"], (row, recorded)
    assert len(recorded) == 2, recorded


def test_restart_runs_runs_left_queued(runs_env: LocalRunsEnv, run_daemon) -> None:
    """Recovery settles nothing that never started: a queued run waits for the
    new daemon to claim it."""
    _build_store(runs_env)
    with _held_daemon_lock(runs_env):
        first_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-QUEUED-1")
        second_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-QUEUED-2")
        for run_id in (first_id, second_id):
            assert _row(runs_env, run_id)["state"] == "queued"

    served = _start(run_daemon, runs_env)
    assert served.notify == "READY=1", served.output()
    for run_id in (first_id, second_id):
        payload = _wait_for_run_state(
            runs_env,
            run_id,
            frozenset({"completed"}),
            timeout=RECOVERY_WAIT_SECONDS,
        )
        assert payload["snapshot_status"] == "verified", payload
    assert _recovery_records(runs_env) == []


def test_daemon_refuses_to_start_when_recovery_cannot_be_audited(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """With no writable audit log the daemon changes no row and never reports
    ready, so nothing is recovered unrecorded."""
    _seed_hold_scratch_repo(runs_env)
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-RECOVERY-AUDIT")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
    _crash(first)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []

    audit_bytes = runs_env.audit_log.read_bytes()
    runs_env.audit_log.chmod(0o400)
    try:
        refused = _start(run_daemon, runs_env)
        assert refused.notify is None, refused.output()
        assert refused.proc.poll() == 1, refused.output()
        assert json.loads(refused.stdout())["error"] == "audit_unavailable", (
            refused.output()
        )
    finally:
        runs_env.audit_log.chmod(0o600)
    assert runs_env.audit_log.read_bytes() == audit_bytes

    row = _row(runs_env, run_id)
    assert row["state"] == "running", row
    assert row["snapshot_status"] == "pending", row
    assert row["resumable"] == 0, row

    # The control: with the audit log writable the same restart recovers it.
    third = _start(run_daemon, runs_env)
    assert third.notify == "READY=1", third.output()
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    assert payload["snapshot_status"] == "verified", payload
    assert [record["outcome"] for record in _recovery_records(runs_env)] == [
        "interrupted"
    ]


def test_show_recovers_wal_after_writer_killed_mid_transaction(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A read answers from the last committed state after a writer dies inside
    a write transaction."""
    observer = tmp_path / "hold-in-write-tx.jsonl"
    never = tmp_path / "release-that-never-appears"
    gated = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_in_write_tx", observer, never),
    )
    assert gated.notify == "READY=1", gated.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-WAL-MID-TRANSACTION")
    _wait_for_observer_line(observer, {"fault": "hold_in_write_tx"})
    _crash(gated)

    payload = _show(runs_env, run_id)
    assert payload["state"] == "starting", payload
    assert payload["snapshot_status"] == "pending", payload
    types = [event["type"] for event in payload["events"]]
    assert types == ["run.queued"], types


def test_show_rebuilds_a_wal_index_only_a_writer_can_rebuild(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """SQLite on a root romper accepts never returned SQLITE_READONLY_RECOVERY
    in testing, so the gate raises it for the first read-only open. The read
    opens the database read-write once to recover the WAL, then answers (#45).
    """
    served = _start(run_daemon, runs_env)
    assert served.notify == "READY=1", served.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-WAL-INDEX", "--wait")
    observer = tmp_path / "readonly-recovery.jsonl"
    shown = subprocess.run(
        [
            *_fault_launcher("readonly_recovery", observer),
            *_run_id_args(runs_env, "show", run_id),
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    assert shown.returncode == 0, _cli_output(shown)
    payload = json.loads(shown.stdout)
    assert payload["run_id"] == run_id, payload
    assert payload["state"] == "completed", payload
    assert _observer_lines(observer) == [
        {"fault": "readonly_recovery", "open_calls": 1},
        {"fault": "readonly_recovery", "recovered": True},
        {"fault": "readonly_recovery", "open_calls": 2},
    ]


ROWS = (
    # state, worktree_ready, drain, snapshot, settle
    ("queued", False, "not_needed", "not_needed", None),
    ("starting", False, "free", "not_needed", ("failed", "failed", 0)),
    ("starting", True, "free", "verified", ("interrupted", "verified", 1)),
    ("running", True, "free", "verified", ("interrupted", "verified", 1)),
    ("stopping", True, "free", "verified", ("stopped", "verified", 1)),
    ("stopping", False, "free", "not_needed", ("stopped", "pending", 0)),
    ("starting", True, "held", "not_needed", ("failed", "failed", 0)),
    ("running", True, "held", "not_needed", ("failed", "failed", 0)),
    ("stopping", True, "held", "not_needed", ("failed", "failed", 0)),
    ("starting", True, "free", "failed", ("failed", "failed", 0)),
    ("running", True, "free", "failed", ("failed", "failed", 0)),
    ("stopping", True, "free", "failed", ("failed", "failed", 0)),
)


@pytest.mark.parametrize(("state", "ready", "drain", "snapshot", "settle"), ROWS)
def test_recovery_decides_one_row(
    state: str,
    ready: bool,
    drain: str,
    snapshot: str,
    settle: tuple[str, str, int] | None,
) -> None:
    """One row of the recovery table, with no disk and no daemon."""
    decided = daemon_mod.decide(
        state=state,
        worktree_ready=ready,
        drain=daemon_mod.Drain(drain),
        snapshot=daemon_mod.Snapshot(snapshot),
    )
    if settle is None:
        assert decided is None
        return
    assert decided is not None
    assert (decided.state, decided.snapshot_status, decided.resumable) == settle


@pytest.mark.parametrize(
    ("state", "ready", "expected"),
    (
        ("queued", False, False),
        ("starting", False, False),
        ("starting", True, True),
        ("running", True, True),
        ("stopping", True, True),
        ("stopping", False, False),
    ),
)
def test_recovery_snapshots_only_a_ready_worktree(
    state: str, ready: bool, expected: bool
) -> None:
    assert daemon_mod.needs_snapshot(state, ready) is expected


@pytest.mark.parametrize("state", ("completed", "interrupted", "stopped", "failed"))
def test_recovery_refuses_a_settled_state(state: str) -> None:
    """A settled run is never recovered, so the table has no row for one."""
    with pytest.raises(ValueError):
        daemon_mod.decide(
            state=state,
            worktree_ready=True,
            drain=daemon_mod.Drain.FREE,
            snapshot=daemon_mod.Snapshot.VERIFIED,
        )
