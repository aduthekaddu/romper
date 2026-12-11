"""`romper run daemon` owns every local fixture run under its root."""

import fcntl
import json
import os
import sqlite3
import stat
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import assert_no_per_run_lock
from test_runs_core_e2e import (
    FIXTURE_PARTIAL_FILE,
    FIXTURE_TURNS_FILE,
    STUBBORN_HOLD,
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _assert_no_run_state,
    _assert_process_exited,
    _cleanup_test_popen,
    _cli_output,
    _cli_payload,
    _create_args,
    _fault_launcher,
    _finish_cli,
    _git_store,
    _json_payload,
    _kill_leftover_group,
    _observer_lines,
    _prompt_digest,
    _read_audit_records,
    _ref_exists,
    _run_git_bytes,
    _run_id_args,
    _seed_hold_scratch_repo,
    _spawn_cli,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_observer_line,
    _wait_for_one_listed_run,
    _wait_for_run_state,
    _wait_group_gone,
)

from romper.runs.daemon import POLL_INTERVAL_SECONDS
from romper.runs.layout import RunsLayout
from romper.runs.store import SCHEMA_VERSION, RunStore

pytest_plugins = ["test_runs_core_e2e"]

# A settled run keeps the lock file its worker held while it could write.
DAEMON_RUN_ENTRIES = ["home", "snapshots.git", "worker.lock", "worktree"]

