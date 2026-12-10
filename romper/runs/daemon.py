"""The run daemon: one process that owns every daemon run under a root.

It holds the daemon lock while it serves, checks the store schema, settles
every run an earlier daemon left active, sends READY=1 to NOTIFY_SOCKET, then
claims queued runs oldest first and drives each one in its own thread. When the
config names a sandbox, the daemon first checks that the binary can mount a
run's directories from a descriptor and unshare the network, and refuses to
serve the root at all when it cannot.

On SIGTERM it sends STOPPING=1 at once, claims nothing more, lets each live
worker go, and settles what it owned with the same rule table a restart
applies, inside a budget that the signal starts and a timer ends. A run it
cannot settle in budget stays active and the next start settles it by the same
rules (invariant 5).
"""

import atexit
import fcntl
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum

from romper.runs import RunError, RunsConfig, driver, launcher, scopes, store, worktree
from romper.runs.audit import RunsAudit
from romper.runs.layout import RunsLayout, lock_is_held

POLL_INTERVAL_SECONDS = 0.1
# A CLI probe holds a shared lock for a moment. Outwait it before refusing.
LOCK_WAIT_SECONDS = 1.0
# How long a restart waits for a dead daemon's worker to drop its lock.
DRAIN_GRACE_SECONDS = 10.0
# The whole stop, from the signal, under the unit's TimeoutStopSec of 90 s.
# The budget's own timer is what holds it: every wait inside one settle (a
# worker's files, a walker, a git call) starts its own bound again, so no sum
# of their limits bounds a settle, let alone a pass of them.
SHUTDOWN_BUDGET_SECONDS = 60.0
# How long past the budget a settle write the budget let finish may run. At
# budget plus this, still under TimeoutStopSec, the process exits 1 at once,
# as a crash does, and the next start settles what is left (invariant 5).
HARD_STOP_GRACE_SECONDS = 20.0
# How much of that budget waits for the run threads to let their workers go.
SHUTDOWN_JOIN_SECONDS = 20.0
# What a settle needs when it has nothing to wait for: the drain grace, plus a
# git call. A stop starts no settle it cannot cover, and the budget ends one
# that turns out to need longer; either way the run stays active for the next
# start (invariant 5).
SETTLE_RESERVE_SECONDS = DRAIN_GRACE_SECONDS + worktree.GIT_TIMEOUT_SECONDS
# How many times one settle decides a run again after its state moved. Only a
# stop moves an active run that no thread owns, and only once.
SETTLE_ATTEMPTS = 2
# Why a run that a dead daemon left active could not be finished.
CRASH_REASON = "daemon_crashed"
# Why a run its own daemon could not finish before it stopped.
SHUTDOWN_REASON = "daemon_stopping"
# Why a run whose own thread ended without settling it was settled instead.
THREAD_GONE_REASON = "run_thread_gone"
WORKER_HELD_REASON = "worker_unavailable"
SNAPSHOT_UNSAFE_REASON = "snapshot_unsafe"
# Why a run failed with refs of a snapshot no row names still on disk: the
# settle could not delete them, so it does not report that it cleaned up.
STALE_REFS_REASON = "snapshot_refs_stale"
# The store's own refusal: a failure of the database, not of a run.
STORE_UNAVAILABLE = "store_unavailable"
SNAPSHOT_STATES = frozenset({"starting", "running", "stopping"})
# The store's write lock a daemon keeps until its process ends. Only the
# interpreter's own teardown drops this reference, after the exit handlers.
_WRITES_HELD_TO_EXIT: list[AbstractContextManager[None]] = []


class ShutdownExpired(BaseException):
    """The stop's budget ran out before the daemon finished settling.

    The budget's timer raises it wherever the main thread is, so it passes
    through the settle it interrupts rather than being caught as a failure of
    the run: a run this leaves active is settled by the next start, like any
    other run a stop could not reach (invariant 5).
    """


