"""The run daemon: one process that owns every daemon run under a root.

It holds the daemon lock while it serves, checks the store schema, settles
every run an earlier daemon left active, sends READY=1 to NOTIFY_SOCKET, then
claims queued runs oldest first and drives each one in its own thread. When the
config names a sandbox, the daemon first checks that the binary can mount a
run's directories from a descriptor and unshare the network, and refuses to
serve the root at all when it cannot.

On SIGTERM it sends STOPPING=1, claims nothing more, lets each live worker go,
and settles what it owned with the same rule table a restart applies, inside a
budget. A run it cannot settle in budget stays active and the next start
settles it by the same rules (invariant 5).
"""

import fcntl
import os
import signal
import socket
import threading
import time
from collections.abc import Callable

from romper.runs import (
    RunError,
    RunsConfig,
    driver,
    launcher,
    scopes,
    store,
    transitions,
    worktree,
)
from romper.runs.audit import RunsAudit
from romper.runs.layout import RunsLayout, lock_is_held
from romper.runs.transitions import Drain, Settle, Snapshot, needs_snapshot

POLL_INTERVAL_SECONDS = 0.1
# A CLI probe holds a shared lock for a moment. Outwait it before refusing.
LOCK_WAIT_SECONDS = 1.0
# How long a restart waits for a dead daemon's worker to drop its lock.
DRAIN_GRACE_SECONDS = 10.0
# The whole stop, under the unit's TimeoutStopSec of 90 s.
SHUTDOWN_BUDGET_SECONDS = 60.0
# How much of that budget waits for the run threads to let their workers go.
SHUTDOWN_JOIN_SECONDS = 20.0
# Why a run that a dead daemon left active could not be finished.
CRASH_REASON = "daemon_crashed"
# Why a run its own daemon could not finish before it stopped.
SHUTDOWN_REASON = "daemon_stopping"
WORKER_HELD_REASON = "worker_unavailable"


class Shutdown:
    """Whether this daemon has been asked to stop.

    A signal handler assigns the flag and does nothing else, so it takes no
    lock and cannot deadlock with the thread it interrupts. Every reader polls
    it; nothing waits on it.
    """

    def __init__(self) -> None:
        self.requested = False

    def request(self, *_unused: object) -> None:
        self.requested = True


def decide(
    *, state: str, worktree_ready: bool, drain: Drain, snapshot: Snapshot
) -> Settle | None:
    """What a daemon start or shutdown writes for one active run. None leaves
    the run as it is.

    The rule table itself lives in `transitions.apply`, with every other run
    and turn transition, so recovery, shutdown and the commands cannot drift
    apart. This reads no disk and writes nothing, so the caller can record the
    decision before the store writes it.
    """
    if state not in transitions.ACTIVE_RUN_STATES:
        raise ValueError(f"{state} is not an active run state")
    outcome = transitions.apply(
        transitions.RunView(
            state=transitions.RunState(state), worktree_ready=worktree_ready
        ),
        transitions.RecoveryObserved(drain=drain, snapshot=snapshot),
    )
    assert isinstance(outcome, transitions.Outcome)
    if outcome.run_state is None:
        return None
    assert outcome.snapshot_status is not None
    assert outcome.resumable is not None
    return Settle(
        state=outcome.run_state.value,
        snapshot_status=outcome.snapshot_status.value,
        resumable=outcome.resumable,
    )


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


def _drain_worker(
    layout: RunsLayout, run_id: str, *, deadline: float | None = None
) -> Drain:
    """Wait a bounded grace for the run's worker lock to be free. It never
    signals a PID read from storage."""
    grace_ends = time.monotonic() + DRAIN_GRACE_SECONDS
    if deadline is not None:
        grace_ends = min(grace_ends, deadline)
    while True:
        if not _worker_lock_held(layout, run_id):
            return Drain.FREE
        if time.monotonic() >= grace_ends:
            return Drain.HELD
        time.sleep(POLL_INTERVAL_SECONDS)


def _apply(
    runs: store.RunStore,
    audit: RunsAudit,
    run: store.ActiveRun,
    settle: Settle | None,
    *,
    reason: str,
    drain: Drain,
    observed: Snapshot,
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
        drain=drain,
        snapshot=observed,
        finished_at=driver.MonotonicClock().now(),
        revision_sha=None if snapshot is None else snapshot.revision_sha,
        tree_sha=None if snapshot is None else snapshot.tree_sha,
        reason=reason if failed else None,
        before_commit=before_commit,
    )


def _drain_recorded_scope(layout: RunsLayout, run: store.ActiveRun) -> str | None:
    """Stop the scope this run's worker ran in, by the exact unit the launch
    recorded. A run with no recorded scope never reached a launch, and a local
    run never has one. No handle is passed: this daemon did not start it."""
    if run.scope_unit is None:
        return None
    try:
        record = scopes.ScopeRecord(run.scope_unit, run.scope_invocation_id)
    except ValueError:
        return "the recorded scope unit is not a run scope name"
    return driver.drain_scope(layout, record, None)


