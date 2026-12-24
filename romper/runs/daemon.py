"""The run daemon: one process that owns every daemon run under a root.

It holds the daemon lock while it serves, checks the store schema, settles
every run an earlier daemon left active, binds the run service's socket and
starts its HTTP thread, sends READY=1 to NOTIFY_SOCKET, then claims queued
runs oldest first and drives each one in its own thread. When the config names
a sandbox, the daemon first checks that the binary can mount a run's
directories from a descriptor and unshare the network, and refuses to serve
the root at all when it cannot.

The HTTP service runs here, in this process, rather than beside it. The daemon
is the only writer to the runs and the only process that can reach a worker,
so a remote request answers from the same store transaction a command does,
and a committed write rings an open stream's wakeup by a function call instead
of through a channel of its own. One crash domain: a server thread that dies
takes the daemon with it, and the next start settles every run it left
(invariant 5). So READY=1 means both "the runs are reconciled" and "the socket
accepts", and a stop closes every stream before it settles a run.

On SIGTERM it sends STOPPING=1 at once, claims nothing more, lets each live
worker go, and settles what it owned with the same rule table a restart
applies, inside a budget that the signal starts and a timer ends. A run it
cannot settle in budget stays active and the next start settles it by the same
rules (invariant 5).
"""

import asyncio
import fcntl
import json
import math
import os
import signal
import socket
import stat
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from romper import display
from romper.runs import (
    WORKER_HELD_REASON,
    RunError,
    RunsConfig,
    artifacts,
    driver,
    launcher,
    scopes,
    store,
    transitions,
    usage,
    webhooks,
    worktree,
)
from romper.runs.audit import RunsAudit
from romper.runs.layout import HTTP_SOCKET, RunsLayout, RunsMode, lock_is_held
from romper.runs.transitions import Drain, Settle, Snapshot, needs_snapshot

if TYPE_CHECKING:
    import uvicorn

