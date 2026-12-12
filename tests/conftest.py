"""Shared fixtures for the runs tests."""

import fcntl
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

READY_TIMEOUT_SECONDS = 30.0
CLI_TIMEOUT_SECONDS = 30.0
# The daemon's own shutdown budget is 60 s, so a test that waits longer than
# that for a graceful stop is waiting for something that will never come.
SHUTDOWN_TIMEOUT_SECONDS = 75.0
ACTIVE_RUN_STATES = frozenset({"queued", "starting", "running", "stopping"})
# The lock every worker of a run holds while it can still write to the run.
WORKER_LOCK_FILE = "worker.lock"


def romper_executable() -> str:
    candidate = Path(sys.executable).with_name("romper")
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    found = shutil.which("romper")
    assert found is not None, "installed romper console executable not found"
    return found


@dataclass
class RunDaemon:
    """A `romper run daemon` process, the socket it reports readiness to, and
    the first message it sent, or None if it exited or timed out first."""

    proc: subprocess.Popen[bytes]
    notify: str | None
    stdout_path: Path
    stderr_path: Path
    sock: socket.socket
    notified: list[str] = field(default_factory=list)

    def stdout(self) -> str:
        return self.stdout_path.read_text(encoding="utf-8")

    def output(self) -> str:
        stderr = self.stderr_path.read_text(encoding="utf-8")
        return (
            f"rc={self.proc.poll()}\nnotified={self.notified}\n"
            f"stdout:\n{self.stdout()}\nstderr:\n{stderr}"
        )

    def read_notify(self, timeout: float) -> str | None:
        """The next sd_notify message, or None if none arrives in time."""
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            self.sock.settimeout(min(0.1, remaining))
            try:
                message = self.sock.recv(4096).decode("utf-8")
            except TimeoutError:
                continue
            self.notified.append(message)
            return message
        return None

    def wait_for_notify(
        self, message: str, *, timeout: float = CLI_TIMEOUT_SECONDS
    ) -> None:
        deadline = time.monotonic() + timeout
        while message not in self.notified:
            assert (
                self.read_notify(max(0.0, deadline - time.monotonic())) is not None
            ), f"{message} never arrived: {self.output()}"

    def stop(self, *, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> int:
        """Ask this daemon to shut down, the way systemd does, and wait for it.
        It settles the runs it owns before it exits, so a caller needs no stop
        of its own. Returns its exit code."""
        os.kill(self.proc.pid, signal.SIGTERM)
        return self.proc.wait(timeout=timeout)


@dataclass(frozen=True)
class SeenProcess:
    """A host process as teardown first saw it. The start time is field 22 of
    /proc/<pid>/stat, so a later pid with the same number is not this one."""

    pid: int
    start_time: int
    pgid: int


def _see(pid: int) -> SeenProcess | None:
    """This host pid as it is now, or None once it is gone."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        pgid = os.getpgid(pid)
    except (OSError, ValueError):
        return None
    # The command name, field 2, may hold spaces and parentheses, so the
    # fields are counted from after its last parenthesis, which is field 3.
    return SeenProcess(pid, int(stat_line.rsplit(")", 1)[1].split()[19]), pgid)


def _open_file(pid: str, descriptor: str) -> tuple[str, str, bool] | None:
    """The mount and inode this descriptor opened, and whether it holds an
    flock, all from one read of /proc/<pid>/fdinfo/<fd>.

    The kernel writes that file from one open file description, so the inode
    and the locks it names belong to one file, even if the process puts
    another file at that number meanwhile. A mount id names one mount, and a
    mount sits on one filesystem, so the mount and the inode name one file.

    An flock belongs to the description, not to the process that took it, so
    this tells a worker, which took the lock, from a process that only opened
    the same file. Every process sharing the description reports the lock, so
    this also finds a child holding the lock its exited leader took, which
    /proc/locks, naming one pid per lock, would not.
    """
    try:
        info = Path(f"/proc/{pid}/fdinfo/{descriptor}").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = {}
    flocked = False
    for line in info.splitlines():
        key, _, value = line.partition(":")
        if key == "lock":
            flocked = flocked or "FLOCK" in value
        else:
            fields[key] = value.strip()
    if "mnt_id" not in fields or "ino" not in fields:
        return None
    return fields["mnt_id"], fields["ino"], flocked


def _lock_holders(lock_path: Path) -> list[SeenProcess]:
    """Every host process whose descriptor holds an flock on this lock file.

    A worker holds its run's lock through a descriptor it inherited, so these
    are the run's workers by their host pids, whatever namespace they run in.
    A pid a fixture reports about itself may be an id of its sandbox's pid
    namespace, so nothing a marker says is used here. A process that has the
    file open but holds no lock on it is not a worker, free lock or held, and
    teardown ends nothing but the workers of the runs it started.

    The daemon opened each worker's descriptor through this path in this
    mount namespace, so it names the mount this process finds here.
    """
    try:
        lock_fd = os.open(lock_path, os.O_PATH)
    except OSError:
        return []
    try:
        lock = os.fstat(lock_fd)
        lock_file = _open_file("self", str(lock_fd))
    finally:
        os.close(lock_fd)
    assert lock_file is not None, f"/proc/self/fdinfo names no inode of {lock_path}"
    mount, inode, _ = lock_file
    holders = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            descriptors = os.listdir(f"/proc/{entry.name}/fd")
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                opened = os.stat(f"/proc/{entry.name}/fd/{descriptor}")
            except OSError:
                continue
            if (opened.st_dev, opened.st_ino) == (lock.st_dev, lock.st_ino):
                # The stat only picks candidates: by the next read the number
                # may name another file, so the file and its lock come from
                # one read.
                if _open_file(entry.name, descriptor) != (mount, inode, True):
                    continue
                seen = _see(int(entry.name))
                if seen is not None:
                    holders.append(seen)
                break
    return holders


def _kill_worker_group(seen: SeenProcess) -> bool:
    """Kill the group of a process teardown saw, and say whether it did.

    A group id alone does not say whose group it is: once every member is
    gone, the kernel can give that number to an unrelated group leader. So the
    group is signalled only while the process teardown saw, the same pid with
    the same start time, is still in it. Group 1 and below, and this test's
    own group, are never signalled: killpg(1) is kill(-1), every process of
    this user.
    """
    if min(seen.pid, seen.pgid) <= 1 or seen.pgid == os.getpgid(0):
        raise AssertionError(f"teardown refused to signal {seen}")
    if _see(seen.pid) != seen:
        return False
    try:
        os.killpg(seen.pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _held_worker_locks(local_root: Path) -> list[str]:
    """The runs of this root whose worker lock is still held.

    Every worker holds its run's `worker.lock` through a descriptor it
    inherited, for as long as any process of its group can write to the run.
    So once every daemon of a root has stopped, a lock this process cannot
    take names a worker that no stop reached, whether or not that worker ever
    recorded a marker for itself.
    """
    held = []
    for lock_path in sorted(local_root.rglob(WORKER_LOCK_FILE)):
        try:
            lock_fd = os.open(lock_path, os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except BlockingIOError:
            held.append(str(lock_path))
        finally:
            os.close(lock_fd)
    return held


def _end_outlived_workers(local_roots: Sequence[Path]) -> None:
    """End every worker of these roots that outlived its daemon, then fail if
    there was one.

    No worker may outlive the daemon that started it, and killing the daemon
    alone does not end one: each worker runs in its own session. Every daemon
    of every root has stopped by now, so a run whose worker lock is still
    held is a worker no stop reached, and the processes holding it are that
    worker. The locks are read before anything is killed, because killing a
    worker drops the lock that shows it was there.
    """
    locked = [
        lock for local_root in local_roots for lock in _held_worker_locks(local_root)
    ]
    holders = [
        seen
        for local_root in local_roots
        for lock_path in sorted(local_root.rglob(WORKER_LOCK_FILE))
        for seen in _lock_holders(lock_path)
    ]
    ended = [seen for seen in holders if _kill_worker_group(seen)]
    for local_root in local_roots:
        assert_no_per_run_lock(local_root)
    assert locked == [] and ended == [], (
        f"workers outlived their daemon, holding: {locked}; ended: {ended}"
    )


def assert_no_per_run_lock(local_root: Path) -> None:
    """No run takes an owner lock. The daemon lock alone says who owns a run,
    and a run's worker.lock only says whether its worker can still write, so
    nothing may bring back launch.lock or owner.lock in a run directory."""
    locks = sorted(
        str(path)
        for name in ("launch.lock", "owner.lock")
        for path in local_root.rglob(name)
    )
    assert locks == [], locks


@pytest.fixture
def run_daemon() -> Iterator[Callable[..., RunDaemon]]:
    """Start `romper run daemon` for a local root and wait for its first
    NOTIFY_SOCKET message. A launcher, such as a test driver, can run the
    daemon. Teardown asks each daemon to shut down with SIGTERM, which settles
    the runs it still owns, then asserts that no per-run lock was left under
    the root."""
    work = Path(tempfile.mkdtemp(prefix="romper-daemon-"))
    started: list[tuple[RunDaemon, Path]] = []

    def start(
        local_root: Path,
        config: Path,
        *,
        launcher: Sequence[str] = (),
        expect_ready: bool = True,
        host: bool = False,
    ) -> RunDaemon:
        """With expect_ready off, return as soon as the process is started: a
        test whose fault gate holds the daemon before it reports readiness
        would otherwise spend the whole ready timeout waiting for a message
        that cannot arrive yet."""
        name = str(len(started))
        notify_path = work / f"{name}.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(str(notify_path))
        with (
            open(work / f"{name}.out", "wb") as out,
            open(work / f"{name}.err", "wb") as err,
        ):
            proc = subprocess.Popen(
                [
                    *(launcher or [romper_executable()]),
                    "run",
                    "daemon",
                    *(
                        []
                        if host
                        else ["--config", str(config), "--local-root", str(local_root)]
                    ),
                    "--json",
                ],
                cwd=local_root,
                env={**os.environ, "NOTIFY_SOCKET": str(notify_path)},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
        daemon = RunDaemon(proc, None, Path(out.name), Path(err.name), sock)
        started.append((daemon, local_root))
        if not expect_ready:
            return daemon
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            daemon.notify = daemon.read_notify(0.1)
            if daemon.notify is not None or proc.poll() is not None:
                break
        return daemon

    yield start
    try:
        for daemon, _ in started:
            if daemon.proc.poll() is None:
                try:
                    daemon.stop()
                except subprocess.TimeoutExpired:
                    daemon.proc.kill()
                    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
        _end_outlived_workers([local_root for _, local_root in started])
    finally:
        for daemon, _ in started:
            daemon.sock.close()
        shutil.rmtree(work)
