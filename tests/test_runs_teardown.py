"""What the runs fixtures check after a daemon stops.

Teardown has to end every worker of every root it started, and nothing else.
It decides from host facts alone: the processes holding a run's worker lock,
and their groups. A pid a fixture reports about itself may be an id of its
sandbox's pid namespace, so a marker never decides what is signalled. These
tests hold that rule against the cases it has to get right.
"""

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    WORKER_LOCK_FILE,
    SeenProcess,
    _end_outlived_workers,
    _held_worker_locks,
    _kill_worker_group,
    _see,
)

GONE_TIMEOUT_SECONDS = 5.0
# A child that outlives every test of this file would be a leak of its own.
IDLE_CHILD = "import time; time.sleep(30)"
# A leader that reports the child it leaves behind, then exits. The child
# keeps every descriptor the leader had, the run's lock among them.
LEADER_LEAVES_CHILD = (
    "import os, sys, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    time.sleep(30)\n"
    "else:\n"
    "    sys.stdout.write(f'{pid}\\n')\n"
    "    sys.stdout.flush()\n"
)
# The same for an NDJSON worker, which names the child in a frame and ends its
# turn. The child gives up stdout, so the end of the worker's output is seen.
TURN_LEAVES_CHILD = (
    "import json, os, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    os.close(1)\n"
    "    time.sleep(30)\n"
    "else:\n"
    "    for frame in ({'type': 'message', 'text': str(pid)},\n"
    "                  {'type': 'done', 'outcome': 'completed'}):\n"
    "        print(json.dumps(frame), flush=True)\n"
)
# A process that opens a run's lock file and takes no lock on it, as anything
# reading the state of a run may.
OPENS_LOCK = (
    "import os, sys, time\n"
    "os.open({path!r}, os.O_RDONLY)\n"
    "sys.stdout.write('open\\n')\n"
    "sys.stdout.flush()\n"
    "time.sleep(30)\n"
)

# A process that opens a run's lock file and takes no lock on it, then, when
# told, puts at that descriptor's number another file it holds an flock on.
SWAPS_LOCK = (
    "import fcntl, os, sys\n"
    "fd = os.open({path!r}, os.O_RDONLY)\n"
    "sys.stdout.write(f'{{fd}}\\n')\n"
    "sys.stdout.flush()\n"
    "sys.stdin.readline()\n"
    "other = os.open({other!r}, os.O_RDONLY)\n"
    "fcntl.flock(other, fcntl.LOCK_EX)\n"
    "os.dup2(other, fd)\n"
    "os.close(other)\n"
    "sys.stdout.write('swapped\\n')\n"
    "sys.stdout.flush()\n"
    "sys.stdin.readline()\n"
)


def _own_session(script: str, **kwargs: object) -> subprocess.Popen:
    """One process in a session and group of its own, as a worker runs."""
    return subprocess.Popen(
        [sys.executable, "-I", "-c", script],
        start_new_session=True,
        **kwargs,  # type: ignore[arg-type]
    )


def _in_group(pid: int, pgid: int) -> bool:
    try:
        return os.getpgid(pid) == pgid
    except ProcessLookupError:
        return False


def _wait_gone(pid: int, pgid: int) -> bool:
    deadline = time.monotonic() + GONE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if not _in_group(pid, pgid):
            return True
        time.sleep(0.02)
    return False


def _holding(lock_path: Path, script: str, **kwargs: object) -> subprocess.Popen:
    """Start a worker that holds this run's lock through a descriptor it
    inherited, and keep no copy of that descriptor here."""
    lock_fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _own_session(script, pass_fds=(lock_fd,), **kwargs)
    finally:
        os.close(lock_fd)


def _opening(lock_path: Path) -> subprocess.Popen:
    """Start a process in a group of its own that opens this run's lock file
    and takes no lock on it, and wait until it has it open."""
    opener = _own_session(
        OPENS_LOCK.format(path=str(lock_path)), stdout=subprocess.PIPE, text=True
    )
    assert opener.stdout is not None
    assert opener.stdout.readline() == "open\n", "the opener never opened the lock"
    return opener


def test_teardown_leaves_a_process_that_only_opened_a_free_lock(
    tmp_path: Path,
) -> None:
    """Opening a run's lock file is not holding it. With the lock free, the
    run has no worker left, so teardown reports nothing and signals nobody."""
    opener = _opening(_plant_run(tmp_path, "freelock", None))
    try:
        outcome = _teardown_outcome(tmp_path)

        assert outcome is None, outcome
        assert opener.poll() is None, "teardown killed a process that only opened it"
    finally:
        opener.kill()
        opener.wait(timeout=GONE_TIMEOUT_SECONDS)
        assert opener.stdout is not None
        opener.stdout.close()