# The schema 3A and #39 leave behind, at user_version 0.
STORE_V0_STATEMENTS = (
    """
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
        execution_mode TEXT NOT NULL DEFAULT 'foreground'
    )
    """,
    """
    CREATE TABLE turns (
        turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        seq INTEGER NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        UNIQUE(run_id, seq)
    )
    """,
    """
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
    """
    INSERT INTO runs (
        run_id, repo, agent, state, snapshot_status, worktree, base_sha,
        created_at, execution_mode
    )
    VALUES (
        '0123456789abcdef', 'scratch', 'codex', 'queued', 'pending',
        'unused', '0000000000000000000000000000000000000000',
        '2026-01-01T00:00:00+00:00', 'background'
    )
    """,
)


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Each test here starts its own daemon, with its own launcher, or checks
    what happens with none."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object):
    return run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)


def _error_code(result: subprocess.CompletedProcess[str]) -> object:
    try:
        return json.loads(result.stdout).get("error")
    except (json.JSONDecodeError, AttributeError):
        return None


@contextmanager
def _held_daemon_lock(runs_env: LocalRunsEnv) -> Iterator[None]:
    """Hold the daemon lock the way a busy daemon does, so create passes its
    daemon probe without a daemon claiming anything."""
    runs_env.state_dir.mkdir(mode=0o700, exist_ok=True)
    lock_fd = os.open(
        runs_env.state_dir / "daemon.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock_fd)


def _build_store(runs_env: LocalRunsEnv) -> None:
    """Build this root's store the way its daemon does. Only a daemon's
    prepare step creates one, so a test that queues runs with no daemon
    running stands in for the daemon that built the store before it stopped.
    """
    RunStore(RunsLayout.local(runs_env.local_root)).prepare_store()


def _queue_runs_for_no_daemon(runs_env: LocalRunsEnv, prompts: list[str]) -> list[str]:
    """Queue runs that no daemon claims yet."""
    _build_store(runs_env)
    with _held_daemon_lock(runs_env):
        run_ids = []
        for prompt in prompts:
            result, created = _cli_payload(runs_env, _create_args(runs_env, prompt))
            assert result.returncode == 0, _cli_output(result)
            assert created["state"] == "queued", created
            run_ids.append(str(created["run_id"]))
        return run_ids


def _set_run_column(
    runs_env: LocalRunsEnv, run_id: str, column: str, value: str
) -> None:
    """Write one stored value the CLI never writes, as a damaged store would."""
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        with conn:
            conn.execute(
                f"UPDATE runs SET {column} = ? WHERE run_id = ?", (value, run_id)
            )
    finally:
        conn.close()


def _run_dir(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return runs_env.state_dir / "runs" / run_id


def _assert_no_raw_prompt_on_disk(
    runs_env: LocalRunsEnv, prompt: str, snapshots_git: Path
) -> None:
    """No regular file under the local root holds the raw prompt bytes, and no
    snapshot object does either. The store keeps only the prompt digest, and
    the worker is handed that digest, so nothing a daemon run writes, in the
    worktree or anywhere else, can carry the prompt."""
    prompt_bytes = prompt.encode("utf-8")
    scanned = 0
    for path in runs_env.local_root.rglob("*"):
        if not stat.S_ISREG(path.lstat().st_mode):
            continue
        scanned += 1
        assert prompt_bytes not in path.read_bytes(), f"raw prompt leaked into {path}"
    assert scanned, f"expected regular files under {runs_env.local_root}"
    # Objects on disk are compressed, so read them back decompressed.
    assert prompt_bytes not in _run_git_bytes(
        runs_env.local_root,
        "--git-dir",
        str(snapshots_git),
        "cat-file",
        "--batch-all-objects",
        "--batch",
        ceiling=runs_env.local_root,
    )


def _assert_trusted_snapshot(runs_env: LocalRunsEnv, run: dict[str, object]) -> Path:
    snapshots_git = _run_dir(runs_env, str(run["run_id"])) / "snapshots.git"

    def rev(name: str) -> str:
        return _git_store(runs_env, snapshots_git, "rev-parse", "--verify", name)

    revision = str(run["revision_sha"])
    assert rev("refs/romper/base^{commit}").strip() == run["base_sha"], run
    assert rev("refs/romper/latest^{commit}").strip() == revision, run
    assert rev(f"{revision}^").strip() == run["base_sha"], run
    assert rev(f"{revision}^{{tree}}").strip() == run["tree_sha"]
    return snapshots_git


def test_daemon_signals_ready_and_runs_a_queued_run(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()

    prompt = "SYNTHETIC-DAEMON-QUEUED-RUN"
    created_result, created = _cli_payload(runs_env, _create_args(runs_env, prompt))
    assert created_result.returncode == 0, _cli_output(created_result)
    assert created["state"] == "queued", created
    assert created["worker"] == "fixture", created
    run_id = str(created["run_id"])

    shown = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert shown["state"] == "completed", shown
    assert shown["snapshot_status"] == "verified", shown
    assert shown["worker"] == "fixture", shown
    assert shown["base_sha"] == runs_env.base_sha, shown
    events = shown["events"]
    assert [event["type"] for event in events[:3]] == [
        "run.queued",
        "run.started",
        "message.user",
    ]
    assert events[2]["payload"]["prompt"] == _prompt_digest(prompt)
    assert events[-1]["type"] == "run.finished"
    assert prompt not in json.dumps(shown)

    snapshots_git = _assert_trusted_snapshot(runs_env, shown)
    assert _git_store(
        runs_env, snapshots_git, "ls-tree", "--name-only", "-r", str(shown["tree_sha"])
    ).splitlines() == ["README.md", "fixture-output.txt", FIXTURE_TURNS_FILE]
    run_dir = _run_dir(runs_env, run_id)
    assert sorted(path.name for path in run_dir.iterdir()) == DAEMON_RUN_ENTRIES
    assert_no_per_run_lock(runs_env.local_root)
    _assert_no_raw_prompt_on_disk(runs_env, prompt, snapshots_git)
    assert daemon.proc.poll() is None, daemon.output()


def test_create_returns_the_queued_run_when_the_daemon_settles_it_first(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    observer = tmp_path / "settle-before-return.jsonl"
    result = subprocess.run(
        [
            *_fault_launcher("settle_before_create_returns", observer),
            *_create_args(runs_env, "SYNTHETIC-DAEMON-ENQUEUE-RESULT"),
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    # The daemon settled the run before create printed its result.
    [seen] = _observer_lines(observer)
    assert seen["state"] == "completed", seen

    assert result.returncode == 0, _cli_output(result)
    created = json.loads(result.stdout)
    assert created["run_id"] == seen["run_id"], (created, seen)
    assert created["state"] == "queued", created
    assert created["started_at"] is None, created


def test_daemon_fails_a_claimed_run_whose_thread_cannot_start(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    observer = tmp_path / "thread-start.jsonl"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher("thread_start_fails", observer)
    )
    assert daemon.notify == "READY=1", daemon.output()

    result, failed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-NO-THREAD", "--wait")
    )
    assert _observer_lines(observer) == [{"fault": "thread_start_fails"}]
    assert result.returncode == 1, _cli_output(result)
    assert (failed["error"], failed["state"]) == ("run_failed", "failed"), failed
    assert daemon.proc.poll() is None, daemon.output()

    result, completed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-NEXT-THREAD", "--wait")
    )
    assert result.returncode == 0, _cli_output(result)
    assert completed["state"] == "completed", completed


def test_daemon_fails_a_run_with_an_invalid_stored_timestamp(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    [run_id] = _queue_runs_for_no_daemon(runs_env, ["SYNTHETIC-DAEMON-BAD-TIME"])
    _set_run_column(runs_env, run_id, "created_at", "not-a-timestamp")
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()

    shown = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES, timeout=15)
    assert shown["state"] == "failed", shown
    assert shown["events"][-1]["type"] == "run.finished", shown
    assert shown["events"][-1]["payload"]["reason"] == "run_failed", shown
    assert daemon.proc.poll() is None, daemon.output()


def test_store_refuses_a_run_with_a_worker_it_does_not_run(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    [run_id] = _queue_runs_for_no_daemon(runs_env, ["SYNTHETIC-DAEMON-BAD-WORKER"])
    _set_run_column(runs_env, run_id, "worker", "other")
    show_args = _run_id_args(runs_env, "show", run_id)
    list_args = ["run", "list", "--local-root", str(runs_env.local_root), "--json"]
    for args in (show_args, list_args):
        refused = runs_env.run_cli(*args)
        assert (refused.returncode, _error_code(refused)) == (
            1,
            "store_unavailable",
        ), _cli_output(refused)

    observer = tmp_path / "claims.jsonl"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher("record_claims", observer)
    )
    assert daemon.notify == "READY=1", daemon.output()
    _wait_for_observer_line(
        observer, {"fault": "record_claims", "run_id": run_id, "claimed": True}
    )
    deadline = time.monotonic() + 15
    while True:
        _, page = _cli_payload(runs_env, _run_id_args(runs_env, "events", run_id))
        last = page["events"][-1]
        if last["type"] == "run.finished" or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    assert last["payload"] == {
        "status": "failed",
        "turn_seq": 1,
        "cancelled_turns": [],
        "reason": "store_unavailable",
        "snapshot_status": "failed",
    }, page
    assert not _run_dir(runs_env, run_id).exists()
    assert daemon.proc.poll() is None, daemon.output()


def test_second_daemon_refuses_same_root(runs_env: LocalRunsEnv, run_daemon) -> None:
    first = _start(run_daemon, runs_env)
    assert first.notify == "READY=1", first.output()

    second = _start(run_daemon, runs_env)
    assert second.notify is None, second.output()
    assert second.proc.wait(timeout=30) == 1, second.output()
    assert json.loads(second.stdout())["error"] == "daemon_running", second.output()

    assert first.proc.poll() is None, first.output()
    result, completed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-STILL-SERVING", "--wait")
    )
    assert result.returncode == 0, _cli_output(result)
    assert completed["state"] == "completed", completed
    _assert_trusted_snapshot(runs_env, completed)


def test_stop_reaches_a_daemon_owned_run(runs_env: LocalRunsEnv, run_daemon) -> None:
    hold_base = _seed_hold_scratch_repo(runs_env)
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-STOP")
        pids = _wait_for_hold_ready(runs_env, run_id)
        assert pids["parent_pid"] == daemon.proc.pid, pids

        stop_result, stopped = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert stopped["state"] == "stopped", stopped
        assert stopped["snapshot_status"] == "verified", stopped
        assert stopped["base_sha"] == hold_base, stopped
        _assert_process_exited(pids["worker_pid"], label="fixture worker")
        _assert_process_exited(pids["child_pid"], label="fixture child")

        snapshots_git = _assert_trusted_snapshot(runs_env, stopped)
        snapshot_files = _git_store(
            runs_env,
            snapshots_git,
            "ls-tree",
            "--name-only",
            "-r",
            str(stopped["revision_sha"]),
        ).splitlines()
        assert FIXTURE_PARTIAL_FILE in snapshot_files, snapshot_files
        run_dir = _run_dir(runs_env, run_id)
        assert sorted(path.name for path in run_dir.iterdir()) == DAEMON_RUN_ENTRIES
        assert daemon.proc.poll() is None, daemon.output()
    finally:
        _kill_leftover_group(pids)


def test_stop_reports_a_daemon_run_whose_daemon_is_gone(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    _seed_hold_scratch_repo(runs_env)
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-GONE")
        pids = _wait_for_hold_ready(runs_env, run_id)
        daemon.proc.kill()
        daemon.proc.wait(timeout=30)

        stop_result, payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert payload["error"] == "worker_unavailable", payload
    finally:
        _kill_leftover_group(pids)


def test_stop_waits_for_a_daemon_run_that_ignores_cancel(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    # The fixture ignores cancel, so the daemon settles the run only after its
    # cancel grace, which outlasts stop's grace for a run with no owner. It
    # then stops the worker itself, which is an exit romper caused: the
    # drained checkout is captured and the stop holds.
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-STUBBORN-STOP")
        pids = _wait_for_hold_ready(runs_env, run_id)

        stop_result, payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert payload["state"] == "stopped", payload
        assert payload["snapshot_status"] == "verified", payload
        assert _wait_group_gone(pids) == [], pids
        assert daemon.proc.poll() is None, daemon.output()
    finally:
        _kill_leftover_group(pids)


def test_stop_settles_a_queued_daemon_run_without_starting_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    observer = tmp_path / "claims.jsonl"
    release = tmp_path / "release-claims"
    daemon = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_claims", observer, release),
    )
    assert daemon.notify == "READY=1", daemon.output()
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-QUEUED-STOP")
        # The daemon saw the run queued and waits to claim it.
        _wait_for_observer_line(observer, {"fault": "hold_claims", "run_id": run_id})

        stop_result, stopped = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert stopped["state"] == "stopped", stopped
        assert stopped["resumable"] is False, stopped
        assert stopped["revision_sha"] is None, stopped
    finally:
        release.touch()

    lines = _wait_for_observer_line(
        observer, {"fault": "record_claims", "run_id": run_id}
    )
    assert {"fault": "record_claims", "run_id": run_id, "claimed": False} in lines
    again_result, again = _cli_payload(runs_env, _run_id_args(runs_env, "stop", run_id))
    assert again_result.returncode == 0, _cli_output(again_result)
    assert again == stopped
    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert shown["state"] == "stopped", shown
    assert [event["type"] for event in shown["events"]] == [
        "run.queued",
        "run.finished",
    ], shown
    assert shown["events"][-1]["payload"]["status"] == "stopped", shown
    assert not _run_dir(runs_env, run_id).exists()
    assert daemon.proc.poll() is None, daemon.output()


def test_create_refuses_without_a_running_daemon(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """Q5: with no daemon, create writes its audit record and refuses. It
    stores no run row, makes no run directory and opens no database."""
    prompts = ["SYNTHETIC-NO-DAEMON", "SYNTHETIC-NO-DAEMON-WAIT"]
    for prompt, extra in zip(prompts, ([], ["--wait"]), strict=True):
        refused, payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt, *extra)
        )
        assert refused.returncode == 1, _cli_output(refused)
        assert payload["error"] == "daemon_unavailable", payload
        assert payload.get("run_id") is None, payload

    _assert_no_run_state(runs_env.local_root)
    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert [record["action"] for record in records] == ["create", "create"], records
    assert [record["outcome"] for record in records] == ["requested"] * 2, records
    assert [record["prompt"] for record in records] == [
        _prompt_digest(prompt) for prompt in prompts
    ], records
    assert all(prompt not in raw_audit for prompt in prompts)

    # Control: the same create is accepted once a daemon serves the root.
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    accepted, completed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-SERVING", "--wait")
    )
    assert accepted.returncode == 0, _cli_output(accepted)
    assert completed["state"] == "completed", completed


def test_create_refuses_when_the_daemon_exits_before_the_run_commits(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Q5: a daemon that stops after create's first probe owns nothing create
    could store. Create probes again inside the write that reserves the run,
    so it refuses daemon_unavailable and leaves no row for a root nobody
    serves."""
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    observer = tmp_path / "hold-before-reservation.jsonl"
    release = tmp_path / "release-reservation"
    creator = subprocess.Popen(
        [
            *_fault_launcher("hold_before_reservation", observer, release),
            *_create_args(runs_env, "SYNTHETIC-DAEMON-GONE-MID-CREATE"),
        ],
        cwd=runs_env.local_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _wait_for_observer_line(observer, {"fault": "hold_before_reservation"})
        assert daemon.stop() == 0, daemon.output()
        release.touch()
        created = _finish_cli(creator)
    finally:
        release.touch()
        if creator.poll() is None:
            _cleanup_test_popen(creator)

    assert created.returncode == 1, _cli_output(created)
    assert _error_code(created) == "daemon_unavailable", _cli_output(created)
    listed, payload = _cli_payload(
        runs_env, ["run", "list", "--local-root", str(runs_env.local_root), "--json"]
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert payload["runs"] == [], payload


def test_create_that_reserved_under_a_stopping_daemon_is_run_by_the_next(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Q5, invariant 5: create found the daemon lock held inside the write
    that reserves its run, so it stores a queued row, even when that daemon
    stops before the write commits. The stop never waits on that create. The
    row stays queued, like any run a stop leaves queued, and the next daemon
    claims it and runs it to completed."""
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    observer = tmp_path / "hold-after-reprobe.jsonl"
    release = tmp_path / "release-commit"
    creator = subprocess.Popen(
        [
            *_fault_launcher("hold_after_reprobe", observer, release),
            *_create_args(runs_env, "SYNTHETIC-DAEMON-GONE-BEFORE-COMMIT"),
        ],
        cwd=runs_env.local_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _wait_for_observer_line(observer, {"fault": "hold_after_reprobe"})
        # The create holds the store's write lock from here until the release,
        # and the daemon reads the store on every poll. Wait past a few polls,
        # so the stop that follows is certain to meet that lock rather than
        # meeting it only when host load stretches this window.
        time.sleep(3 * POLL_INTERVAL_SECONDS)
        assert daemon.stop() == 0, daemon.output()
        release.touch()
        created = _finish_cli(creator)
    finally:
        release.touch()
        if creator.poll() is None:
            _cleanup_test_popen(creator)

    assert created.returncode == 0, _cli_output(created)
    run_id = json.loads(created.stdout)["run_id"]
    listed, payload = _cli_payload(
        runs_env, ["run", "list", "--local-root", str(runs_env.local_root), "--json"]
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert [(run["run_id"], run["state"]) for run in payload["runs"]] == [
        (run_id, "queued")
    ], payload
    successor = _start(run_daemon, runs_env)
    assert successor.notify == "READY=1", successor.output()
    ran = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert ran["state"] == "completed", ran


def test_create_wait_reports_daemon_loss(runs_env: LocalRunsEnv, run_daemon) -> None:
    """Q12: a daemon that releases its lock before the run settles ends the
    wait with daemon_unavailable and the run as it stands."""
    _seed_hold_scratch_repo(runs_env)
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify == "READY=1", daemon.output()
    creator: subprocess.Popen[str] | None = None
    pids: dict[str, int] | None = None
    try:
        creator = _spawn_cli(
            runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-LOSS", "--wait")
        )
        run_id = _wait_for_one_listed_run(runs_env, creator)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
        assert creator.poll() is None, "create --wait exited before the daemon died"

        daemon.proc.kill()
        daemon.proc.wait(timeout=30)
        lost = _finish_cli(creator)
        assert lost.returncode == 1, _cli_output(lost)
        payload = _json_payload(lost)
        assert payload["error"] == "daemon_unavailable", payload
        assert payload["run_id"] == run_id, payload
        assert payload["state"] == "running", payload
        assert payload["snapshot_status"] == "pending", payload
        assert payload["revision_sha"] is None, payload
        # The whole run, as a later show reports it: nothing settled it.
        _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        run_row_only = ("events", "turns", "last_verified_revision")
        run_fields = {
            key: value for key, value in shown.items() if key not in run_row_only
        }
        assert {key: payload.get(key) for key in run_fields} == run_fields, payload
    finally:
        if creator is not None and creator.poll() is None:
            _cleanup_test_popen(creator)
        _kill_leftover_group(pids)


@pytest.mark.parametrize(
    "version",
    [0, SCHEMA_VERSION + 1],
    ids=["version_zero_with_tables", "unknown_version"],
)
def test_store_refuses_unknown_schema_version(
    runs_env: LocalRunsEnv, run_daemon, version: int
) -> None:
    runs_env.state_dir.mkdir(mode=0o700)
    db_path = runs_env.state_dir / "runs.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        if version == 0:
            conn.execute("PRAGMA journal_mode = WAL")
        for statement in STORE_V0_STATEMENTS:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()
    db_path.chmod(0o600)
    before = db_path.read_bytes()

    listed = runs_env.run_cli(
        "run", "list", "--local-root", str(runs_env.local_root), "--json"
    )
    assert (listed.returncode, _error_code(listed)) == (1, "store_unavailable"), (
        _cli_output(listed)
    )
    # A create that passes its daemon probe still refuses this store.
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(*_create_args(runs_env, "SYNTHETIC-SCHEMA-VERSION"))
    assert (created.returncode, _error_code(created)) == (1, "store_unavailable"), (
        _cli_output(created)
    )
    daemon = _start(run_daemon, runs_env)
    assert daemon.notify is None, daemon.output()
    assert daemon.proc.wait(timeout=30) == 1, daemon.output()
    assert json.loads(daemon.stdout())["error"] == "store_unavailable", daemon.output()
    assert db_path.read_bytes() == before


def _header_schema_version(database: Path) -> int:
    """The schema version the database file's own header names, which is the
    one its last checkpoint wrote."""
    with open(database, "rb") as handle:
        header = handle.read(100)
    return int.from_bytes(header[60:64], "big")


def _plant_store_with_hot_wal(
    seed_dir: Path,
    database: Path,
    *,
    version: int,
    logged_version: int | None = None,
) -> None:
    """Write a runs database at `version` whose write-ahead log still holds a
    committed change, as a killed writer leaves one. With `logged_version` that
    change is the schema version itself, so the log carries a version the
    header does not, as a killed migration leaves one."""
    seed_dir.mkdir(parents=True)
    seed = seed_dir / "runs.sqlite3"
    conn = sqlite3.connect(seed)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        for statement in STORE_V0_STATEMENTS:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        # Closing the last connection checkpoints the log, so the header this
        # file keeps names the version.
        conn.close()
    reader = sqlite3.connect(seed)
    writer = sqlite3.connect(seed)
    try:
        reader.execute("SELECT COUNT(*) FROM runs").fetchone()
        if logged_version is None:
            writer.execute("UPDATE runs SET repo = 'other'")
        else:
            writer.execute(f"PRAGMA user_version = {logged_version}")
        writer.commit()
        writer.close()
        # The reader holds the log open, so the writer's close left it there.
        for suffix in ("", "-wal"):
            source = seed.with_name(f"{seed.name}{suffix}")
            target = database.with_name(f"{database.name}{suffix}")
            target.write_bytes(source.read_bytes())
            target.chmod(0o600)
    finally:
        reader.close()


def test_store_refuses_an_unknown_schema_version_after_recovering_its_wal(
    runs_env: LocalRunsEnv, tmp_path: Path
) -> None:
    """A read that SQLite refuses until a writer rebuilds the write-ahead log
    index rebuilds it without a checkpoint, then refuses the version SQLite
    reads. The database and its log keep every byte (B6)."""
    runs_env.state_dir.mkdir(mode=0o700)
    db_path = runs_env.state_dir / "runs.sqlite3"
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    _plant_store_with_hot_wal(tmp_path / "seed", db_path, version=SCHEMA_VERSION + 1)
    before, wal_before = db_path.read_bytes(), wal_path.read_bytes()

    observer = tmp_path / "readonly-recovery.jsonl"
    listed = subprocess.run(
        [
            *_fault_launcher("readonly_recovery", observer),
            "run",
            "list",
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (listed.returncode, _error_code(listed)) == (1, "store_unavailable"), (
        _cli_output(listed)
    )
    assert _observer_lines(observer) == [
        {"fault": "readonly_recovery", "open_calls": 1},
        {"fault": "readonly_recovery", "recovered": True},
        {"fault": "readonly_recovery", "open_calls": 2},
    ]
    assert db_path.read_bytes() == before
    assert wal_path.read_bytes() == wal_before


def test_store_refuses_a_schema_version_its_wal_alone_carries(
    runs_env: LocalRunsEnv, tmp_path: Path
) -> None:
    """A database header names the version of its last checkpoint, so a killed
    migration can leave a newer version in the log alone. SQLite reads it
    there, and the read that has to rebuild the log index first does so
    without the checkpoint that would write that version into the database
    this romper has to leave exactly as it found it (B6)."""
    runs_env.state_dir.mkdir(mode=0o700)
    db_path = runs_env.state_dir / "runs.sqlite3"
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    _plant_store_with_hot_wal(
        tmp_path / "seed",
        db_path,
        version=SCHEMA_VERSION,
        logged_version=SCHEMA_VERSION + 1,
    )
    assert _header_schema_version(db_path) == SCHEMA_VERSION, (
        "the header must still read the version this romper reads"
    )
    before, wal_before = db_path.read_bytes(), wal_path.read_bytes()

    observer = tmp_path / "readonly-recovery.jsonl"
    listed = subprocess.run(
        [
            *_fault_launcher("readonly_recovery", observer),
            "run",
            "list",
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (listed.returncode, _error_code(listed)) == (1, "store_unavailable"), (
        _cli_output(listed)
    )
    # The header names version 1, so the index is rebuilt, and the read that
    # follows refuses the version the log holds.
    assert _observer_lines(observer) == [
        {"fault": "readonly_recovery", "open_calls": 1},
        {"fault": "readonly_recovery", "recovered": True},
        {"fault": "readonly_recovery", "open_calls": 2},
    ]
    assert db_path.read_bytes() == before
    assert wal_path.read_bytes() == wal_before

    # A create opens the store to write it, and the open that writes it
    # checkpoints the log on its way out, so it has to refuse first as well.
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(*_create_args(runs_env, "SYNTHETIC-WAL-VERSION"))
    assert (created.returncode, _error_code(created)) == (1, "store_unavailable"), (
        _cli_output(created)
    )
    assert db_path.read_bytes() == before
    assert wal_path.read_bytes() == wal_before


def _append_page_one_frame(
    wal: Path, database: Path, *, version: int, commit: bool
) -> None:
    """Append to a write-ahead log one well-formed frame of page one that
    names `version`. Without `commit` no commit mark is set, as a writer that
    died inside its transaction leaves one. Its salts and checksum chain
    continue the log's own, so only the commit mark tells SQLite whether the
    frame counts."""
    log = wal.read_bytes()
    order = "big" if int.from_bytes(log[:4], "big") & 1 else "little"
    page_size = int.from_bytes(log[8:12], "big")
    frames = (len(log) - 32) // (24 + page_size)
    chain = (
        log[24:32]
        if frames == 0
        else log[32 + frames * (24 + page_size) - page_size - 8 :][:8]
    )
    first, second = int.from_bytes(chain[:4], "big"), int.from_bytes(chain[4:], "big")
    page = bytearray(database.read_bytes()[:page_size])
    page[60:64] = version.to_bytes(4, "big")
    pages = len(database.read_bytes()) // page_size if commit else 0
    head = (1).to_bytes(4, "big") + pages.to_bytes(4, "big")
    body = head + bytes(page)
    for offset in range(0, len(body), 8):
        first = (
            first + int.from_bytes(body[offset : offset + 4], order) + second
        ) % 2**32
        second = (
            second + int.from_bytes(body[offset + 4 : offset + 8], order) + first
        ) % 2**32
    checksum = first.to_bytes(4, "big") + second.to_bytes(4, "big")
    wal.write_bytes(log + head + log[16:24] + checksum + bytes(page))


def _plant_v1_store_whose_log_names_v2(
    runs_env: LocalRunsEnv, seed_dir: Path, shape: str
) -> None:
    """A runs database romper made, at the version it reads, whose write-ahead
    log carries a page one naming the next version that no committed
    transaction holds: written and never committed, or committed and then
    overwritten by a later commit of the current version. (3B wrote this with
    versions 1 and 2; with 3C's schema they are 2 and 3.)"""
    _build_store(runs_env)
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(*_create_args(runs_env, "SYNTHETIC-WAL-SHAPE"))
    assert created.returncode == 0, _cli_output(created)
    database = runs_env.state_dir / "runs.sqlite3"
    seed_dir.mkdir(parents=True)
    seed = seed_dir / database.name
    seed.write_bytes(database.read_bytes())
    reader = sqlite3.connect(seed)
    writer = sqlite3.connect(seed, isolation_level=None)
    try:
        reader.execute("SELECT COUNT(*) FROM runs").fetchone()
        if shape == "superseded":
            writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        writer.close()
        if shape == "uncommitted":
            # The same frame with a commit mark is a committed version 2, so
            # the frame is one SQLite reads, not one it discards as damaged.
            control = seed_dir / "control"
            control.mkdir()
            for suffix in ("", "-wal"):
                (control / f"{seed.name}{suffix}").write_bytes(
                    seed.with_name(f"{seed.name}{suffix}").read_bytes()
                )
            control_db = control / seed.name
            _append_page_one_frame(
                control.joinpath(f"{seed.name}-wal"),
                control_db,
                version=SCHEMA_VERSION + 1,
                commit=True,
            )
            check = sqlite3.connect(f"{control_db.as_uri()}?mode=ro", uri=True)
            try:
                version = check.execute("PRAGMA user_version").fetchone()[0]
                assert version == SCHEMA_VERSION + 1
            finally:
                check.close()
            _append_page_one_frame(
                seed.with_name(f"{seed.name}-wal"),
                seed,
                version=SCHEMA_VERSION + 1,
                commit=False,
            )
        # The reader holds the log open, so the writer's close left it there.
        for suffix in ("", "-wal"):
            target = database.with_name(f"{database.name}{suffix}")
            target.write_bytes(seed.with_name(f"{seed.name}{suffix}").read_bytes())
            target.chmod(0o600)
    finally:
        reader.close()


@pytest.mark.parametrize("shape", ["uncommitted", "superseded"])
def test_store_opens_a_v1_store_whose_log_names_v2_in_no_commit(
    runs_env: LocalRunsEnv, tmp_path: Path, shape: str
) -> None:
    """Q7 refuses the version the last committed transaction holds, not a
    page the log carries. A next-version page one that no commit holds leaves
    a store at the current version, which a read that must rebuild the log
    index first, and a create, both open."""
    _plant_v1_store_whose_log_names_v2(runs_env, tmp_path / "seed", shape)

    observer = tmp_path / "readonly-recovery.jsonl"
    listed = subprocess.run(
        [
            *_fault_launcher("readonly_recovery", observer),
            "run",
            "list",
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert len(json.loads(listed.stdout)["runs"]) == 1, listed.stdout
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(*_create_args(runs_env, "SYNTHETIC-WAL-V1-OPENS"))
    assert created.returncode == 0, _cli_output(created)


def test_store_opens_a_committed_v1_over_a_v2_header_after_recovering_its_wal(
    runs_env: LocalRunsEnv, tmp_path: Path
) -> None:
    """Q7 refuses the version the last committed transaction holds, not the
    one a checkpoint left in the header. A header that names version 2 under
    a committed version 1 in the log is a version 1 store, which a read that
    must rebuild the log index first opens. (Versions 2 and 3 with 3C's
    schema.)"""
    _build_store(runs_env)
    with _held_daemon_lock(runs_env):
        created = runs_env.run_cli(*_create_args(runs_env, "SYNTHETIC-WAL-HEADER-V2"))
    assert created.returncode == 0, _cli_output(created)
    database = runs_env.state_dir / "runs.sqlite3"
    seed = tmp_path / "seed" / database.name
    seed.parent.mkdir()
    seed.write_bytes(database.read_bytes())
    checkpointed = sqlite3.connect(seed)
    try:
        checkpointed.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        checkpointed.commit()
    finally:
        # The last connection's close checkpoints version 2 into the header.
        checkpointed.close()
    reader = sqlite3.connect(seed)
    writer = sqlite3.connect(seed, isolation_level=None)
    try:
        reader.execute("SELECT COUNT(*) FROM runs").fetchone()
        writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        writer.close()
        # The reader holds the log open, so the writer's close left it there.
        for suffix in ("", "-wal"):
            target = database.with_name(f"{database.name}{suffix}")
            target.write_bytes(seed.with_name(f"{seed.name}{suffix}").read_bytes())
            target.chmod(0o600)
    finally:
        reader.close()
    assert _header_schema_version(database) == SCHEMA_VERSION + 1, (
        "the header must still read the next version"
    )

    observer = tmp_path / "readonly-recovery.jsonl"
    listed = subprocess.run(
        [
            *_fault_launcher("readonly_recovery", observer),
            "run",
            "list",
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert len(json.loads(listed.stdout)["runs"]) == 1, listed.stdout


def test_daemon_settles_a_run_its_own_thread_left_active(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A run thread that cannot settle its run, and cannot write the failure
    either, ends with the run active and nothing owning it. The daemon settles
    it with the recovery table and keeps serving, instead of leaving it active
    until it stops (B8)."""
    observer = tmp_path / "settle-and-fail-error.jsonl"
    daemon = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("settle_and_fail_error", observer),
    )
    assert daemon.notify == "READY=1", daemon.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-THREAD-LEFT-ACTIVE")
    _wait_for_observer_line(observer, {"fault": "settle_and_fail_error", "settles": 1})
    _wait_for_observer_line(observer, {"fault": "settle_and_fail_error", "failures": 1})

    settled = _wait_for_run_state(
        runs_env, run_id, frozenset({"interrupted"}), timeout=60.0
    )
    assert settled["snapshot_status"] == "verified", settled
    assert settled["resumable"] is True, settled
    _assert_trusted_snapshot(runs_env, settled)
    _, records = _read_audit_records(runs_env.audit_log)
    assert [
        (record.get("action"), record.get("outcome"))
        for record in records
        if record.get("actor") == "daemon"
    ] == [("recover", "interrupted")], records
    # It settled that run while serving, and it serves the next one.
    assert daemon.proc.poll() is None, daemon.output()
    completed = _start_background_run(
        runs_env, "SYNTHETIC-DAEMON-STILL-SERVING", "--wait"
    )
    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", completed))
    assert shown["state"] == "completed", shown


def test_daemon_starts_when_another_writer_creates_the_schema_first(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    observer = tmp_path / "schema-race.jsonl"
    daemon = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("schema_race", observer, runs_env.local_root),
    )
    # The other writer committed the current schema version right after this
    # daemon read the version of the new, empty store.
    assert _observer_lines(observer) == [
        {"fault": "schema_race", "committed_version": SCHEMA_VERSION}
    ], daemon.output()
    assert daemon.notify == "READY=1", daemon.output()

    result, completed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-SCHEMA-RACE", "--wait")
    )
    assert result.returncode == 0, _cli_output(result)
    assert completed["state"] == "completed", completed


def test_daemon_keeps_verified_refs_when_an_error_follows_the_settle_commit(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    observer = tmp_path / "settle-then-raise.jsonl"
    daemon = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("settle_then_raise", observer),
    )
    assert daemon.notify == "READY=1", daemon.output()

    result, completed = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-DAEMON-SETTLE-RAISE", "--wait")
    )
    assert result.returncode == 0, _cli_output(result)
    run_id = str(completed["run_id"])
    lines = _wait_for_observer_line(
        observer, {"fault": "run_thread_done", "run_id": run_id}
    )
    [fault] = [line for line in lines if line["fault"] == "settle_then_raise"]
    assert fault["run"]["run_id"] == run_id, fault

    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert shown["state"] == "completed", shown
    assert shown["snapshot_status"] == "verified", shown
    assert shown["revision_sha"] == fault["run"]["revision_sha"], (shown, fault)
    snapshots_git = _run_dir(runs_env, run_id) / "snapshots.git"
    assert _ref_exists(runs_env, snapshots_git, "refs/romper/latest"), (
        f"refs/romper/latest is gone for completed run {run_id} with verified "
        f"revision {shown['revision_sha']}"
    )
    _assert_trusted_snapshot(runs_env, shown)


def test_daemon_claims_queued_runs_oldest_first(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    run_ids = _queue_runs_for_no_daemon(
        runs_env, [f"SYNTHETIC-DAEMON-FIFO-{n}" for n in range(3)]
    )
    observer = tmp_path / "claims.jsonl"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher("record_claims", observer)
    )
    assert daemon.notify == "READY=1", daemon.output()
    for run_id in run_ids:
        shown = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
        assert shown["state"] == "completed", shown
    claims = _observer_lines(observer)
    assert [claim["run_id"] for claim in claims if claim["claimed"]] == run_ids, claims