class Shutdown:
    """Whether this daemon has been asked to stop, and what time it has left.

    The handler starts the budget and reports STOPPING=1 itself, because the
    unit's stop timeout runs from the signal: a daemon that reported when it
    next came up for air would report by whatever it was doing. The budget's
    timer is the only bound a stop has. Every reader polls the flag; nothing
    waits on it.

    A run thread commits a finished turn under `lock`, and the flag is set
    under it too, before STOPPING=1 goes out. So a turn either committed
    before the stop, and stays completed, or leaves its run to the stop,
    which settles it by the table a restart applies (invariant 5).

    The timer never ends a settle between its audit record and its commit:
    that would leave a record of an ending the row never took, and the next
    start would record a second one. That stretch is one append and one
    commit, so an expiry inside it waits for its end, up to the hard stop.
    """

    def __init__(self, budget: float) -> None:
        self.requested = False
        self.spent = False
        self.budget = budget
        self.deadline = 0.0
        self.writing = False
        self.expired = False
        self.lock = threading.Lock()

    def request(self, *_unused: object) -> None:
        if self.deadline:
            return
        self.deadline = time.monotonic() + self.budget
        signal.setitimer(signal.ITIMER_REAL, self.budget)
        # A thread, not a signal: a handler of this one runs only when the
        # main thread is back from the write that holds it.
        hard_stop = threading.Timer(
            self.budget + HARD_STOP_GRACE_SECONDS, os._exit, args=(1,)
        )
        hard_stop.daemon = True
        hard_stop.start()
        # The stop takes effect here, before anyone can see STOPPING=1, so no
        # turn commits after the daemon reported that it is stopping.
        with self.lock:
            self.requested = True
        _notify("STOPPING=1")

    def expire(self, *_unused: object) -> None:
        if self.spent:
            return
        if self.writing:
            self.expired = True
            return
        raise ShutdownExpired("the shutdown budget ran out")

    def begin_write(self) -> None:
        """A settle is about to append its audit record."""
        self.writing = True

    def end_write(self) -> None:
        """That settle's write has committed or rolled back. An expiry that
        arrived meanwhile ends the stop now."""
        self.writing = False
        if self.expired:
            raise ShutdownExpired("the shutdown budget ran out")

    def disarm(self) -> None:
        """Stop the timer once nothing is left for it to cut short. The flag
        goes first, so a timer that fires in between ends nothing."""
        self.spent = True
        signal.setitimer(signal.ITIMER_REAL, 0)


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


class _Publish:
    """One publish of a snapshot's refs inside a settle, and why it failed.

    Refs that cannot be published are a snapshot that cannot be trusted, and
    that fails the run closed. A store failure is not: it says nothing about
    the refs, and no row can be written while it lasts, so the run stays
    active for the next start. The caller has to tell the two apart, and
    nothing else records which happened (#51).
    """

    def __init__(self, publish: Callable[[], None]) -> None:
        self._publish = publish
        self.failure: str | None = None

    def __call__(self) -> None:
        try:
            self._publish()
        except RunError as error:
            if error.code != STORE_UNAVAILABLE:
                self.failure = error.code
            raise
        except OSError:
            self.failure = SNAPSHOT_UNSAFE_REASON
            raise


def _commit_hooks(
    audit: RunsAudit,
    run: store.ActiveRun,
    *,
    outcome: str,
    reason: str | None,
    before_commit: Callable[[], None] | None,
    shutdown: Shutdown | None,
) -> Callable[[], None]:
    """What one settle does inside its write, before the row commits.

    The refs go first, so no committed row names a snapshot that is not on
    disk. The record goes next, so no run settles unrecorded, and it goes
    inside the write: a settle the guarded write sends back to decide again
    has recorded nothing to take back, so one settle leaves one record, and
    that record names the state the row took. A record that cannot be written
    raises, which rolls the write back and stops the daemon (B9).
    """

    def hooks() -> None:
        if before_commit is not None:
            before_commit()
        if shutdown is not None:
            shutdown.begin_write()
        try:
            audit.record_recovery(
                run_id=run.run_id, repo=run.repo, outcome=outcome, reason=reason
            )
        except (OSError, ValueError):
            raise RunError(
                "audit_unavailable", "audit log could not be written safely"
            ) from None

    return hooks


