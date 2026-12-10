"""Shared fixtures for the runs tests."""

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
        wait_ready: bool = True,
    ) -> RunDaemon:
        """With wait_ready off, return as soon as the process is started: a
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
                    "--config",
                    str(config),
                    "--local-root",
                    str(local_root),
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
        if not wait_ready:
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
        for _, local_root in started:
            assert_no_per_run_lock(local_root)
    finally:
        for daemon, _ in started:
            daemon.sock.close()
        shutil.rmtree(work)