def _settle_run(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    run: store.ActiveRun,
    *,
    reason: str,
    deadline: float | None = None,
) -> None:
    """Settle one active run with the rule table: prove its worker is gone,
    capture what it left, then write the decision."""
    undrained = _drain_recorded_scope(layout, run)
    if undrained is not None:
        # A scope that may still hold a process is a worker that may still
        # write, so the run fails closed with the scope as its reason. The
        # rule table already fails a held drain closed, so this reuses it
        # rather than naming the settled row here.
        _apply(
            runs,
            audit,
            run,
            decide(
                state=run.state,
                worktree_ready=run.worktree_ready,
                drain=Drain.HELD,
                snapshot=Snapshot.NOT_NEEDED,
            ),
            reason=driver.SCOPE_UNDRAINED,
            drain=Drain.HELD,
            observed=Snapshot.NOT_NEEDED,
        )
        return
    drain = _drain_worker(layout, run.run_id, deadline=deadline)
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
            reason=WORKER_HELD_REASON if drain is Drain.HELD else reason,
            drain=drain,
            observed=Snapshot.NOT_NEEDED,
        )
        return

    run_dir_fd = layout.open_run_dir(run.run_id, create=False)
    try:
        run_dir = layout.run_dir(run.run_id)
        try:
            snapshot = worktree.capture_snapshot(
                run_dir_fd,
                run_dir,
                run.revision_sha or run.base_sha,
                layout,
                turn_seq=run.turn_seq,
            )
        except (RunError, OSError) as error:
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
                reason=error.code if isinstance(error, RunError) else "snapshot_unsafe",
                drain=drain,
                observed=Snapshot.FAILED,
            )
            return
        with driver.staged_snapshot_refs(
            runs,
            layout,
            run_dir_fd,
            run_dir,
            run_id=run.run_id,
            revision_sha=snapshot.revision_sha,
            turn_seq=run.turn_seq,
            previous_revision=(run.revision_sha if run.turn_seq > 1 else None),
        ) as publish_refs:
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
                reason=reason,
                drain=drain,
                observed=Snapshot.VERIFIED,
                snapshot=snapshot,
                before_commit=publish_refs,
            )
    finally:
        os.close(run_dir_fd)


def recover(layout: RunsLayout, runs: store.RunStore, audit: RunsAudit) -> None:
    """Settle every run an earlier daemon left active, before serving."""
    for run in runs.active_runs():
        _settle_run(layout, runs, audit, run, reason=CRASH_REASON)


def _notify(message: str) -> None:
    """Send one sd_notify message when NOTIFY_SOCKET names a socket path or an
    @ abstract address. Readiness is a report, so a socket nobody reads from
    stops nothing, which is how systemd's own sd_notify treats it."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode("utf-8"), address)
    except OSError:
        pass


def shut_down(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    threads: dict[str, threading.Thread],
    *,
    budget: float = SHUTDOWN_BUDGET_SECONDS,
) -> None:
    """Settle the runs this daemon owns, then let the caller release the lock.

    Each run thread leaves its run as it is and terminates its own worker, so
    the settle that follows reads the same state a restart would, and applies
    the same table. A run whose thread outlasts the join, or that the budget
    does not reach, stays active for the next start.
    """
    deadline = time.monotonic() + budget
    _notify("STOPPING=1")
    join_ends = min(deadline, time.monotonic() + SHUTDOWN_JOIN_SECONDS)
    for thread in threads.values():
        thread.join(max(0.0, join_ends - time.monotonic()))
    undrained = {run_id for run_id, thread in threads.items() if thread.is_alive()}
    for run in runs.active_runs():
        if run.run_id in undrained or time.monotonic() >= deadline:
            continue
        _settle_run(layout, runs, audit, run, reason=SHUTDOWN_REASON, deadline=deadline)


def serve(layout: RunsLayout, config: RunsConfig) -> int:
    """Serve the root until it is asked to stop, then settle what it owns."""
    # A sandbox that cannot do what a run needs is refused before anything is
    # opened or created, so a refused root keeps every byte it had.
    if config.sandbox is not None:
        launcher.check_sandbox_available(config.sandbox)
    lock_fd = layout.open_daemon_lock(create=True)
    try:
        _take_lock(lock_fd)
        runs = store.RunStore(layout)
        runs.prepare_store()
        audit = RunsAudit(layout)
        shutdown = Shutdown()
        signal.signal(signal.SIGTERM, shutdown.request)
        recover(layout, runs, audit)
        threads: dict[str, threading.Thread] = {}
        # A crash between a prompt's clearing commit and its checkpoint leaves
        # the flag set, so the scrub is retried here before anything else can
        # read this store, and then on every poll.
        runs.scrub_cleared_prompts()
        if not shutdown.requested:
            _notify("READY=1")
        while not shutdown.requested:
            for run_id in runs.queued_run_ids():
                if shutdown.requested:
                    break
                claim = runs.claim_run(run_id)
                if claim is None:
                    continue
                if shutdown.requested:
                    # Claimed as the stop arrived. Start no worker for it; the
                    # settle below decides it with the rest.
                    break
                try:
                    thread = threading.Thread(
                        target=driver.drive_claimed_run,
                        args=(layout, config.repos.get(claim.repo), claim),
                        kwargs={
                            "sandbox": config.sandbox,
                            "stopping": lambda: shutdown.requested,
                        },
                        daemon=True,
                    )
                    thread.start()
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
                    continue
                threads[claim.run_id] = thread
            threads = {
                run_id: thread
                for run_id, thread in threads.items()
                if thread.is_alive()
            }
            runs.scrub_cleared_prompts()
            time.sleep(POLL_INTERVAL_SECONDS)
        shut_down(layout, runs, audit, threads)
        return 0
    finally:
        os.close(lock_fd)