def _settle(
    runs: store.RunStore,
    audit: RunsAudit,
    run: store.ActiveRun,
    *,
    drain: Drain,
    snapshot: Snapshot,
    reason: str,
    captured: worktree.SnapshotResult | None = None,
    before_commit: Callable[[], None] | None = None,
    shutdown: Shutdown | None = None,
) -> None:
    """Decide this run from the state the store holds now, then write and
    record that decision under the same state.

    The row is read again here, as late as it can be, and the guarded write
    refuses any other state. So a stop that commits `stopping` while the
    worker drained or the worktree was captured settles the run stopped, not
    interrupted, and a run that settled itself meanwhile is left alone.
    """
    for _ in range(SETTLE_ATTEMPTS):
        current = runs.read_active_run(run.run_id)
        if current is None:
            return
        settle = decide(
            state=current.state,
            worktree_ready=current.worktree_ready,
            drain=drain,
            snapshot=snapshot,
        )
        if settle is None:
            return
        try:
            found = runs.settle_recovered_run(
                run_id=current.run_id,
                turn_id=current.turn_id,
                expected_state=current.state,
                state=settle.state,
                snapshot_status=settle.snapshot_status,
                resumable=settle.resumable,
                finished_at=driver.MonotonicClock().now(),
                revision_sha=None if captured is None else captured.revision_sha,
                tree_sha=None if captured is None else captured.tree_sha,
                reason=reason if settle.state == "failed" else None,
                before_commit=_commit_hooks(
                    audit,
                    current,
                    outcome=settle.state,
                    reason=reason if settle.state == "failed" else None,
                    before_commit=before_commit,
                    shutdown=shutdown,
                ),
            )
        finally:
            if shutdown is not None:
                shutdown.end_write()
        if found is None:
            return
    raise RunError("store_unavailable", "run state kept changing while it was settled")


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
    shutdown: Shutdown | None = None,
) -> None:
    """Settle one active run with the rule table: prove its worker is gone,
    capture what it left, then write the decision.

    Everything the capture needs can fail, and a run that cannot be captured
    safely fails closed with its own reason. None of it refuses the settle
    itself, because a refusal here would also refuse every later start of a
    daemon for this root (B9).
    """
    undrained = _drain_recorded_scope(layout, run)
    if undrained is not None:
        # A scope that may still hold a process is a worker that may still
        # write, so the run fails closed with the scope as its reason.
        _settle(
            runs,
            audit,
            run,
            shutdown=shutdown,
            drain=Drain.HELD,
            snapshot=Snapshot.NOT_NEEDED,
            reason=driver.SCOPE_UNDRAINED,
        )
        return
    drain = _drain_worker(layout, run.run_id, deadline=deadline)
    if drain is Drain.HELD or not needs_snapshot(run.state, run.worktree_ready):
        _settle(
            runs,
            audit,
            run,
            shutdown=shutdown,
            drain=drain,
            snapshot=Snapshot.NOT_NEEDED,
            reason=WORKER_HELD_REASON if drain is Drain.HELD else reason,
        )
        return

    try:
        run_dir_fd = layout.open_run_dir(run.run_id, create=False)
    except OSError:
        # Without its directory the run has nothing that can be captured.
        _settle(
            runs,
            audit,
            run,
            shutdown=shutdown,
            drain=drain,
            snapshot=Snapshot.FAILED,
            reason=SNAPSHOT_UNSAFE_REASON,
        )
        return
    try:
        run_dir = layout.run_dir(run.run_id)
        try:
            # A published ref of a run that has not settled names a snapshot
            # no row claims: an earlier attempt published it and died before
            # its commit. An active row names no revision in this slice, so
            # every published ref here is that and goes before the retry, which
            # could not publish over it (#51). A slice that carries a verified
            # revision across turns has to keep the ref its row names.
            worktree.clear_snapshot_refs(run_dir_fd, run_dir, None, layout)
        except (RunError, OSError):
            # They could not be deleted, so the store still holds refs no row
            # names. The run fails closed with that as its reason, rather than
            # one that reads like a settle which cleaned up after itself.
            _settle(
                runs,
                audit,
                run,
                shutdown=shutdown,
                drain=drain,
                snapshot=Snapshot.FAILED,
                reason=STALE_REFS_REASON,
            )
            return
        try:
            snapshot = worktree.capture_snapshot(
                run_dir_fd, run_dir, run.base_sha, layout
            )
        except (RunError, OSError) as error:
            _settle(
                runs,
                audit,
                run,
                shutdown=shutdown,
                drain=drain,
                snapshot=Snapshot.FAILED,
                reason=(
                    error.code
                    if isinstance(error, RunError)
                    else SNAPSHOT_UNSAFE_REASON
                ),
            )
            return
        staged: _Publish | None = None
        try:
            with driver.staged_snapshot_refs(
                runs,
                layout,
                run_dir_fd,
                run_dir,
                run_id=run.run_id,
                revision_sha=snapshot.revision_sha,
            ) as publish_refs:
                staged = _Publish(publish_refs)
                _settle(
                    runs,
                    audit,
                    run,
                    shutdown=shutdown,
                    drain=drain,
                    snapshot=Snapshot.VERIFIED,
                    reason=reason,
                    captured=snapshot,
                    before_commit=staged,
                )
        except (RunError, OSError):
            if staged is None or staged.failure is None:
                raise
            # The refs could not be published, so no row may name this
            # snapshot: the run fails closed with the publish's own reason.
            _settle(
                runs,
                audit,
                run,
                shutdown=shutdown,
                drain=drain,
                snapshot=Snapshot.FAILED,
                reason=staged.failure,
            )
    finally:
        os.close(run_dir_fd)


