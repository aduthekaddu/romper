"""A turn's prompt text is kept only while the turn is queued (O8).

A first turn's text never reaches the store; a turn queued by `resume` or
`message` keeps it until it leaves `queued`. The clear commits with that
change, and the daemon's scrub step checkpoints the WAL until no store file
holds the old copy: `runs.sqlite3`, its `-wal` and its `-shm`. Each test keeps
one idle connection to the store open, as a busy daemon's own connections
would, so SQLite never checkpoints on a last close and only the scrub step
can.
"""

import json
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import RunDaemon
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _fault_launcher,
    _observer_lines,
    _run_id_args,
    _wait_for_observer_line,
)
from test_runs_resume_check_e2e import P3
from test_runs_resume_e2e import P1, P2, _completed_run, _events, _resume, _turn_rows
from test_runs_resume_thread_e2e import RESUME_REJECT_MARKER, _seed_marker

pytest_plugins = ["test_runs_core_e2e"]

STORE_FILES = ("runs.sqlite3", "runs.sqlite3-wal", "runs.sqlite3-shm")
SCRUB_WAIT_SECONDS = 30.0
RECOVERY_WAIT_SECONDS = 60.0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or holds its own daemons."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    daemon: RunDaemon = run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


# The pin lives in its own process. A POSIX lock belongs to a process, and
# closing any descriptor of a file drops every lock the process holds on it,
# so each read of the store's bytes in this process would drop a pin held
# here.
PIN_SCRIPT = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], uri=True)
conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
print("pinned", flush=True)
sys.stdin.read()
conn.close()
"""
PIN_WAIT_SECONDS = 30.0


@contextmanager
def _pinned_store(runs_env: LocalRunsEnv) -> Iterator[None]:
    """Keep one idle read-only connection open in another process. It holds
    no read transaction, so it blocks no checkpoint, but no other
    connection's close is the last one, which would checkpoint the WAL and
    delete it."""
    database = runs_env.state_dir / "runs.sqlite3"
    pin = subprocess.Popen(
        [sys.executable, "-I", "-c", PIN_SCRIPT, f"{database.as_uri()}?mode=ro"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert pin.stdout is not None and pin.stdin is not None
        assert pin.stdout.readline().strip() == "pinned"
        yield
    finally:
        if pin.stdin is not None:
            pin.stdin.close()
        try:
            pin.wait(timeout=PIN_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pin.kill()
            pin.wait(timeout=PIN_WAIT_SECONDS)
        if pin.stdout is not None:
            pin.stdout.close()


def _scrub_pending(runs_env: LocalRunsEnv) -> int:
    database = runs_env.state_dir / "runs.sqlite3"
    conn = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    try:
        [pending] = conn.execute("SELECT pending FROM store_scrub").fetchone()
        return int(pending)
    finally:
        conn.close()


def _wait_for_scrub(runs_env: LocalRunsEnv) -> None:
    """Wait for the daemon's scrub step to report nothing left. The test runs
    no checkpoint of its own."""
    deadline = time.monotonic() + SCRUB_WAIT_SECONDS
    while _scrub_pending(runs_env):
        assert time.monotonic() < deadline, "the scrub step never finished"
        time.sleep(0.1)


def _store_files_holding(runs_env: LocalRunsEnv, text: str) -> list[str]:
    """Which store files hold these bytes."""
    needle = text.encode("utf-8")
    return [
        name
        for name in STORE_FILES
        if (runs_env.state_dir / name).exists()
        and needle in (runs_env.state_dir / name).read_bytes()
    ]


def _settled_runs(run_daemon, runs_env: LocalRunsEnv, count: int) -> list[str]:
    """Runs with one completed turn each, with the daemon that ran them
    stopped again once its scrub step had nothing left."""
    served = _start(run_daemon, runs_env)
    run_ids = [str(_completed_run(runs_env, P1)["run_id"]) for _ in range(count)]
    _wait_for_scrub(runs_env)
    assert served.stop() == 0, served.output()
    return run_ids


def test_prompt_text_leaves_the_store_files_once_the_turn_leaves_queued(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A resumed turn that failed at its start and one that started both lose
    their text, and once the scrub reports nothing pending neither text is in
    any store file, event, audit record or CLI output."""
    _seed_marker(runs_env, RESUME_REJECT_MARKER, "no rollout\n")
    _start(run_daemon, runs_env)
    with _pinned_store(runs_env):
        run_id = str(_completed_run(runs_env, P1)["run_id"])
        refused = _resume(runs_env, run_id, P2, "--wait")
        assert refused.returncode == 1, _cli_output(refused)
        assert json.loads(refused.stdout)["error"] == "thread_missing", refused.stdout
        resumed = _resume(runs_env, run_id, P3, "--wait")
        assert resumed.returncode == 0, _cli_output(resumed)
        assert [
            (row["state"], row["prompt"]) for row in _turn_rows(runs_env, run_id)
        ] == [
            ("completed", None),
            ("failed", None),
            ("completed", None),
        ]
        _wait_for_scrub(runs_env)
        for prompt in (P2, P3):
            assert _store_files_holding(runs_env, prompt) == [], prompt
    shown = runs_env.run_cli(*_run_id_args(runs_env, "show", run_id))
    audit = runs_env.audit_log.read_text(encoding="utf-8")
    outputs = [refused, resumed, shown]
    for prompt in (P2, P3):
        assert prompt not in json.dumps(_events(runs_env, run_id))
        assert prompt not in audit
        for result in outputs:
            assert prompt not in result.stdout + result.stderr


