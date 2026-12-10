"""What the runs fixtures check after a daemon stops.

Teardown has to end every worker of every root it started, and nothing else.
These tests hold that rule against the three cases it has to get right: a
group whose leader exited, a group id that belongs to someone else, and a
worker that recorded no marker at all.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import (
    WORKER_LOCK_FILE,
    _end_outlived_workers,
    _held_worker_locks,
    _in_group,
    _kill_worker_group,
)

GONE_TIMEOUT_SECONDS = 5.0
# A child that outlives every test of this file would be a leak of its own.
IDLE_CHILD = "import time; time.sleep(30)"
# A leader that reports the child it leaves behind, then exits.
LEADER_LEAVES_CHILD = (
    "import os, sys, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    time.sleep(30)\n"
    "else:\n"
    "    sys.stdout.write(f'{pid}\\n')\n"
    "    sys.stdout.flush()\n"
)


def _own_session(script: str, **kwargs: object) -> subprocess.Popen:
    """One process in a session and group of its own, as a worker runs."""
    return subprocess.Popen(
        [sys.executable, "-I", "-c", script],
        start_new_session=True,
        **kwargs,  # type: ignore[arg-type]
    )


def _wait_gone(pid: int, pgid: int) -> bool:
    deadline = time.monotonic() + GONE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if not _in_group(pid, pgid):
            return True
        time.sleep(0.02)
    return False


def test_teardown_kills_a_worker_group_whose_leader_exited() -> None:
    """A group whose leader has exited is still the worker's group while a
    child of it lives, and teardown ends it. A check on the leader alone would
    report the group gone and leave the child running."""
    leader = _own_session(LEADER_LEAVES_CHILD, stdout=subprocess.PIPE, text=True)
    assert leader.stdout is not None
    child_pid = int(leader.stdout.readline().strip())
    pgid = leader.pid
    try:
        assert leader.wait(timeout=GONE_TIMEOUT_SECONDS) == 0
        assert _in_group(child_pid, pgid), "the child left its leader's group"

        assert _kill_worker_group(pgid, (leader.pid, child_pid)) is True
        assert _wait_gone(child_pid, pgid), "the child outlived the teardown"
    finally:
        leader.stdout.close()
        if _in_group(child_pid, pgid):
            os.kill(child_pid, signal.SIGKILL)


def test_teardown_leaves_a_group_no_recorded_worker_is_in() -> None:
    """A group id says nothing by itself: the kernel can give the number of a
    group whose members have all gone to an unrelated new group leader. So
    teardown signals a group only while a pid a marker recorded is still in
    it, and here none is."""
    other = _own_session(IDLE_CHILD)
    try:
        # This test process is alive and in a group of its own, which is every
        # way a recorded pid can fail to belong to the group under the marker.
        assert _kill_worker_group(other.pid, (os.getpid(),)) is False
        assert other.poll() is None, "teardown killed a group of its own choosing"
    finally:
        os.killpg(other.pid, signal.SIGKILL)
        other.wait(timeout=GONE_TIMEOUT_SECONDS)


def test_teardown_reports_a_worker_that_recorded_no_marker(tmp_path: Path) -> None:
    """A worker with no marker is still a worker that outlived its daemon. It
    holds its run's lock while it can write to the run, so teardown reads the
    locks rather than the markers alone."""
    run_dir = tmp_path / "state" / "runs" / "runnomarker"
    run_dir.mkdir(parents=True)
    lock_path = run_dir / WORKER_LOCK_FILE
    lock_path.touch(mode=0o600)
    assert _held_worker_locks(tmp_path) == [], "a free lock named a live worker"

    lock_fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _held_worker_locks(tmp_path) == [str(lock_path)]
    finally:
        os.close(lock_fd)
    assert _held_worker_locks(tmp_path) == []


def _plant_run(local_root: Path, run_id: str, marker: dict[str, object] | None) -> Path:
    """One run directory of a root, with a worker lock nobody holds and, with
    a marker, the file a held fixture writes about itself."""
    run_dir = local_root / "state" / "runs" / run_id
    (run_dir / "worktree").mkdir(parents=True)
    lock_path = run_dir / WORKER_LOCK_FILE
    lock_path.touch(mode=0o600)
    if marker is not None:
        (run_dir / "worktree" / "fixture-hold-ready.txt").write_text(
            json.dumps(marker) + "\n", encoding="utf-8"
        )
    return lock_path


def _record_signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Record every signal teardown sends instead of sending it."""
    sent: list[tuple[str, int, int]] = []

    def kill(pid: int, sig: int) -> None:
        sent.append(("kill", pid, sig))

    def killpg(pgid: int, sig: int) -> None:
        sent.append(("killpg", pgid, sig))

    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    return sent


def _teardown_outcome(local_root: Path) -> AssertionError | None:
    try:
        _end_outlived_workers([local_root])
    except AssertionError as error:
        return error
    return None


def test_teardown_never_signals_a_group_a_sandboxed_marker_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandboxed fixture reports the ids of its own pid namespace, where it
    is pid 2 in group 1. On the host, group 1 is init's, and killpg(1) is
    kill(-1): every process of this user. Teardown decides from host facts
    alone, so a marker's ids are never signalled, and a root whose worker lock
    is free has no worker to end."""
    _plant_run(tmp_path, "sandboxed", {"pgid": 1, "worker_pid": 2, "child_pid": 3})
    sent = _record_signals(monkeypatch)

    outcome = _teardown_outcome(tmp_path)

    assert sent == [], f"teardown signalled ids a marker reported: {sent}"
    assert outcome is None, outcome


def test_teardown_never_signals_a_live_group_a_marker_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group id a marker names may by now lead an unrelated group, or never
    have been a host id at all. Teardown does not treat that id as a member of
    its own group: with the run's lock free, it signals nothing."""
    other = _own_session(IDLE_CHILD)
    try:
        _plant_run(
            tmp_path,
            "reused",
            {"pgid": other.pid, "worker_pid": other.pid, "child_pid": other.pid},
        )
        sent = _record_signals(monkeypatch)

        outcome = _teardown_outcome(tmp_path)

        assert sent == [], f"teardown signalled a group a marker named: {sent}"
        assert outcome is None, outcome
    finally:
        monkeypatch.undo()
        other.kill()
        other.wait(timeout=GONE_TIMEOUT_SECONDS)


def test_teardown_ends_a_worker_that_recorded_no_marker(tmp_path: Path) -> None:
    """A worker that wrote no marker but still holds its run's lock outlived
    its daemon. Teardown ends it, found by the lock it holds, and still fails
    the test that left it."""
    lock_path = _plant_run(tmp_path, "nomarker", None)
    lock_fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        holder = _own_session(IDLE_CHILD, pass_fds=(lock_fd,))
    finally:
        os.close(lock_fd)
    try:
        with pytest.raises(AssertionError, match="outlived"):
            _end_outlived_workers([tmp_path])
        try:
            holder.wait(timeout=GONE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail("teardown reported the worker and left it running")
        assert _held_worker_locks(tmp_path) == []
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=GONE_TIMEOUT_SECONDS)