def recover(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    *,
    shutdown: Shutdown | None = None,
) -> None:
    """Settle every run an earlier daemon left active, before serving.

    A stop that arrives during the pass ends it, so the stop's own budget
    starts without waiting for runs this daemon will never serve. The
    shutdown applies the same table to what is left, and a run neither of
    them reaches stays active for the next start (invariant 5).
    """
    for run in runs.active_runs():
        if shutdown is not None and shutdown.requested:
            return
        _settle_run(layout, runs, audit, run, reason=CRASH_REASON, shutdown=shutdown)


def _settle_dropped(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    run_ids: list[str],
    shutdown: Shutdown,
) -> None:
    """Settle a run whose own thread ended without settling it.

    That thread is the run's only writer, so a run still active after it ends
    has no owner at all. The table that recovers a dead daemon's runs settles
    it here, rather than leaving it active until this daemon stops (B8).
    """
    for run_id in run_ids:
        run = runs.read_active_run(run_id)
        if run is None:
            continue
        _settle_run(
            layout, runs, audit, run, reason=THREAD_GONE_REASON, shutdown=shutdown
        )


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


def live_runs(threads: dict[str, threading.Thread]) -> set[str]:
    """The runs whose own thread can still write to them."""
    return {run_id for run_id, thread in threads.items() if thread.is_alive()}


def shut_down(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    threads: dict[str, threading.Thread],
    shutdown: Shutdown,
) -> None:
    """Settle the runs this daemon owns, then let the caller release the lock.

    Each run thread leaves its run as it is and terminates its own worker, so
    the settle that follows reads the same state a restart would, and applies
    the same table. A run whose thread outlasts the join, or whose settle the
    rest of the budget cannot cover, stays active for the next start.

    The deadline comes from the signal, not from here: whatever the daemon was
    doing when it was asked to stop has already spent part of the budget.
    """
    deadline = shutdown.deadline
    join_ends = min(deadline, time.monotonic() + SHUTDOWN_JOIN_SECONDS)
    for thread in threads.values():
        thread.join(max(0.0, join_ends - time.monotonic()))
    undrained = live_runs(threads)
    for run in runs.active_runs():
        # No settle starts that the budget cannot hold, so one slow capture
        # cannot push the whole stop past it.
        if (
            run.run_id in undrained
            or time.monotonic() + SETTLE_RESERVE_SECONDS > deadline
        ):
            continue
        _settle_run(
            layout,
            runs,
            audit,
            run,
            reason=SHUTDOWN_REASON,
            deadline=deadline,
            shutdown=shutdown,
        )


