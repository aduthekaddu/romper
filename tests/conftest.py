"""Shared fixtures for the runs tests."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

READY_TIMEOUT_SECONDS = 30.0
CLI_TIMEOUT_SECONDS = 30.0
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
    """A `romper run daemon` process and the first message it sent to
    NOTIFY_SOCKET, or None if it exited or timed out first."""

    proc: subprocess.Popen[bytes]
    notify: str | None
    stdout_path: Path
    stderr_path: Path

    def stdout(self) -> str:
        return self.stdout_path.read_text(encoding="utf-8")

    def output(self) -> str:
        stderr = self.stderr_path.read_text(encoding="utf-8")
        return f"rc={self.proc.poll()}\nstdout:\n{self.stdout()}\nstderr:\n{stderr}"

    def stop(self) -> None:
        """End this daemon now, so its local root stops changing. This is a
        kill, as every teardown is until B10, so settle the runs it owns
        before calling it."""
        self.proc.kill()
        self.proc.wait(timeout=CLI_TIMEOUT_SECONDS)


def assert_no_per_run_lock(local_root: Path) -> None:
    """A daemon run takes no per-run lock: only the per-run owner path creates
    launch.lock and owner.lock, in the run directory."""
    locks = sorted(
        str(path)
        for name in ("launch.lock", "owner.lock")
        for path in local_root.rglob(name)
    )
    assert locks == [], locks


def _stop_active_runs(local_root: Path) -> None:
    root = ["--local-root", str(local_root), "--json"]
    listed = subprocess.run(
        [romper_executable(), "run", "list", *root],
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    try:
        runs = json.loads(listed.stdout)["runs"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return
    for run in runs:
        if run.get("state") in ACTIVE_RUN_STATES:
            subprocess.run(
                [romper_executable(), "run", "stop", str(run["run_id"]), *root],
                capture_output=True,
                timeout=CLI_TIMEOUT_SECONDS,
                check=False,
            )


@pytest.fixture
def run_daemon() -> Iterator[Callable[..., RunDaemon]]:
    """Start `romper run daemon` for a local root and wait for its first
    NOTIFY_SOCKET message. A launcher, such as a test driver, can run the
    daemon. Teardown stops the runs still active under each root, SIGKILLs its
    daemon, then asserts that no per-run lock was left under the root: only the
    per-run owner path makes those, so their absence shows the runs of this
    test went through the daemon."""
    work = Path(tempfile.mkdtemp(prefix="romper-daemon-"))
    started: list[tuple[RunDaemon, Path]] = []

    def start(
        local_root: Path, config: Path, *, launcher: Sequence[str] = ()
    ) -> RunDaemon:
        name = str(len(started))
        notify_path = work / f"{name}.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.bind(str(notify_path))
            sock.settimeout(0.1)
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
            daemon = RunDaemon(proc, None, Path(out.name), Path(err.name))
            started.append((daemon, local_root))
            deadline = time.monotonic() + READY_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                try:
                    daemon.notify = sock.recv(4096).decode("utf-8")
                    break
                except TimeoutError:
                    if proc.poll() is not None:
                        break
        return daemon

    yield start
    try:
        for daemon, local_root in started:
            if daemon.proc.poll() is None:
                _stop_active_runs(local_root)
    finally:
        for daemon, _ in started:
            daemon.proc.kill()
        try:
            for daemon, _ in started:
                daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
            for _, local_root in started:
                assert_no_per_run_lock(local_root)
        finally:
            shutil.rmtree(work)