def test_teardown_leaves_a_process_that_only_opened_a_held_lock(
    tmp_path: Path,
) -> None:
    """A held lock names one worker, not everything that has the file open.
    Teardown ends the group whose descriptor holds the lock and leaves a
    process that only opened the same file alone."""
    lock_path = _plant_run(tmp_path, "heldlock", None)
    holder = _holding(lock_path, IDLE_CHILD)
    opener = _opening(lock_path)
    try:
        with pytest.raises(AssertionError, match="outlived"):
            _end_outlived_workers([tmp_path])

        try:
            holder.wait(timeout=GONE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail("teardown reported the worker and left it running")
        assert opener.poll() is None, "teardown killed a process that only opened it"
    finally:
        for child in (holder, opener):
            if child.poll() is None:
                child.kill()
                child.wait(timeout=GONE_TIMEOUT_SECONDS)
        assert opener.stdout is not None
        opener.stdout.close()


def test_teardown_takes_a_descriptors_file_and_lock_from_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A descriptor's number can name another file by the next read. A process
    that only opened a run's lock file, then puts another file it holds an
    flock on at that number just before teardown reads the descriptor's locks,
    is no worker of the run. Teardown takes the file and its lock from one
    read, so it leaves that process alone."""
    lock_path = _plant_run(tmp_path, "swapped", None)
    other = tmp_path / "other"
    other.touch()
    swapper = _own_session(
        SWAPS_LOCK.format(path=str(lock_path), other=str(other)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert swapper.stdin is not None and swapper.stdout is not None
    fdinfo = f"/proc/{swapper.pid}/fdinfo/{swapper.stdout.readline().strip()}"
    read_text = Path.read_text
    swapped: list[str] = []

    def swap_before_the_first_read(path: Path, *args: object, **kwargs: object) -> str:
        if str(path) == fdinfo and not swapped:
            swapper.stdin.write("swap\n")
            swapper.stdin.flush()
            swapped.append(swapper.stdout.readline())
        return read_text(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", swap_before_the_first_read)
    try:
        outcome = _teardown_outcome(tmp_path)
        monkeypatch.undo()

        assert swapped == ["swapped\n"], "teardown never read the descriptor"
        assert outcome is None, outcome
        assert swapper.poll() is None, "teardown killed a process that held no run lock"
    finally:
        monkeypatch.undo()
        swapper.kill()
        swapper.wait(timeout=GONE_TIMEOUT_SECONDS)
        swapper.stdin.close()
        swapper.stdout.close()


def test_teardown_kills_a_worker_group_whose_leader_exited(tmp_path: Path) -> None:
    """A group whose leader has exited is still the worker's group while a
    child of it holds the run's lock, and teardown ends it."""
    lock_path = _plant_run(tmp_path, "leaderexited", None)
    leader = _holding(lock_path, LEADER_LEAVES_CHILD, stdout=subprocess.PIPE, text=True)
    assert leader.stdout is not None
    child_pid = int(leader.stdout.readline().strip())
    pgid = leader.pid
    try:
        assert leader.wait(timeout=GONE_TIMEOUT_SECONDS) == 0
        assert _in_group(child_pid, pgid), "the child left its leader's group"

        with pytest.raises(AssertionError, match="outlived"):
            _end_outlived_workers([tmp_path])
        assert _wait_gone(child_pid, pgid), "the child outlived the teardown"
    finally:
        leader.stdout.close()
        if _in_group(child_pid, pgid):
            os.kill(child_pid, signal.SIGKILL)


def test_teardown_leaves_a_group_whose_seen_process_is_gone() -> None:
    """A group id says nothing by itself: the kernel can give the number of a
    group whose members have all gone to an unrelated new group leader. So
    teardown signals a group only while the process it saw, the same pid with
    the same start time, is still in it."""
    other = _own_session(IDLE_CHILD)
    try:
        now = _see(other.pid)
        assert now is not None
        # The pid and group teardown saw, now held by a process that started
        # at another time.
        reused = SeenProcess(now.pid, now.start_time - 1, now.pgid)
        assert _kill_worker_group(reused) is False
        assert other.poll() is None, "teardown killed a group it never saw"

        assert _kill_worker_group(now) is True
        assert other.wait(timeout=GONE_TIMEOUT_SECONDS) == -9
    finally:
        if other.poll() is None:
            other.kill()
            other.wait(timeout=GONE_TIMEOUT_SECONDS)


@pytest.mark.parametrize("pgid", [-1, 0, 1, "own"])
def test_teardown_refuses_to_signal_init_or_its_own_group(
    pgid: int | str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one kill helper refuses group 1 and below, which killpg turns into
    every process of this user, and the test's own group, and fails loudly."""
    sent = _record_signals(monkeypatch)
    me = _see(os.getpid())
    assert me is not None
    target = me if pgid == "own" else SeenProcess(2, me.start_time, int(pgid))

    with pytest.raises(AssertionError, match="refused to signal"):
        _kill_worker_group(target)
    assert sent == []


def test_teardown_reports_a_worker_that_recorded_no_marker(tmp_path: Path) -> None:
    """A worker with no marker is still a worker that outlived its daemon. It
    holds its run's lock while it can write to the run, so teardown reads the
    locks rather than the markers."""
    lock_path = _plant_run(tmp_path, "runnomarker", None)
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
    holder = _holding(_plant_run(tmp_path, "nomarker", None), IDLE_CHILD)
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


def test_a_local_turn_proves_nothing_until_its_worker_was_reaped(
    tmp_path: Path,
) -> None:
    """A local worker's own exit is the only proof a local root has.

    A host worker runs in a scope, and the drain of that scope is what proves
    nothing of the run can write any more. A local worker runs in a process
    group instead, with no cgroup to read, so the drain had nothing to ask and
    answered proved for every local turn: a close that raised before the reap,
    and a reap whose wait ran out, both freed the agent's slot while the
    worker was still running, and the next claim could start a second worker
    of that agent beside it.

    The handle the teardown holds answers it: a leader that has not been
    reaped is a process that may still write, so the turn proves nothing and
    the run keeps its slot until the release pass finds its lock free. A turn
    that never launched holds no handle and proves what it always did.
    """
    from romper.runs import driver
    from romper.runs.layout import RunsLayout

    root = tmp_path / "local-root"
    root.mkdir(0o700)
    layout = RunsLayout.local(root)
    worker = _own_session(IDLE_CHILD)
    try:
        undrained = driver.drain_scope(layout, None, worker)
        assert undrained is not None, "a running worker proves nothing"
        assert driver.drain_scope(layout, None, None) is None

        worker.kill()
        worker.wait(timeout=GONE_TIMEOUT_SECONDS)

        assert driver.drain_scope(layout, None, worker) is None
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=GONE_TIMEOUT_SECONDS)
        layout.close()


def test_a_local_turn_whose_leader_left_a_child_proves_nothing_while_it_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reaped leader is not the whole of a local worker, and its number is
    no longer the worker's to signal.

    What a local worker starts stays in its process group. A leader that was
    reaped proves nothing about the rest of the group, so the drain asks
    whether the group still has a member. It only asks: once the leader is
    reaped and the group is empty, the kernel may give the number to a process
    of somebody else's, so a signal sent then could end a stranger.
    """
    from romper.runs import driver
    from romper.runs.layout import RunsLayout

    monkeypatch.setattr(driver, "SCOPE_GRACE_SECONDS", 0.2)
    root = tmp_path / "local-root"
    root.mkdir(0o700)
    layout = RunsLayout.local(root)
    leader = _own_session(LEADER_LEAVES_CHILD, stdout=subprocess.PIPE)
    assert leader.stdout is not None
    child_pid = int(leader.stdout.readline().strip())
    pgid = leader.pid
    try:
        assert leader.wait(timeout=GONE_TIMEOUT_SECONDS) == 0

        assert driver.drain_scope(layout, None, leader) is not None
        assert _in_group(child_pid, pgid), "the drain signalled a reaped group"

        os.kill(child_pid, signal.SIGKILL)
        assert _wait_gone(child_pid, pgid)
        assert driver.drain_scope(layout, None, leader) is None
    finally:
        leader.stdout.close()
        if _in_group(child_pid, pgid):
            os.kill(child_pid, signal.SIGKILL)
        layout.close()


def test_a_session_ends_what_its_finished_worker_left_in_its_group(
    tmp_path: Path,
) -> None:
    """A worker that exits cleanly and leaves a child running.

    The turn reads the worker's exit status before the session closes. Reading
    it by reaping the leader gave up the one moment the group could be
    signalled safely, so the child outlived the turn.
    """
    from romper.runs import driver
    from romper.runs.adapters import codex
    from romper.runs.layout import RunsLayout

    root = tmp_path / "local-root"
    root.mkdir(0o700)
    layout = RunsLayout.local(root)
    leader = _own_session(
        LEADER_LEAVES_CHILD, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
    )
    assert leader.stdin is not None and leader.stdout is not None
    child_pid = int(leader.stdout.readline().strip())
    pgid = leader.pid
    session = codex.CodexSession(
        leader,
        codex._FrameReader(leader.stdout.fileno()),
        codex._FrameWriter(leader.stdin),
        "thread",
    )
    try:
        session._finish_process(time.monotonic() + GONE_TIMEOUT_SECONDS)
        session.verify_exited()
        assert _in_group(child_pid, pgid), "the child ended before the close"

        session.close()

        assert driver.drain_scope(layout, None, leader) is None
        assert not _in_group(child_pid, pgid), "the child outlived the turn"
    finally:
        if _in_group(child_pid, pgid):
            os.kill(child_pid, signal.SIGKILL)
        leader.wait(timeout=GONE_TIMEOUT_SECONDS)
        layout.close()


def test_an_ndjson_session_ends_what_its_finished_worker_left_in_its_group(
    tmp_path: Path,
) -> None:
    """The same for a command worker, whose turn ends at its exit status."""
    from romper.runs import driver
    from romper.runs.adapters import ADAPTERS, ndjson
    from romper.runs.layout import RunsLayout
    from romper.runs.transitions import Control, TurnOutcome

    root = tmp_path / "local-root"
    root.mkdir(0o700)
    layout = RunsLayout.local(root)
    interrupt_read, interrupt_write = os.pipe()
    leader = _own_session(
        TURN_LEAVES_CHILD, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
    )
    pgid = leader.pid
    said: list[object] = []
    session = ndjson.NdjsonSession(
        leader, ADAPTERS["cli"], None, resume=False, interrupt_fd=interrupt_write
    )
    try:
        outcome = session.run_turn(
            prompt="",
            on_event=lambda kind, payload: said.append(payload["text"]),
            on_started=lambda: None,
            on_thread_id=lambda thread: None,
            on_request=lambda request: None,
            on_usage=lambda usage: None,
            read_control=lambda: (Control.RUN, None),
            check_egress=None,
            should_abandon=None,
            claim_steer=None,
            on_steer=lambda seq, reply: None,
            interrupt=ADAPTERS["cli"].interrupt,
            idle_timeout=None,
            turn_timeout=GONE_TIMEOUT_SECONDS,
        )
        assert outcome is TurnOutcome.COMPLETED
        child_pid = int(str(said[0]))
        assert _in_group(child_pid, pgid), "the child ended before the close"

        session.close()

        assert driver.drain_scope(layout, None, leader) is None
        assert not _in_group(child_pid, pgid), "the child outlived the turn"
    finally:
        os.close(interrupt_read)
        for pid in said:
            if _in_group(int(str(pid)), pgid):
                os.kill(int(str(pid)), signal.SIGKILL)
        leader.wait(timeout=GONE_TIMEOUT_SECONDS)
        layout.close()


@pytest.mark.parametrize("worker", ["acp", "cli"])
def test_a_command_worker_is_reported_before_its_session_can_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: str
) -> None:
    """A session that fails after its worker started gives nothing back, so the
    launch names the process first. The driver proves that process gone, or
    keeps the slot."""
    from romper.runs import AgentConfig, RunError, launcher
    from romper.runs.adapters import ADAPTERS, acp, base, ndjson
    from romper.runs.layout import RunsLayout
    from romper.runs.readiness import PinnedBinary

    def refuses(*args: object) -> None:
        raise RunError("worker_protocol_error", "no session")

    root = tmp_path / "local-root"
    root.mkdir(0o700)
    layout = RunsLayout.local(root)
    command = tmp_path / "worker"
    command.write_bytes(b"#!/bin/true\n")
    command.chmod(0o700)
    digest = hashlib.sha256(command.read_bytes()).hexdigest()
    started: list[subprocess.Popen[bytes]] = []
    reported: list[subprocess.Popen[bytes]] = []

    def start(**kwargs: object) -> subprocess.Popen[bytes]:
        started.append(_own_session(IDLE_CHILD, stdin=subprocess.PIPE))
        return started[-1]

    monkeypatch.setattr(launcher, "start_worker", start)
    monkeypatch.setattr(acp, "AcpSession", refuses)
    monkeypatch.setattr(ndjson, "NdjsonSession", refuses)
    context = base.LaunchContext(
        layout=layout,
        worktree=tmp_path,
        home_dir=tmp_path,
        lock_fd=-1,
        sandbox=SimpleNamespace(),  # type: ignore[arg-type]
        pinned=PinnedBinary(command, digest, None),
        thread_id=None,
        display=None,
        settings=AgentConfig(worker, worker),
        on_spawn=reported.append,
    )
    adapter = acp.AcpAdapter() if worker == "acp" else ndjson.NdjsonAdapter()
    try:
        with pytest.raises(RunError, match="no session"):
            adapter.session(ADAPTERS[worker], context)

        assert started and reported == started
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=GONE_TIMEOUT_SECONDS)
        layout.close()