def _serve_until_stopped(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    config: RunsConfig,
    threads: dict[str, threading.Thread],
    shutdown: Shutdown,
) -> None:
    """Recover what an earlier daemon left, report ready, drive queued runs
    until a stop arrives, then settle what this daemon owns inside the stop's
    budget. The budget's timer can cut any of it short."""
    recover(layout, runs, audit, shutdown=shutdown)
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
                # Claimed as the stop arrived. No worker started and nothing
                # durable was built, so the claim goes back in the queue for
                # the next daemon instead of failing work that never ran (B10).
                runs.release_claim(claim.run_id)
                break
            try:
                thread = threading.Thread(
                    target=driver.drive_claimed_run,
                    args=(layout, config.repos.get(claim.repo), claim),
                    kwargs={
                        "sandbox": config.sandbox,
                        "stopping": lambda: shutdown.requested,
                        "stop_lock": shutdown.lock,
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
        live = live_runs(threads)
        dropped = [run_id for run_id in threads if run_id not in live]
        for run_id in dropped:
            del threads[run_id]
        if not shutdown.requested:
            # A stop settles what the threads left, so this pass runs only
            # while the daemon serves.
            _settle_dropped(layout, runs, audit, dropped, shutdown)
        time.sleep(POLL_INTERVAL_SECONDS)
    shut_down(layout, runs, audit, threads, shutdown)


def serve(layout: RunsLayout, config: RunsConfig) -> int:
    """Serve the root until it is asked to stop, then settle what it owns."""
    # A sandbox that cannot do what a run needs is refused before anything is
    # opened or created, so a refused root keeps every byte it had.
    if config.sandbox is not None:
        launcher.check_sandbox_available(config.sandbox)
    threads: dict[str, threading.Thread] = {}
    runs: store.RunStore | None = None
    lock_fd = layout.open_daemon_lock(create=True)
    try:
        _take_lock(lock_fd)
        runs = store.RunStore(layout)
        runs.check_schema()
        audit = RunsAudit(layout)
        shutdown = Shutdown(SHUTDOWN_BUDGET_SECONDS)
        signal.signal(signal.SIGALRM, shutdown.expire)
        signal.signal(signal.SIGTERM, shutdown.request)
        try:
            _serve_until_stopped(layout, runs, audit, config, threads, shutdown)
        except ShutdownExpired:
            # The stop's budget ran out. Every run it did not settle stays
            # active, and the next start settles it by the same table
            # (invariant 5).
            pass
        finally:
            shutdown.disarm()
        return 0
    finally:
        if runs is None:
            # The lock was never taken, so no create counted on it.
            os.close(lock_fd)
        elif live_runs(threads):
            # A run thread of this daemon can still write to a run of this
            # root. Releasing the lock now would let a replacement daemon
            # recover a row this process is still settling, so the lock stays
            # taken until the process ends (B8: one owner at a time). The
            # store's write lock is taken now and kept, so neither that thread
            # nor a create commits again. A normal exit closes daemon.lock in
            # its exit handlers, before its teardown drops the write lock, and
            # a kill or os._exit frees both in the same exit. Either way a
            # create that waited out the write lock probes a free lock (Q5).
            held = runs.write_lock()
            held.__enter__()
            _WRITES_HELD_TO_EXIT.append(held)
            atexit.register(os.close, lock_fd)
        else:
            # create probes this lock again inside the write that reserves
            # its run, so the lock goes back under the store's write lock: a
            # create commits first, while this daemon still owns what it
            # stores, or probes after and refuses daemon_unavailable (Q5).
            with runs.write_lock():
                os.close(lock_fd)
