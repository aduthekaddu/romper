"""The run daemon: one process that owns every daemon run under a root.

It holds the daemon lock while it serves, checks the store schema, settles
every run an earlier daemon left active, sends READY=1 to NOTIFY_SOCKET, then
claims queued runs oldest first and drives each one in its own thread. It
installs no signal handler.
"""

import fcntl
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import NoReturn

from romper.runs import RepoConfig, RunError, driver, store, worktree
from romper.runs.audit import RunsAudit
from romper.runs.layout import RunsLayout, lock_is_held

POLL_INTERVAL_SECONDS = 0.1
# A CLI probe holds a shared lock for a moment. Outwait it before refusing.
LOCK_WAIT_SECONDS = 1.0
# How long a restart waits for a dead daemon's worker to drop its lock.
DRAIN_GRACE_SECONDS = 10.0
# Why a run that a dead daemon left active could not be finished.
CRASH_REASON = "daemon_crashed"
WORKER_HELD_REASON = "worker_unavailable"
SNAPSHOT_STATES = frozenset({"starting", "running", "stopping"})


class Drain(Enum):
    """Whether a run's worker can still write to its run directory."""

    NOT_NEEDED = "not_needed"
    FREE = "free"
    HELD = "held"


class Snapshot(Enum):
    """What capturing the worker's unfinished work produced."""

    NOT_NEEDED = "not_needed"
    VERIFIED = "verified"
    FAILED = "failed"


@dataclass(frozen=True)
class Settle:
    """The row recovery writes for one run."""

    state: str
    snapshot_status: str
    resumable: int


FAILED_SETTLE = Settle("failed", "failed", 0)


def needs_snapshot(state: str, worktree_ready: bool) -> bool:
    """Whether this run's worktree must be captured before it settles."""
    return worktree_ready and state in SNAPSHOT_STATES


def decide(
    *, state: str, worktree_ready: bool, drain: Drain, snapshot: Snapshot
) -> Settle | None:
    """The recovery rule table. None leaves the run as it is.

    It reads no disk and writes nothing, so a shutdown can apply the same
    rules as a restart.
    """
    if state not in store.ACTIVE_RUN_STATES:
        raise ValueError(f"{state} is not an active run state")
    if state == "queued":
        # It never started, so it is simply claimed again.
        return None
    if drain is Drain.HELD or snapshot is Snapshot.FAILED:
        # Fail closed: a worker that may still write, and work that cannot be
        # captured safely, are never reported as resumable.
        return FAILED_SETTLE
    if not worktree_ready:
        # Nothing durable was built, so there is nothing to capture or resume.
        # A requested stop still happened.
        return Settle("stopped", "pending", 0) if state == "stopping" else FAILED_SETTLE
    if snapshot is not Snapshot.VERIFIED:
        return FAILED_SETTLE
    if state == "stopping":
        return Settle("stopped", "verified", 1)
    return Settle("interrupted", "verified", 1)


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


def _worker_lock_held(layout: RunsLayout, run_id: str) -> bool:
    """Whether a worker of this run can still write to its run directory. A
    missing run directory or lock file means no worker ever started."""
    try:
        run_dir_fd = layout.open_run_dir(run_id, create=False)
    except FileNotFoundError:
        return False
    try:
        try:
            lock_fd = layout.open_worker_lock(run_dir_fd, create=False)
        except FileNotFoundError:
            return False
        try:
            return lock_is_held(lock_fd)
        finally:
            os.close(lock_fd)
    finally:
        os.close(run_dir_fd)


def _drain_worker(layout: RunsLayout, run_id: str) -> Drain:
    """Wait a bounded grace for the run's worker lock to be free. It never
    signals a PID read from storage."""
    deadline = time.monotonic() + DRAIN_GRACE_SECONDS
    while True:
        if not _worker_lock_held(layout, run_id):
            return Drain.FREE
        if time.monotonic() >= deadline:
            return Drain.HELD
        time.sleep(POLL_INTERVAL_SECONDS)


def _apply(
    runs: store.RunStore,
    audit: RunsAudit,
    run: store.ActiveRun,
    settle: Settle | None,
    *,
    reason: str,
    snapshot: worktree.SnapshotResult | None = None,
    before_commit: Callable[[], None] | None = None,
) -> None:
    """Record the decision, then write it. The audit record goes first, so no
    run settles unrecorded; a failed audit write stops the daemon."""
    if settle is None:
        return
    failed = settle.state == "failed"
    try:
        audit.record_recovery(
            run_id=run.run_id,
            repo=run.repo,
            outcome=settle.state,
            reason=reason if failed else None,
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None
    runs.settle_recovered_run(
        run_id=run.run_id,
        turn_id=run.turn_id,
        state=settle.state,
        snapshot_status=settle.snapshot_status,
        resumable=settle.resumable,
        finished_at=driver.MonotonicClock().now(),
        revision_sha=None if snapshot is None else snapshot.revision_sha,
        tree_sha=None if snapshot is None else snapshot.tree_sha,
        reason=reason if failed else None,
        before_commit=before_commit,
    )


def _recover_run(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    run: store.ActiveRun,
) -> None:
    """Settle one run an earlier daemon left active."""
    drain = _drain_worker(layout, run.run_id)
    if drain is Drain.HELD or not needs_snapshot(run.state, run.worktree_ready):
        _apply(
            runs,
            audit,
            run,
            decide(
                state=run.state,
                worktree_ready=run.worktree_ready,
                drain=drain,
                snapshot=Snapshot.NOT_NEEDED,
            ),
            reason=WORKER_HELD_REASON if drain is Drain.HELD else CRASH_REASON,
        )
        return

    run_dir_fd = layout.open_run_dir(run.run_id, create=False)
    try:
        run_dir = layout.run_dir(run.run_id)
        try:
            snapshot = worktree.capture_snapshot(
                run_dir_fd, run_dir, run.base_sha, layout
            )
        except (RunError, OSError) as error:
            reason = error.code if isinstance(error, RunError) else "snapshot_unsafe"
            _apply(
                runs,
                audit,
                run,
                decide(
                    state=run.state,
                    worktree_ready=run.worktree_ready,
                    drain=drain,
                    snapshot=Snapshot.FAILED,
                ),
                reason=reason,
            )
            return
        _apply(
            runs,
            audit,
            run,
            decide(
                state=run.state,
                worktree_ready=run.worktree_ready,
                drain=drain,
                snapshot=Snapshot.VERIFIED,
            ),
            reason=CRASH_REASON,
            snapshot=snapshot,
            before_commit=lambda: worktree.publish_snapshot_refs(
                run_dir_fd, run_dir, snapshot.revision_sha, layout
            ),
        )
    finally:
        os.close(run_dir_fd)


def recover(layout: RunsLayout, runs: store.RunStore, audit: RunsAudit) -> None:
    """Settle every run an earlier daemon left active, before serving."""
    for run in runs.active_runs():
        _recover_run(layout, runs, audit, run)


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
        recover(layout, runs, RunsAudit(layout))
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