POLL_INTERVAL_SECONDS = 0.1
# How often the claim loop asks whether a held worker has gone. The loop polls
# ten times a second, and proving a host scope empty can cost a `systemctl
# show`, which has no place at that rate. A settled run's slot is not urgent:
# the run waiting behind it is queued either way.
WORKER_PROOF_SECONDS = 1.0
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
# Why a run that a dead daemon left active could not be finished.
CRASH_REASON = "daemon_crashed"
# Why a run its own daemon could not finish before it stopped.
SHUTDOWN_REASON = "daemon_stopping"
# Why a run whose own thread ended without settling it was settled instead.
THREAD_GONE_REASON = "run_thread_gone"
SNAPSHOT_UNSAFE_REASON = "snapshot_unsafe"
# Why a run failed with refs of a snapshot no row names still on disk: the
# settle could not delete them, so it does not report that it cleaned up.
STALE_REFS_REASON = "snapshot_refs_stale"
# The store's own refusal: a failure of the database, not of a run.
STORE_UNAVAILABLE = "store_unavailable"
# What the service's listener accepts: no port, one private socket, and the
# backlog `romper/mcp/server.py` gives its own listeners.
HTTP_BACKLOG = 128
# How long a start waits for the server to report that the socket accepts.
# Past it the start fails rather than reporting a readiness it does not have.
HTTP_START_SECONDS = 20.0
# How long a stop waits for the server thread once every stream has closed,
# inside the stop's own budget.
HTTP_STOP_SECONDS = 10.0
# The socket path, or the directory holding it, is not this service's own.
SOCKET_UNAVAILABLE = "socket_unavailable"
# The thread the run service serves on. A fault test names it to tell it from
# a run's own thread.
HTTP_THREAD_NAME = "runs-http"
# The webhook thread: how often it sweeps, how long one send pass may
# spend, how long a stop waits for it, and what it is called.
WEBHOOK_TICK_SECONDS = 1.0
WEBHOOK_PASS_SECONDS = 5.0
WEBHOOK_STOP_SECONDS = 5.0
WEBHOOK_THREAD_NAME = "runs-webhooks"
# The Serve port a tailnet client reaches this service by, as the unit's
# environment carries it. `romper/config.py` holds the number itself.
HTTPS_PORT_ENV = "ROMPER_RUNS_HTTPS_PORT"
# How long one pass of the usage outbox may spend. A pass before READY=1 and a
# pass at the end of a stop get the same bound, inside the stop's own budget.
USAGE_PASS_SECONDS = 5.0
# How long one pass of the held-worker proofs may spend. Each proof is bounded
# on its own, but the number of them is not: the upgrade to v5 marks every run
# an older store settled without proving its worker gone, all at once. The
# pass runs ahead of every claim and inside the stop's own budget, so it gets
# a bound of its own. What a pass does not reach keeps its slot, which is the
# safe side, and the next pass goes on from there.
WORKER_PROOF_PASS_SECONDS = 5.0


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
        # A timer thread, because a signal handler runs only once the main
        # thread is back from the write that holds it.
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
    before_commit: Callable[[], None] | None,
    shutdown: Shutdown | None,
) -> Callable[[transitions.RunState, str | None], None]:
    """What one settle does inside its write, before the row commits.

    The refs go first, so no committed row names a snapshot that is not on
    disk. The record goes next, so no run settles unrecorded, and it goes
    inside the write, after the store decided the row from the state it
    holds: one settle leaves one record, and that record names the state the
    row took. A record that cannot be written raises, which rolls the write
    back and stops the daemon (B9).
    """

    def hooks(outcome: transitions.RunState, reason: str | None) -> None:
        if before_commit is not None:
            before_commit()
        if shutdown is not None:
            shutdown.begin_write()
        try:
            audit.record_recovery(
                run_id=run.run_id, repo=run.repo, outcome=outcome.value, reason=reason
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
    """Write and record what the rule table decides for this run.

    The store decides inside its write transaction, from the state the row
    holds then. So a stop that commits `stopping` while the worker drained or
    the worktree was captured settles the run stopped, not interrupted, and a
    run that settled itself meanwhile is left alone.
    """
    try:
        runs.settle_recovered_run(
            run_id=run.run_id,
            drain=drain,
            snapshot=snapshot,
            finished_at=driver.MonotonicClock().now(),
            revision_sha=None if captured is None else captured.revision_sha,
            tree_sha=None if captured is None else captured.tree_sha,
            reason=reason,
            before_commit=_commit_hooks(
                audit, run, before_commit=before_commit, shutdown=shutdown
            ),
        )
    finally:
        if shutdown is not None:
            shutdown.end_write()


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


def _live_worker_runs(layout: RunsLayout) -> set[str] | None:
    """Every run this host says may still have a worker alive, read from the
    scope cgroups and nothing else, or None when they could not be listed.

    It is the one fact both halves of the slot rule read. A start marks the
    slot of each settled run named here, because a row is otherwise the only
    thing that says a worker may be alive and an older version wrote no such
    row: it settled a run with the reason it had, and `run_failed` or any
    ordinary worker error says nothing about a process. The release pass reads
    the same set, so a run with a live scope is never called proven gone,
    whichever of its turns that scope belongs to.

    None proves nothing either way, so a caller given it holds no slot, frees
    none, forgets no settled run's display and claims nothing (entry 55).

    A local root has no scopes to read, and no run of one has a scope of its
    own, so the answer there is no run at all.
    """
    if layout.mode is not RunsMode.HOST:
        return set()
    return scopes.live_run_ids(layout.cgroup_root)


def _worker_proven_gone(
    layout: RunsLayout,
    held: store.HeldWorker,
    live_workers: set[str],
    *,
    deadline: float = math.inf,
) -> bool:
    """Whether nothing of this settled run can write or spend any more.

    Three proofs, all read-only and bounded: no scope of this run holds a
    process, the scope its own launch recorded holds none either, and the run's
    worker lock is free. The first is the set every pass reads once, so a run
    whose older turn's scope is the populated one is not called gone by the
    last turn's scope alone. Nothing is signalled here, because the settle that
    took the slot already signalled what it could, and a scope this root cannot
    read as its own is never called empty.
    """
    if held.run_id in live_workers:
        return False
    if held.scope_unit is not None:
        try:
            record = scopes.ScopeRecord(held.scope_unit, held.scope_invocation_id)
        except ValueError:
            return False
        if not scopes.drained(
            record, cgroup_root=layout.cgroup_root, deadline=deadline
        ):
            return False
    return not _worker_lock_held(layout, held.run_id)


def _release_proven_workers(
    layout: RunsLayout,
    runs: store.RunStore,
    held_workers: list[store.HeldWorker],
    live_workers: set[str],
    *,
    start_at: str | None = None,
    seconds: float = WORKER_PROOF_PASS_SECONDS,
) -> str | None:
    """One bounded pass: give back the slot, and the display, of every settled
    run whose worker is now proven gone. Answers the run id the next pass
    starts at, or None when this one reached the end of the rows.

    A display that will not stop keeps its row and not the slot, which counts
    the workers that may still spend. The claim loop's next pass reads that row
    again, and a run a client has resumed is not claimed until its display has
    gone (entry 43).

    A run that failed closed with an undrained scope or a worker lock still
    held keeps its agent's slot, and keeps the screen it may still have been
    drawing on, so this pass is what ends both holds once the worker has left.
    The display goes first: the row naming it is what makes it this run's own
    rather than an orphan for the pass over unnamed records, and the slot's own
    answer is the proof, which is already in.

    The rows are read in one order, oldest first, so a pass that always starts
    at the top would spend its whole budget on the same first rows and never
    reach the rest: one row whose proof is slow would then keep every later
    row's slot for as long as it stays slow. So each pass starts where the last
    one stopped and wraps around, which visits every held row within one pass
    per row, and a row whose proof spends the budget is the row the next pass
    starts after rather than at. A row that began with less than the whole
    budget and saw it run out proved nothing about how slow it is, or how slow
    its display is to stop, so the next pass starts at that row and gives it
    all of it.

    It refuses nothing: a read or a write that fails leaves the slot held,
    which is the safe side, and the next pass asks again (B9). The budget ends
    it for the same reason, because the rows it did not reach are exactly the
    rows it proved nothing about.

    The budget is read before each proof, the scope read inside one is given
    the time that is left, down to its own one-second floor, and so are the
    writes that clear the display and free the slot: a write another writer
    keeps waiting past the budget gives up with the slot still held, and the
    next pass writes it.
    """
    deadline = time.monotonic() + seconds
    for index, held in enumerate(_from_cursor(held_workers, start_at)):
        if time.monotonic() >= deadline:
            return held.run_id
        try:
            if _worker_proven_gone(layout, held, live_workers, deadline=deadline):
                shown = _release_proven_display(runs, held, deadline)
                runs.release_held_worker(held.run_id, busy=store.busy_left(deadline))
                if shown:
                    continue
        except (RunError, OSError):
            pass
        if index and time.monotonic() >= deadline:
            return held.run_id
    return None


def _from_cursor(
    held_workers: list[store.HeldWorker], start_at: str | None
) -> list[store.HeldWorker]:
    """The held rows in their own order, rotated to start at this run.

    A cursor that names no row left starts at the top, which is where a daemon
    with no cursor of its own starts as well: the rows it names were released,
    so nothing of them is left to visit.
    """
    if start_at is None:
        return held_workers
    first = next(
        (index for index, held in enumerate(held_workers) if held.run_id == start_at),
        0,
    )
    return held_workers[first:] + held_workers[:first]


def _release_proven_display(
    runs: store.RunStore, held: store.HeldWorker, deadline: float
) -> bool:
    """Release the display a settled run still names, now that its worker is
    proven gone, and answer whether the run names none any more. A run that
    asked for no screen, or whose own release took, names none, and a stop that
    does not take leaves the row naming exactly the display to end for the next
    pass (entry 43)."""
    if held.display is None or held.display_generation is None:
        return True
    return driver.release_display(
        runs,
        run_id=held.run_id,
        number=held.display,
        generation=held.display_generation,
        deadline=deadline,
    )


def _settle_recorded_artifacts(
    runs: store.RunStore, run: store.ActiveRun | None
) -> None:
    """Settle every artifact a run of an earlier daemon left recording, by the
    exact unit each row names. It runs before the display is released, because
    the recorder's unit is bound to that display."""
    artifacts.settle_recorded(runs, run, clock=driver.MonotonicClock())


def _release_recorded_display(
    runs: store.RunStore, run: store.ActiveRun | None
) -> None:
    """Release the display a run of an earlier daemon still holds, by the exact
    number and generation its row records. A run that asked for no screen, or
    whose display its own thread released, holds neither, so there is nothing
    to stop. No handle and no name is guessed: this daemon did not start it."""
    if run is None or run.display is None or run.display_generation is None:
        return
    driver.release_display(
        runs,
        run_id=run.run_id,
        number=run.display,
        generation=run.display_generation,
    )


def _readable_run_displays(manager) -> list[tuple[int, str]]:
    """Every run display record this daemon can read, as its number and its
    generation.

    One record is one lease, so each file is read on its own: a record whose
    bytes, fields or number this daemon cannot read is a number it cannot
    release safely, and that one number stays for the next start (B9) while
    every other orphan still goes. `DisplayManager.records` reads them as one
    list, which gives up every number on the first file it cannot read.

    `read_session` is what makes the fields readable or not: it answers with a
    session whose fields are the types a session declares, so nothing this
    pass carries can raise where it is used instead of where it was read.
    """
    found = []
    for path in sorted(manager.directory.glob("*.json")):
        try:
            record = display.read_session(path)
            number = display.display_number(record.display)
        except (OSError, ValueError):
            continue
        if record.kind == display.RUN_KIND:
            found.append((number, record.generation))
    return found


def _release_unnamed_displays(
    layout: RunsLayout, runs: store.RunStore, audit: RunsAudit
) -> None:
    """Release every run display record no active run names.

    A run display belongs to a run a driver owns, so the display of a settled
    row, and of one a client has resumed since, goes as one no row names does.
    Its row forgets it only once it has gone, and a row that still names one is
    asked for again by every proof pass. A display no readable record names is
    the exception: no stop of it can be proved, so its row forgets it here and
    the run can go on (entry 43). A run's record is its lease, and it is
    written before the run's row names it (invariant 3), so a daemon killed
    between the two leaves a number that nothing else would ever release. Only
    a host daemon reserves run displays, and it runs this after its settle
    pass, and again at the claim loop's first listing of the scopes, each
    before it claims a run, so no reservation of its own is in flight. A record
    an active run names is left to that run's settle, which drains the worker
    first: a stop that ended the settle pass leaves such runs. Each record goes
    by its own number, generation and kind, and one that cannot be read or
    stopped stays for the next start, because a refusal here would refuse every
    start (B9).

    The pass has the budget of a proof pass, because a start and every claim
    wait for it, and each stop gets an equal share of what is left, so one that
    hangs leaves the ones after it their time. systemd goes on with a stop this
    gave up on. What the budget did not reach stays for the next start. A write
    waits for another writer's lock no longer than the budget either. One that
    fails after its display has gone leaves the row to the next proof pass. No
    pass asks for a display it cannot read, so that write ends the start.
    """
    if layout.mode is not RunsMode.HOST:
        return
    deadline = time.monotonic() + WORKER_PROOF_PASS_SECONDS
    settled = runs.settled_displays()
    kept = runs.named_displays() - settled.keys()
    manager = driver.display_manager()
    readable = _readable_run_displays(manager)
    for (number, generation), run_id in settled.items():
        if (number, generation) not in readable:
            runs.clear_display(
                run_id=run_id,
                display=number,
                generation=generation,
                busy=store.busy_left(deadline),
            )
    orphans = [one for one in readable if one not in kept]
    for index, (number, generation) in enumerate(orphans):
        began = time.monotonic()
        if began >= deadline:
            return
        try:
            audit.record_display_release(display=number)
        except (OSError, ValueError):
            raise RunError(
                "audit_unavailable", "audit log could not be written safely"
            ) from None
        gone = driver._stop_display(
            manager,
            number=number,
            generation=generation,
            deadline=began + (deadline - began) / (len(orphans) - index),
        )
        run_id = settled.get((number, generation))
        if gone and run_id is not None:
            try:
                runs.clear_display(
                    run_id=run_id,
                    display=number,
                    generation=generation,
                    busy=store.busy_left(deadline),
                )
            except (RunError, OSError):
                pass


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
    _settle_recorded_artifacts(runs, run)
    if run.state == transitions.RunState.QUEUED:
        # The turn this run waits with never had a worker. One the turn before
        # it left holds the run's slot and display, and the pass that proves it
        # gone gives both back (entries 54 and 55), so neither is touched here.
        _settle(
            runs,
            audit,
            run,
            shutdown=shutdown,
            drain=Drain.NOT_NEEDED,
            snapshot=Snapshot.NOT_NEEDED,
            reason=reason,
        )
        return
    if undrained is not None:
        # A scope that may still hold a process is a worker that may still
        # write, so the run fails closed with the scope as its reason. It may
        # also still be drawing, so it keeps its display as well as its slot,
        # and the pass that proves the exit releases both.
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
    if drain is not Drain.HELD:
        # The worker is proven gone before the display it drew on is released,
        # so nothing of the run can still be drawing when the display stops.
        _release_recorded_display(runs, run)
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
            # A published ref of an active turn names a snapshot no committed
            # row claims: an earlier attempt published it and died before its
            # commit. So this turn's ref goes, and `latest` goes back to the
            # revision the run's row names, before the retry publishes (#51).
            worktree.clear_snapshot_refs(
                run_dir_fd,
                run_dir,
                None,
                layout,
                turn_seq=run.turn_seq,
                previous_revision=run.revision_sha,
            )
        except (RunError, OSError):
            # They could not be put back, so the store still holds refs no
            # row names. The run fails closed with that as its reason, rather
            # than one that reads like a settle which cleaned up after itself.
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
                run_dir_fd,
                run_dir,
                run.revision_sha or run.base_sha,
                layout,
                turn_seq=run.turn_seq,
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
                turn_seq=run.turn_seq,
                previous_revision=(run.revision_sha if run.turn_seq > 1 else None),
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
    """Ask every recorder an artifact row still claims to stop, settle every
    run an earlier daemon left active, then give back the slot of every run
    whose worker is proven gone and release every run display no active run
    names, before serving.

    The recorders are asked first because everything below hands a display
    back and a recorder draws on one. A claim says this host has not seen that
    unit stop, and the row holding it outlives the run that made it, so no run
    state can say whether the stop is still owed. Each run's own settle asks
    again for its own rows, because a shutdown and a dropped thread settle
    runs with no pass in front of them. A recording whose run settled and left
    it unfinished is failed here, because no settle of a run reads it again.

    A stop that arrives during the pass ends the settles, so the stop's own
    budget starts without waiting for runs this daemon will never serve. The
    shutdown applies the same table to what is left, and a run neither of
    them reaches stays active for the next start (invariant 5), with its
    display.

    A start that cannot list the run scopes knows nothing about any settled
    run's worker, so it leaves every settled row as it is: no slot held or
    freed and no display forgotten. Its claim loop holds the slots once a
    listing reads, before it claims anything.
    """
    live_workers = _live_worker_runs(layout)
    if live_workers is not None:
        runs.hold_live_workers(live_workers)
    artifacts.release_held_recorders(runs)
    artifacts.settle_outlived(runs, clock=driver.MonotonicClock())
    for run in runs.active_runs():
        if shutdown is not None and shutdown.requested:
            break
        _settle_run(layout, runs, audit, run, reason=CRASH_REASON, shutdown=shutdown)
    if live_workers is None:
        return
    _release_proven_workers(layout, runs, runs.held_workers(), live_workers)
    _release_unnamed_displays(layout, runs, audit)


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
    it here, rather than leaving it active until this daemon stops (B8). A
    queued run was settled by that thread and resumed by a client since, so it
    waits for its next claim and nothing is settled.
    """
    for run_id in run_ids:
        run = runs.read_active_run(run_id)
        if run is None or run.state == transitions.RunState.QUEUED:
            continue
        _settle_run(
            layout, runs, audit, run, reason=THREAD_GONE_REASON, shutdown=shutdown
        )


def _deliver_usage(
    layout: RunsLayout, runs: store.RunStore, *, seconds: float = USAGE_PASS_SECONDS
) -> None:
    """One bounded pass of the usage outbox. It is never allowed to hold up
    readiness or a stop: a ledger another writer holds, or one that refuses the
    write, leaves its rows pending with their backoff for a later pass."""
    if seconds <= 0:
        return
    usage.deliver(
        runs,
        ledger=layout.usage_database,
        deadline=time.monotonic() + seconds,
    )


def bind_http_socket(layout: RunsLayout) -> socket.socket:
    """Bind the socket the run service accepts on, private to its owner.

    The directory is opened through the layout first, so a symlink, a
    directory another user owns and one anyone else can write are refused
    before anything is created. A socket already at the path is this
    service's own, left by a daemon that died, so the path is taken back; a
    file, a directory or a link at that path is not, and nothing is bound.

    The directory is private in both modes, so no other account can reach the
    socket between the bind and the chmod that follows it.
    """
    try:
        dir_fd = layout.open_service_dir(create=True)
    except (OSError, RunError):
        raise RunError(
            SOCKET_UNAVAILABLE,
            f"{layout.http_socket.parent} must be a private directory of this "
            "service's own",
        ) from None
    try:
        try:
            entry: os.stat_result | None = os.lstat(HTTP_SOCKET, dir_fd=dir_fd)
        except FileNotFoundError:
            entry = None
        if entry is not None:
            if not stat.S_ISSOCK(entry.st_mode):
                raise RunError(
                    SOCKET_UNAVAILABLE,
                    f"{layout.http_socket} is not a socket this service made, "
                    "so it will not be replaced",
                )
            os.unlink(HTTP_SOCKET, dir_fd=dir_fd)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(layout.http_socket))
        except BaseException:
            listener.close()
            raise
        try:
            os.chmod(HTTP_SOCKET, 0o600, dir_fd=dir_fd)
            listener.listen(HTTP_BACKLOG)
            listener.setblocking(False)
            return listener
        except BaseException:
            listener.close()
            os.unlink(HTTP_SOCKET, dir_fd=dir_fd)
            raise
    except OSError:
        raise RunError(
            SOCKET_UNAVAILABLE,
            f"{layout.http_socket} could not be bound as a private socket",
        ) from None
    finally:
        os.close(dir_fd)


def tailnet_endpoint(layout: RunsLayout) -> tuple[str | None, int]:
    """The one name and port a tailnet client may ask this service by.

    The name is the Tailscale name romper recorded when it set this host up,
    and the port is the Serve port the unit's environment carries. A root with
    no recorded name answers only to `localhost`, which is the name
    Tailscale's proxy sends to a Unix socket target: an unpublished service
    refuses every other Host header rather than guessing one.
    """
    from romper.config import DNS_NAME, RUNS_HTTPS_PORT

    port = RUNS_HTTPS_PORT
    configured = os.environ.get(HTTPS_PORT_ENV)
    if configured is not None:
        if not configured.isdigit() or not 1024 <= int(configured) <= 65535:
            raise RunError(
                "invalid_config",
                f"{HTTPS_PORT_ENV} must be an unprivileged TCP port",
            )
        port = int(configured)
    try:
        recorded = json.loads(layout.tailnet_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, port
    name = recorded.get("tailnet_host") if isinstance(recorded, dict) else None
    if not isinstance(name, str) or not DNS_NAME.fullmatch(name):
        return None, port
    return name, port


class HttpService:
    """The run service's HTTP server, in a thread of the daemon's process.

    Nothing of it is reachable until `start` returns: the socket is bound
    here, so a path this daemon may not take stops the start before readiness
    rather than after it.
    """

    def __init__(self, layout: RunsLayout, config: RunsConfig) -> None:
        self._layout = layout
        self._config = config
        self._listener: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        # Imported here, not at the top: every `romper run` command loads this
        # module, and only the daemon serves HTTP.
        import uvicorn

        from romper.runs.server import create_app
        from romper.runs.tokens import RunsTokens

        tailnet_host, https_port = tailnet_endpoint(self._layout)
        listener = bind_http_socket(self._layout)
        self._listener = listener
        app = create_app(
            self._layout,
            self._config,
            RunsTokens(self._layout.tokens_dir),
            tailnet_host=tailnet_host,
            https_port=https_port,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app, log_level="warning", access_log=False, server_header=False
            )
        )
        self._server = server
        self._thread = threading.Thread(
            target=lambda: asyncio.run(server.serve(sockets=[listener])),
            name=HTTP_THREAD_NAME,
            daemon=True,
        )
        self._thread.start()
        deadline = time.monotonic() + HTTP_START_SECONDS
        while not server.started:
            if not self._thread.is_alive() or time.monotonic() >= deadline:
                self.close()
                raise RunError(
                    SOCKET_UNAVAILABLE,
                    "the run service did not start accepting on its socket",
                )
            time.sleep(POLL_INTERVAL_SECONDS)

    def serving(self) -> bool:
        """Whether the server's thread can still answer a request."""
        return self._thread is not None and self._thread.is_alive()

    def stop(self, deadline: float) -> None:
        """Close every open stream, then the server, then join its thread.

        The streams go first: the server's own shutdown waits for each
        response to end, and a stream ends only when it is told to, so a stop
        that asked the server first would wait for every client that is still
        reading (D7).
        """
        from romper.runs.sse import close_open_streams

        if self._server is None or self._thread is None:
            return
        close_open_streams()
        self._server.should_exit = True
        join_ends = min(deadline, time.monotonic() + HTTP_STOP_SECONDS)
        self._thread.join(max(0.0, join_ends - time.monotonic()))

    def close(self) -> None:
        """Drop the listener and its path, however the stop went. The next
        daemon of this root binds the same path."""
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        self._layout.http_socket.unlink(missing_ok=True)


class WebhookService:
    """The webhook sweep and sender, in one thread of its own.

    It is its own thread for one reason: a destination that hangs must cost
    nothing a run waits on. The claim loop never touches a socket of this
    thread's, and a stop leaves whatever it has not sent pending with its
    backoff, for the next daemon of this root.

    The destination comes from the config this daemon started with, so a
    change to it takes a restart, as every other config change does. The key
    is read on every pass, so `run webhook key rotate` takes effect without
    one.
    """

    def __init__(self, layout: RunsLayout, config: RunsConfig) -> None:
        self._layout = layout
        self._destination = config.webhooks
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the thread, unless this root has no destination at all."""
        if self._destination is None:
            return
        self._thread = threading.Thread(
            target=self._run, name=WEBHOOK_THREAD_NAME, daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        runs = store.RunStore(self._layout)
        while not self._stop.is_set():
            self._pass(runs)
            self._stop.wait(WEBHOOK_TICK_SECONDS)

    def _pass(self, runs: store.RunStore) -> None:
        """One sweep and one bounded send. Every failure of this thread's own
        is swallowed: a webhook may not stop a daemon from driving runs, and
        what could not be sent is already recorded in the outbox."""
        key = webhooks.read_key(self._layout.webhook_key)
        try:
            webhooks.sweep(runs, self._destination, key=key)
            webhooks.deliver(
                runs,
                self._destination,
                key=key,
                deadline=time.monotonic() + WEBHOOK_PASS_SECONDS,
            )
        except (RunError, OSError, ValueError):
            return

    def stop(self) -> None:
        """Ask the thread to finish its pass and wait briefly for it."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(WEBHOOK_STOP_SECONDS)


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
    # What this stop settled goes out now, inside what is left of the budget,
    # so a turn's cost does not wait for the next start. A store that cannot
    # be read here changes nothing: the rows stay for that start.
    try:
        _deliver_usage(
            layout,
            runs,
            seconds=min(USAGE_PASS_SECONDS, deadline - time.monotonic()),
        )
    except (RunError, OSError):
        pass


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
    # A crash between a prompt's clearing commit and its checkpoint leaves the
    # flag set, so the scrub is retried here before anything else can read
    # this store, and then on every poll.
    runs.scrub_cleared_prompts(runs.read_daemon_work().scrub_pending)
    # What an earlier daemon settled but never sent goes out before this one
    # serves, so a restart does not wait for its first poll.
    _deliver_usage(layout, runs)
    # The socket accepts only now, after every run of an earlier daemon has
    # been settled, so no client reads a run this start is still recovering.
    service = HttpService(layout, config)
    service.start()
    # The deliveries go out beside the runs, in their own thread, so a
    # destination that hangs holds up nothing a run waits on.
    hooks = WebhookService(layout, config)
    hooks.start()
    try:
        _claim_until_stopped(layout, runs, audit, config, threads, shutdown, service)
        # Every stream closes before a run settles, so a client sees the close
        # rather than a stall, and the thread has no stream left to wait for.
        service.stop(shutdown.deadline)
        shut_down(layout, runs, audit, threads, shutdown)
    finally:
        hooks.stop()
        service.close()


def _claim_until_stopped(
    layout: RunsLayout,
    runs: store.RunStore,
    audit: RunsAudit,
    config: RunsConfig,
    threads: dict[str, threading.Thread],
    shutdown: Shutdown,
    service: HttpService,
) -> None:
    """Report ready, then drive queued runs until a stop arrives."""
    if not shutdown.requested:
        _notify("READY=1")
    # The first ask is due at once, because the recovery pass that ran before
    # this one may have left slots whose workers are already gone. Each pass
    # goes on from where the last one stopped, so one row whose proof is slow
    # cannot keep every later row's slot.
    proof_due = time.monotonic()
    proof_from: str | None = None
    # Whether a listing of the run scopes has read in this loop, which is what
    # holds the slot of every settled run it names. Nothing is claimed before
    # one has, because a start that could not list them held no slot at all.
    counted = False
    while not shutdown.requested:
        if not service.serving():
            # Nothing of the run service answers any more. A daemon that kept
            # claiming runs would own them with no remote door and no failure
            # for the unit to restart, so it stops here and the next start
            # settles what it held (invariant 5).
            raise RunError(
                SOCKET_UNAVAILABLE, "the run service stopped serving its socket"
            )
        work = runs.read_daemon_work()
        if time.monotonic() >= proof_due:
            # Before anything is claimed: a run that failed closed with a
            # worker nothing could prove gone holds its agent's slot, and this
            # is the pass that ends that hold once the worker has left. A
            # listing that could not be read proves nothing, so the pass waits
            # for the next one.
            live_workers = _live_worker_runs(layout)
            if live_workers is not None:
                if not counted:
                    runs.hold_live_workers(live_workers)
                proof_from = _release_proven_workers(
                    layout,
                    runs,
                    work.held_workers,
                    live_workers,
                    start_at=proof_from,
                )
                if not counted:
                    # A start that could not list the scopes released no
                    # display, and a run whose row names one can be given no
                    # other. It comes after the pass, as in a start, because
                    # it leaves the display of a row that is still held.
                    _release_unnamed_displays(layout, runs, audit)
                    counted = True
            # Counted from the end of the pass, so one that spent its budget
            # is not due again before the loop has done its other work.
            proof_due = time.monotonic() + WORKER_PROOF_SECONDS
        for run_id in work.queued_run_ids if counted else ():
            if shutdown.requested:
                break
            if run_id in threads and threads[run_id].is_alive():
                # Resumed while the thread of its last turn still gives back
                # the run's display and worker lock, which its next launch
                # takes again.
                continue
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
                        "settings": config.agent(claim.agent),
                        "turn_timeout": config.turn_timeout,
                        "gui": config.gui,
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
        runs.scrub_cleared_prompts(work.scrub_pending)
        if work.usage_pending:
            _deliver_usage(layout, runs)
        time.sleep(POLL_INTERVAL_SECONDS)


def serve(layout: RunsLayout, config: RunsConfig) -> int:
    """Serve the root until it is asked to stop, then settle what it owns."""
    # A sandbox that cannot do what a run needs is refused before anything is
    # opened or created, so a refused root keeps every byte it had.
    if config.sandbox is not None:
        launcher.check_sandbox_available(config.sandbox)
    threads: dict[str, threading.Thread] = {}
    lock_fd = layout.open_daemon_lock(create=True)
    try:
        _take_lock(lock_fd)
        runs = store.RunStore(layout, scheduler=config)
        runs.prepare_store()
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
        if live_runs(threads):
            # A run thread of this daemon can still write to a run of this
            # root. Releasing the lock now would let a replacement daemon
            # recover a row this process is still settling, so the lock stays
            # taken and the kernel frees it when the process ends, by which
            # time no thread of it can run (B8: one owner at a time).
            pass
        else:
            os.close(lock_fd)
