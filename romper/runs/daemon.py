"""The run daemon: one process that owns every daemon run under a root.

It holds the daemon lock while it serves, checks the store schema, sends
READY=1 to NOTIFY_SOCKET, then claims queued runs oldest first and drives
each one in its own thread. It installs no signal handler.
"""

import fcntl
import os
import socket
import threading
import time
from typing import NoReturn

from romper.runs import RepoConfig, RunError, driver, store
from romper.runs.layout import RunsLayout

POLL_INTERVAL_SECONDS = 0.1
# A CLI probe holds a shared lock for a moment. Outwait it before refusing.
LOCK_WAIT_SECONDS = 1.0


def _take_lock(lock_fd: int) -> None:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RunError(
                    "daemon_running", "a run daemon already serves this root"
                ) from None
            time.sleep(0.01)


def _notify(message: str) -> None:
    """Send one sd_notify message when NOTIFY_SOCKET names a socket path or an
    @ abstract address."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message.encode("utf-8"), address)


def serve(layout: RunsLayout, repos: dict[str, RepoConfig]) -> NoReturn:
    """Serve the root until the process is killed."""
    lock_fd = layout.open_daemon_lock(create=True)
    try:
        _take_lock(lock_fd)
        runs = store.RunStore(layout)
        runs.check_schema()
        _notify("READY=1")
        while True:
            for run_id in runs.queued_run_ids():
                claim = runs.claim_run(run_id)
                if claim is None:
                    continue
                try:
                    threading.Thread(
                        target=driver.drive_claimed_run,
                        args=(layout, repos.get(claim.repo), claim),
                        daemon=True,
                    ).start()
                except RuntimeError:
                    # The thread could not start, so no thread owns the claimed
                    # run. Settle it here and keep serving.
                    driver.fail_run(
                        runs,
                        claim.run_id,
                        claim.turn_id,
                        "run_failed",
                        driver.MonotonicClock(),
                    )
            time.sleep(POLL_INTERVAL_SECONDS)
    finally:
        os.close(lock_fd)