def test_prompt_scrub_survives_a_crash(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after a prompt's clearing commit and before any
    checkpoint leaves the old copy in the WAL. The next start scrubs it before
    it reports READY=1."""
    [run_id] = _settled_runs(run_daemon, runs_env, 1)
    observer = tmp_path / "kill-after-mark-running.jsonl"
    killed = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("kill_after_mark_running", observer),
    )
    with _pinned_store(runs_env):
        queued = _resume(runs_env, run_id, P2)
        assert queued.returncode == 0, _cli_output(queued)
        assert killed.proc.wait(timeout=RECOVERY_WAIT_SECONDS) == -9, killed.output()
        assert _observer_lines(observer) == [{"fault": "kill_after_mark_running"}]
        assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None, None]
        # The clear committed, and the old copy is still there to scrub.
        assert _store_files_holding(runs_env, P2) != []

        held_at = tmp_path / "hold-after-ready.jsonl"
        release = tmp_path / "release-after-ready"
        _start(
            run_daemon,
            runs_env,
            launcher=_fault_launcher("hold_after_ready", held_at, release),
        )
        _wait_for_observer_line(held_at, {"fault": "hold_after_ready"})
        try:
            assert _store_files_holding(runs_env, P2) == []
            assert _scrub_pending(runs_env) == 0
        finally:
            release.touch()


def test_prompt_cleared_during_a_checkpoint_is_still_scrubbed(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A prompt cleared after the scrub's checkpoint returned and before it
    reset the flag is not covered by that checkpoint, so the flag stays up
    and the next pass scrubs it: the flag never reads 0 while a cleared
    prompt's old copy can still sit in the WAL (R9)."""
    first_id, second_id = _settled_runs(run_daemon, runs_env, 2)
    observer = tmp_path / "hold-after-checkpoint.jsonl"
    release = tmp_path / "release-checkpoint"
    _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("hold_after_checkpoint", observer, release),
    )
    with _pinned_store(runs_env):
        first = _resume(runs_env, first_id, P2)
        assert first.returncode == 0, _cli_output(first)
        try:
            _wait_for_observer_line(observer, {"fault": "hold_after_checkpoint"})
            # The daemon's loop is held, so nothing claims the second run's
            # turn: it waits queued with its text, and the stop clears it.
            second = _resume(runs_env, second_id, P3)
            assert second.returncode == 0, _cli_output(second)
            assert json.loads(second.stdout)["state"] == "queued", second.stdout
            stopped = runs_env.run_cli(*_run_id_args(runs_env, "stop", second_id))
            assert stopped.returncode == 0, _cli_output(stopped)
            assert [row["prompt"] for row in _turn_rows(runs_env, second_id)] == [
                None,
                None,
            ]
            assert _store_files_holding(runs_env, P3) != []
        finally:
            release.touch()
        _wait_for_scrub(runs_env)
        for prompt in (P2, P3):
            assert _store_files_holding(runs_env, prompt) == [], prompt
