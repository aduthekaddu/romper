"""Drive one run: its workspace, the fixture turn, a trusted snapshot, the settle.

The run daemon drives every run through here. It reaches the fixture, the
snapshot and the settle through their modules, so a test can patch one
attribute for each.
"""

import errno
import fcntl
import os
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from romper import display
from romper.runs import (
    DEFAULT_TURN_TIMEOUT_MINUTES,
    DISPLAY_UNAVAILABLE,
    FIXTURE_WORKER,
    GUI_UNAVAILABLE,
    SCOPE_UNDRAINED,
    AgentConfig,
    GuiConfig,
    RepoConfig,
    RunError,
    SandboxConfig,
    artifacts,
    egress,
    launcher,
    readiness,
    scopes,
    store,
    usage,
    worktree,
)
from romper.runs.adapters import (
    ADAPTERS,
    AdapterSpec,
    LaunchContext,
    Steer,
    WorkerAbandoned,
    WorkerSession,
    adapter_for,
    group_gone,
)
from romper.runs.layout import HOME, WORKTREE, RunsLayout, RunsMode
from romper.runs.transitions import RunState, Snapshot, TurnOutcome

# The scope's own TimeoutStopSec, so a stop here never outlasts systemd's.
SCOPE_GRACE_SECONDS = 5.0
# How long the daemon waits for the scope systemd-run created to be loaded and
# to carry an invocation id. The worker has already answered a frame by then.
INVOCATION_WAIT_SECONDS = 5.0
# Why a resumed run whose checkout no longer holds its snapshot is refused.
WORKTREE_CHANGED = "worktree_changed"
# How long one minute of `[runs] turn_timeout` is. The fault driver scales it
# down, so no test waits a real minute.
SECONDS_PER_MINUTE = 60.0
# How many events one turn's worker may have stored (C19). Past it the event
# is counted and dropped, and `run.finished` says how many were dropped. A
# denial romper owes a record goes through `record_approval`, which this never
# touches, so no approval record can be dropped.
MAX_TURN_EVENTS = 5000
# How long a run's display has to make its socket and its cookie, and how
# often that is asked. Xvfb with no desktop on it needs well under a second.
DISPLAY_READY_SECONDS = 30.0
# How long a display stop waits for systemd when its caller has no budget of
# its own, which is every settle. Xvfb ends well under a second after its
# signal. The run's row names a display this gave up on, and the proof pass
# asks for it again, so nothing waits longer: a stopping daemon has a minute
# for all its runs.
DISPLAY_STOP_SECONDS = 5.0
# The least a display stop waits for systemd, however little its caller has
# left: a request cut off before systemd has it would never be carried out.
DISPLAY_STOP_FLOOR_SECONDS = 1.0
DISPLAY_POLL_SECONDS = 0.05


def display_manager() -> display.DisplayManager:
    """The one allocator every display number on this host comes through. It is
    a function so a test can hand the run path its own."""
    return display.DisplayManager()


def acquire_display(
    layout: RunsLayout,
    runs: store.RunStore,
    *,
    run_id: str,
    gui: GuiConfig,
) -> launcher.DisplayLease:
    """Give this run a display of its own, and record it before it exists.

    The order is the slice's invariant 3: reserve the number, write it and its
    generation on the run's row, then start the display's unit. A crash at any
    point leaves the next daemon a row that names exactly the display to
    release. Nothing is returned until the display's single socket and single
    cookie are there and belong to the run account, so no launch binds a path
    somebody else created. `/tmp/.X11-unix` is world-writable on every host
    romper runs on, which makes that an ownership check and no boundary.

    The lease keeps the two descriptors that check opened, and every launch of
    this run binds and reads those, so a unit replaced after the check cannot
    put another socket or another cookie in a worker's reach. The run closes
    the lease once its display is released.
    """
    if not gui.enabled:
        raise RunError(
            GUI_UNAVAILABLE, "this root gives no run a display of its own (runs.gui)"
        )
    manager = display_manager()
    record = manager.reserve(
        kind=display.RUN_KIND, env={"ROMPER_RUN_DISPLAY_SIZE": gui.size}
    )
    number = display.display_number(record.display)
    try:
        runs.record_display(run_id=run_id, display=number, generation=record.generation)
        manager.start_reserved(record)
        invocation_id = manager.unit_invocation_id(record.unit)
        socket_path = manager.x11 / f"X{number}"
        authority = Path(record.authority)
        _wait_for_display(socket_path, authority)
        socket_fd, authority_fd = _check_display_owner(layout, socket_path, authority)
    except BaseException:
        # No worker was given this display, so it goes back here rather than
        # waiting for a settle to notice. A stop that did not take leaves the
        # row naming it, because the row is what asks for the stop again.
        if _stop_display(manager, number=number, generation=record.generation):
            runs.clear_display(
                run_id=run_id, display=number, generation=record.generation
            )
        raise
    return launcher.DisplayLease(
        display=number,
        generation=record.generation,
        socket=socket_path,
        authority=authority,
        invocation_id=invocation_id,
        socket_fd=socket_fd,
        authority_fd=authority_fd,
    )


def check_display_live(screen: launcher.DisplayLease) -> None:
    """Refuse a launch whose display is no longer the one this run was given.

    The unit must still be running the invocation that made the socket this
    launch is about to bind. A display that failed and was restarted, or a
    number another run holds by now, carries another invocation, so the turn
    fails instead of drawing on somebody else's screen. Like the ownership
    check, this is a check and no boundary: `/tmp/.X11-unix` is world-writable.
    """
    unit = display.display_unit(f":{screen.display}", display.RUN_KIND)
    try:
        live = display_manager().unit_invocation_id(unit)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RunError(
            DISPLAY_UNAVAILABLE, "the run display is not running any more"
        ) from None
    if live != screen.invocation_id:
        raise RunError(
            DISPLAY_UNAVAILABLE,
            "the run display is not the one this run was given",
        )


def release_display(
    runs: store.RunStore,
    *,
    run_id: str,
    number: int,
    generation: str,
    deadline: float | None = None,
) -> bool:
    """Release the display this run holds, once.

    The row is what says the run still holds it, so a second release finds
    nothing to do and stops nothing. The row is cleared only once the display
    this run was given is gone, so a stop that did not take leaves a row that
    still names exactly the display to end, which is what the claim loop's next
    pass reads. The answer is whether this call released it.

    A caller with a budget passes the `time.monotonic()` it ends at. The stop
    waits no longer than that for systemd, down to a floor of its own, and the
    write that clears the row no longer than that for the store. Without one
    the stop waits `DISPLAY_STOP_SECONDS`.
    """
    if not runs.holds_display(run_id=run_id, display=number, generation=generation):
        return False
    if not _stop_display(
        display_manager(), number=number, generation=generation, deadline=deadline
    ):
        return False
    return runs.clear_display(
        run_id=run_id,
        display=number,
        generation=generation,
        busy=store.busy_left(deadline),
    )


def _stop_display(
    manager, *, number: int, generation: str, deadline: float | None = None
) -> bool:
    """Stop one run's display by its own number, generation and kind, and
    answer whether that display is gone.

    The record is the decision, not the exception: the allocator removes a
    display's record only after its `systemctl stop` returns, and it refuses
    before it stops anything when the record is missing or names another
    generation or kind. So a display is gone for this caller when this
    number's own record no longer names this run's display, whether this call
    stopped it, somebody else already had, or it was superseded. A stop that
    could not be completed, and this number's own record read as bytes,
    fields or a number this host cannot read, answer False: the caller keeps
    whatever asks for the stop again, and no other display's lease is decided
    by this one's record (B9).

    A record that is not a session raises `ValueError` wherever it is read
    (`display.read_session`), so both handlers hold for a record of any
    shape: this display's own, and a sibling's that the firewall rewrite at
    the end of a stop reads.
    """
    timeout = DISPLAY_STOP_SECONDS
    if deadline is not None:
        timeout = max(DISPLAY_STOP_FLOOR_SECONDS, deadline - time.monotonic())
    try:
        manager.stop(
            f":{number}",
            expected_generation=generation,
            kind=display.RUN_KIND,
            timeout=timeout,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        held = manager.record(f":{number}")
        return (
            held is None
            or held.kind != display.RUN_KIND
            or held.generation != generation
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def display_record_broken(number: int) -> bool:
    """Whether what lies at this display's record can never decide a stop: it
    is a link, or it holds no session. A read that failed for another reason
    may work the next time, so it says nothing about the record."""
    try:
        display_manager().record(f":{number}")
    except ValueError:
        return True
    except OSError as error:
        return error.errno == errno.ELOOP
    return False


def _wait_for_display(socket_path: Path, authority: Path) -> None:
    """Wait for the display's unit to make its socket and its cookie."""
    deadline = time.monotonic() + DISPLAY_READY_SECONDS
    while time.monotonic() < deadline:
        if socket_path.exists() and authority.exists():
            return
        time.sleep(DISPLAY_POLL_SECONDS)
    raise RunError(
        DISPLAY_UNAVAILABLE,
        "the run display did not make its socket and its cookie in time",
    )


def _check_display_owner(
    layout: RunsLayout, socket_path: Path, authority: Path
) -> tuple[int, int]:
    """Refuse a socket or a cookie that is not the run account's own, and keep
    the two descriptors that were checked.

    The caller holds them for the run's life, so every launch binds and reads
    exactly what was checked here. A socket cannot be opened for reading, so
    its descriptor is `O_PATH`, which is all a bind mount needs; the cookie is
    opened for reading, because its bytes are what a launch copies.
    """
    opened: list[int] = []
    try:
        for path, kind in ((socket_path, "socket"), (authority, "cookie")):
            flags = os.O_PATH if kind == "socket" else os.O_RDONLY
            try:
                fd = os.open(path, flags | os.O_NOFOLLOW)
            except OSError:
                raise RunError(
                    DISPLAY_UNAVAILABLE, f"the run display's {kind} could not be opened"
                ) from None
            opened.append(fd)
            info = os.fstat(fd)
            wrong = (
                not stat.S_ISSOCK(info.st_mode)
                if kind == "socket"
                else not stat.S_ISREG(info.st_mode) or bool(info.st_mode & 0o022)
            )
            if wrong or info.st_uid != layout.worker_uid:
                raise RunError(
                    DISPLAY_UNAVAILABLE,
                    f"the run display's {kind} is not one its own unit made",
                )
    except BaseException:
        for fd in opened:
            os.close(fd)
        raise
    socket_fd, authority_fd = opened
    return socket_fd, authority_fd


class LaunchStopped(Exception):
    """A stop ended the wait for a worker that never took the turn.

    No failure ended the launch, so the run settles as one stopped before its
    worker was spawned does.
    """


class LaunchFailed(Exception):
    """A launch that failed before its worker accepted the turn's input.

    The turn never started, so the run settles through the launch failure
    path, which snapshots what the checkout holds before it writes the row.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ScopeUndrained(RunError):
    """The turn's scope would not drain, so a process of this run may still be
    writing and spending.

    The run fails closed with this reason, and it keeps its agent's slot until
    something proves the worker gone, so no second worker of that agent starts
    beside a live one.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(SCOPE_UNDRAINED, f"the run scope is not drained: {detail}")


@dataclass
class DrainProof:
    """Whether this run's worker is proved gone, read by every exit.

    A turn sets it unproved before anything of the run can start, and only
    that turn's own drain sets it back, so a failure that leaves the question
    open keeps the run's agent slot however the driver leaves the turn. The
    daemon's release pass gives the slot back once it has proved the worker
    gone, read-only.
    """

    proved: bool = True


class MonotonicClock:
    def __init__(self, floor: str | None = None) -> None:
        self._last = datetime.fromisoformat(floor).astimezone(UTC) if floor else None

    def now(self) -> str:
        current = datetime.now(UTC)
        if self._last is not None and current < self._last:
            current = self._last
        self._last = current
        return current.isoformat()


def take_worker_lock(layout: RunsLayout, run_dir_fd: int) -> int:
    """Take the run's worker lock before its first worker starts. The worker
    inherits this descriptor, so the lock stays held until every process that
    can still write to the run directory is gone."""
    lock_fd = layout.open_worker_lock(run_dir_fd, create=True)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise RunError(
            "worker_unavailable", "another worker still holds this run"
        ) from None
    except BaseException:
        os.close(lock_fd)
        raise
    return lock_fd


@contextmanager
def staged_snapshot_refs(
    runs: store.RunStore,
    layout: RunsLayout,
    run_dir_fd: int,
    run_dir: Path,
    *,
    run_id: str,
    revision_sha: str,
    turn_seq: int,
    previous_revision: str | None,
) -> Iterator[Callable[[], None]]:
    """Publish a snapshot's refs inside a settle, then keep or clear them by
    the committed row.

    The settle calls the yielded function as its `before_commit`, so the refs
    are on disk before the row names them. If anything then raises, the commit
    may already have happened, so this reads the row back and clears the refs
    only when the row does not hold that revision. It never decides from how
    far the caller got (#51).
    """
    staged = False

    def publish() -> None:
        nonlocal staged
        staged = True
        worktree.publish_snapshot_refs(
            run_dir_fd,
            run_dir,
            revision_sha,
            layout,
            turn_seq=turn_seq,
            previous_revision=previous_revision,
        )

    try:
        yield publish
    except BaseException:
        if staged:
            try:
                if runs.show_run(run_id)["revision_sha"] != revision_sha:
                    worktree.clear_snapshot_refs(
                        run_dir_fd,
                        run_dir,
                        revision_sha,
                        layout,
                        turn_seq=turn_seq,
                        previous_revision=previous_revision,
                    )
            except (RunError, OSError):
                pass
        raise


def abandon_if_stopping(stopping: Callable[[], bool] | None) -> None:
    """Leave the run where it is when the daemon is shutting down, so the
    daemon's own settle decides it with the recovery table."""
    if stopping is not None and stopping():
        raise WorkerAbandoned("the run daemon is shutting down")


def start_scope(
    layout: RunsLayout,
    runs: store.RunStore,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int,
) -> scopes.ScopeRecord | None:
    """Name the scope a host worker will run in and persist it before the
    launch, so a crash in between still leaves the daemon the unit to stop.
    A local worker runs in a process group and has no scope."""
    if layout.mode is RunsMode.LOCAL:
        return None
    record = scopes.ScopeRecord(scopes.unit_name(run_id, turn_seq))
    runs.record_scope_unit(run_id=run_id, turn_id=turn_id, unit=record.unit)
    return record


def drain_scope(
    layout: RunsLayout,
    scope: scopes.ScopeRecord | None,
    handle: subprocess.Popen[bytes] | None,
) -> str | None:
    """Drain the scope a host worker ran in, with the live launcher handle when
    this daemon still holds one. None when nothing can write to the run any
    more; otherwise why the worker is not proved gone.

    A local worker runs in a process group and has no scope, so its group is
    the only proof a local root has: a leader the teardown's reap has not
    collected is a process that may still write, and so is anything the
    leader left in its group. The session signalled that group while its
    leader was unreaped, so this only waits for it to empty. A group that does
    not keeps the run's slot, and the release pass frees it by the run's
    worker lock. A sandboxed local
    worker's own processes are in bubblewrap's pid namespace, which ends with
    bubblewrap, the leader. A turn that never launched holds no handle and
    proves what it always did.
    """
    if scope is None:
        if handle is None:
            return None
        if handle.poll() is None:
            return "the local worker's own process was not reaped"
        if not group_gone(handle, SCOPE_GRACE_SECONDS):
            return "a process of the local worker's group is still running"
        return None
    result = scopes.stop(
        handle, scope, grace=SCOPE_GRACE_SECONDS, cgroup_root=layout.cgroup_root
    )
    return None if isinstance(result, scopes.Drained) else result.reason


def drive_turn(
    layout: RunsLayout,
    runs: store.RunStore,
    run_dir_fd: int,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int = 1,
    delivery: str = store.Delivery.INITIAL.value,
    base_sha: str,
    parent_sha: str | None = None,
    thread_id: str | None = None,
    prompt: str | None,
    prompt_digest: dict[str, int | str],
    clock: MonotonicClock,
    lock_fd: int,
    drain: DrainProof,
    spec: AdapterSpec = ADAPTERS[FIXTURE_WORKER],
    pin: readiness.WorkerPin | None = None,
    settings: AgentConfig | None = None,
    sandbox: SandboxConfig | None = None,
    egress_watch: egress.EgressWatch | None = None,
    stopping: Callable[[], bool] | None = None,
    stop_lock: AbstractContextManager[bool] | None = None,
    turn_timeout: int = DEFAULT_TURN_TIMEOUT_MINUTES,
    screen: launcher.DisplayLease | None = None,
    gui: GuiConfig | None = None,
) -> str:
    """Run the fixture turn, polling for a stop, an interrupt and the turn's
    timeout, then snapshot and settle.

    `parent_sha` is the revision this turn builds on: the run's base commit
    for its first turn, and the revision the last verified turn left for a
    later one. A failure before the worker accepts the input raises
    `LaunchFailed`, because the turn never started, and a stop that ended the
    wait for it raises `LaunchStopped`; a failure after it settles the turn
    `failed` with the checkout the worker left. Returns the state the
    settle left the run in: `starting` when another turn is queued behind
    this one.

    `egress_watch` says what way out this turn's worker gets, and whether the
    rules that judge it still enforce the plan this root has. Each turn asks
    again, because a turn that waited behind another may have waited a while.

    A turn with a screen is recorded, one recording per turn (O6). The
    recording is started before the worker and stopped at the teardown, and
    neither call can fail this turn: an artifact is evidence attached to a
    run, never a condition of it (Q13).

    `drain` is the caller's record of whether this turn's worker is proved
    gone. The teardown is the only thing that can prove it, so any other way
    out of this turn leaves the caller holding the run's slot.
    """
    run_dir = layout.run_dir(run_id)
    scope = start_scope(layout, runs, run_id=run_id, turn_id=turn_id, turn_seq=turn_seq)
    # From here a worker of this run can exist, and nothing but this turn's own
    # teardown can say it is gone again.
    drain.proved = False
    session: WorkerSession | None = None
    handle: subprocess.Popen[bytes] | None = None

    def record_worker(proc: subprocess.Popen[bytes]) -> None:
        nonlocal handle
        handle = proc

    recording: artifacts.Recording | None = None
    undrained: str | None = None
    started = False
    # The code of a failure this driver found while the turn ran. The settle
    # ranks it above a stop, so the run reports what ended the turn.
    failure: str | None = None
    outcome = TurnOutcome.COMPLETED
    launch_error: RunError | None = None
    # What this turn's worker had stored, and what the cap turned away.
    events_stored = 0
    events_dropped = 0
    try:
        way_out = (
            None if egress_watch is None else egress_watch.worker(egress_watch.check())
        )
        launch = (
            launcher.local_launch(sandbox, way_out)
            if scope is None
            else launcher.host_launch(layout, scope, way_out)
        )
        if screen is not None:
            check_display_live(screen)
            recording = artifacts.start(
                layout,
                runs,
                run_dir_fd,
                run_id=run_id,
                turn_id=turn_id,
                turn_seq=turn_seq,
                screen=screen,
                gui=GuiConfig(enabled=True) if gui is None else gui,
                clock=clock,
            )
        session = adapter_for(spec).session(
            spec,
            LaunchContext(
                layout=layout,
                worktree=run_dir / WORKTREE,
                home_dir=run_dir / HOME,
                lock_fd=lock_fd,
                sandbox=launch,
                thread_id=thread_id,
                pinned=pin,
                display=screen,
                prompt=prompt or "",
                settings=settings,
                on_spawn=record_worker,
            ),
        )
        if scope is not None:
            # The worker answered its first frame, so systemd-run has started
            # the scope. A crash before that leaves the column empty, and the
            # unit name alone still decides every stop.
            invocation_id = scopes.wait_invocation_id(
                session.proc, scope, INVOCATION_WAIT_SECONDS
            )
            if invocation_id is not None:
                scope = scopes.ScopeRecord(scope.unit, invocation_id)
                runs.record_scope_invocation_id(
                    run_id=run_id, turn_id=turn_id, invocation_id=invocation_id
                )

        def record_started() -> None:
            # The worker accepted the input, so the turn is its own from here,
            # and a failure is the turn's own.
            nonlocal started
            runs.mark_running(
                run_id=run_id,
                turn_id=turn_id,
                turn_seq=turn_seq,
                delivery=delivery,
                started_at=clock.now(),
                base_sha=base_sha,
                message_at=clock.now(),
                prompt_digest=prompt_digest,
                thread_id=session.thread_id,
            )
            started = True

        def record_thread_id(thread_id: str) -> None:
            runs.record_thread_id(run_id=run_id, turn_id=turn_id, thread_id=thread_id)

        def event_fits() -> bool:
            # C19: what the worker chose to send is capped per turn. Past the
            # cap the event is counted and dropped, so a worker can fill
            # neither the store nor the memory of this thread.
            nonlocal events_dropped
            if events_stored < MAX_TURN_EVENTS:
                return True
            events_dropped += 1
            return False

        def record_event(event_type: str, payload: dict[str, object]) -> None:
            nonlocal events_stored
            if not event_fits():
                return
            runs.append_event(
                run_id=run_id,
                turn_id=turn_id,
                event_type=event_type,
                created_at=clock.now(),
                payload=payload,
            )
            events_stored += 1

        def record_usage(reported: usage.Advance | usage.Fault) -> None:
            # The running totals are durable on the turn row, overwritten on
            # every accepted advance, so the settle and recovery read what the
            # worker reported however the turn ends and whatever the event cap
            # turned away. The event that says it is written in the same
            # transaction, while the cap allows one.
            nonlocal events_stored
            if isinstance(reported, usage.Fault):
                runs.record_turn_usage(
                    run_id=run_id,
                    turn_id=turn_id,
                    state=reported.state.value,
                    model=None,
                    counts=None,
                    created_at=clock.now(),
                    event=None,
                )
                return
            stores_event = event_fits()
            runs.record_turn_usage(
                run_id=run_id,
                turn_id=turn_id,
                state=usage.UsageState.COUNTING.value,
                model=reported.model,
                counts=reported.counts.values(),
                created_at=clock.now(),
                event=(
                    {
                        "turn_seq": turn_seq,
                        "model": reported.model,
                        "counts": usage.counts_payload(reported.counts),
                    }
                    if stores_event
                    else None
                ),
            )
            if stores_event:
                events_stored += 1

        def record_approval(payload: dict[str, object]) -> None:
            # D8: this commit comes before the reply the session writes. A
            # crash in between leaves a record with no reply, and the worker
            # dies with the daemon having been granted nothing.
            runs.append_event(
                run_id=run_id,
                turn_id=turn_id,
                event_type="approval.requested",
                created_at=clock.now(),
                payload={"turn_seq": turn_seq, **payload},
            )

        def settle_steer(seq: int, code: str | None) -> None:
            runs.settle_steer(run_id=run_id, seq=seq, code=code, settled_at=clock.now())

        def claim_steer(seq: int) -> str | None:
            return runs.claim_steer(run_id=run_id, seq=seq)

        timeout_seconds = turn_timeout * SECONDS_PER_MINUTE
        outcome = session.run_turn(
            prompt=prompt or "",
            on_event=record_event,
            on_started=record_started,
            on_thread_id=record_thread_id,
            on_request=record_approval,
            on_usage=record_usage,
            read_control=lambda: runs.read_control(run_id),
            check_egress=(
                None if egress_watch is None else egress.EgressPoll(egress_watch)
            ),
            should_abandon=stopping,
            claim_steer=None if spec.steer is Steer.NONE else claim_steer,
            on_steer=settle_steer,
            interrupt=spec.interrupt,
            idle_timeout=None,
            turn_timeout=timeout_seconds,
        )
        if started:
            session.verify_exited()
        elif outcome is not TurnOutcome.INTERRUPTED:
            # The timeout ended the wait for a worker that never took the turn.
            # The store holds a launch and no turn to settle.
            raise RunError("worker_timeout", "worker never took the turn")
    except RunError as error:
        if not started:
            launch_error = error
        else:
            # The worker accepted the input, so the turn settles with the
            # checkout it left, by the usual ranking.
            failure = error.code
            outcome = TurnOutcome.FAILED
    finally:
        # Nothing of this turn may still write to the run before it is read,
        # and a launch that never finished its handshake leaves a scope too.
        # The process is the one the launch reported, because a handshake that
        # failed gives back no session and may leave its worker alive.
        try:
            if session is not None:
                session.close()
        finally:
            # The drain is both the only thing that stops the scope and the
            # only thing that proves the worker gone, so a close that failed
            # does not skip it, and a drain that fails proves nothing.
            undrained = drain_scope(layout, scope, handle)
            drain.proved = undrained is None
        if recording is not None:
            # The worker is gone, so the recorder has every frame of this turn
            # there will be. Its own unit is stopped here and its row settled.
            artifacts.settle(
                runs,
                run_id=run_id,
                recording=recording,
                turn_seq=turn_seq,
                clock=clock,
            )
    if undrained is not None:
        raise ScopeUndrained(undrained)
    if launch_error is not None:
        raise LaunchFailed(launch_error.code) from launch_error
    if not started:
        raise LaunchStopped

    counts = None if session is None else session.worker_counts()
    previous_revision = parent_sha if turn_seq > 1 else None
    snapshot = worktree.capture_snapshot(
        run_dir_fd, run_dir, parent_sha or base_sha, layout, turn_seq=turn_seq
    )
    # The daemon sets its stop flag under the same lock. A stop that came
    # first leaves the run to the daemon, which settles it as a restart
    # would; a commit that came first stays (invariant 5).
    with stop_lock if stop_lock is not None else nullcontext():
        abandon_if_stopping(stopping)
        with staged_snapshot_refs(
            runs,
            layout,
            run_dir_fd,
            run_dir,
            run_id=run_id,
            revision_sha=snapshot.revision_sha,
            turn_seq=turn_seq,
            previous_revision=previous_revision,
        ) as publish_refs:
            settled = runs.settle_background_run(
                run_id=run_id,
                turn_id=turn_id,
                revision_sha=snapshot.revision_sha,
                tree_sha=snapshot.tree_sha,
                finished_at=clock.now(),
                turn_outcome=outcome,
                failure=failure,
                events_dropped=events_dropped,
                worker_counts=(
                    None if counts is None else {**counts, "events": events_stored}
                ),
                before_commit=publish_refs,
            )
    return str(settled["state"])


def drive_claimed_run(
    layout: RunsLayout,
    repo: RepoConfig | None,
    claim: store.RunClaim,
    *,
    sandbox: SandboxConfig | None = None,
    settings: AgentConfig | None = None,
    stopping: Callable[[], bool] | None = None,
    stop_lock: AbstractContextManager[bool] | None = None,
    turn_timeout: int = DEFAULT_TURN_TIMEOUT_MINUTES,
    gui: GuiConfig | None = None,
) -> None:
    """Build a claimed run's workspace, then drive its turns: the claimed
    one, and each turn queued behind it, on the checkout the turn before it
    left. Any error settles the run failed. A shutdown instead leaves the run
    as it is, for the daemon to settle with the recovery table.

    A failure keeps the run's agent slot unless the turn's teardown proved its
    worker gone. One rule, read by every handler here, so no way out of a turn
    can free a slot beside a worker that may still be alive."""
    runs = store.RunStore(layout)
    clock = MonotonicClock()
    run_dir_fd: int | None = None
    lock_fd: int | None = None
    screen: launcher.DisplayLease | None = None
    drain = DrainProof()
    try:
        # Stored values are parsed here, inside the handler, so a bad one
        # settles the run failed instead of ending the thread.
        clock = MonotonicClock(claim.created_at)
        abandon_if_stopping(stopping)
        spec = store.check_worker(claim.worker)
        adapter = adapter_for(spec)
        launcher.check_worker_launch(layout)
        egress_watch = egress.watch_for(layout, sandbox)
        # Asked before a workspace exists, so a root whose rules do not
        # enforce the plan it has now builds nothing at all.
        egress_watch.check()
        if repo is None:
            raise RunError(
                "repo_not_allowed", "repository is not in the run daemon's config"
            )
        run_dir = layout.run_dir(claim.run_id)
        resumed = claim.delivery != store.Delivery.INITIAL.value
        if resumed:
            # A resumed run meets the directory and the checkout its own
            # earlier worker left behind, so nothing is built here. The
            # checkout is held to the revision the run settled on, and one
            # that changed, or is gone, fails the launch with no worker
            # started and no snapshot of its own.
            try:
                run_dir_fd = layout.open_run_dir(claim.run_id, create=False)
            except OSError as error:
                raise LaunchFailed(WORKTREE_CHANGED) from error
            adapter.check_available(spec)
            try:
                worktree.check_resumed_worktree(
                    run_dir_fd, run_dir, layout, tree_sha=str(claim.tree_sha or "")
                )
            except RunError as error:
                raise LaunchFailed(error.code) from error
        else:
            run_dir_fd = layout.open_run_dir(claim.run_id, create=True)
            adapter.check_available(spec)
            src_git_dir, _ = worktree.resolve_source_repo(
                layout, repo.path, repo.base_ref
            )
            worktree.validate_base_tree(src_git_dir, claim.base_sha, layout)
            worktree.prepare_run_workspace(
                run_dir_fd, run_dir, src_git_dir, repo.base_ref, claim.base_sha, layout
            )
            # The handover comes first: a run marked ready always has a
            # worktree its own worker can write and the recovery walker can
            # read (A3).
            layout.give_worker_dirs(run_dir_fd, run_dir)
        runs.mark_worktree_ready(claim.run_id)
        if claim.gui:
            # A screen is the host's to give: it is a systemd unit running as
            # the run account, which a local root has neither of. Both
            # refusals are the one the caller asked with.
            if layout.mode is RunsMode.LOCAL:
                raise RunError(
                    GUI_UNAVAILABLE,
                    "a local root has no display unit to give a run (runs.gui)",
                )
            screen = acquire_display(
                layout,
                runs,
                run_id=claim.run_id,
                gui=GuiConfig() if gui is None else gui,
            )
        while True:
            # No worker starts once the daemon is stopping: the run then has a
            # ready worktree and no worker, which the table settles
            # interrupted.
            abandon_if_stopping(stopping)
            # D3: the one read of the run before each launch.
            if runs.is_stop_requested(claim.run_id):
                # A stop committed before this turn's worker was spawned, so
                # none is: the run settles stopped with what its checkout
                # holds.
                abort_launch(
                    layout,
                    runs,
                    run_dir_fd,
                    claim=claim,
                    clock=clock,
                    stopping=stopping,
                    stop_lock=stop_lock,
                )
                return
            if lock_fd is None:
                lock_fd = take_worker_lock(layout, run_dir_fd)
            pin = (
                readiness.require_pinned_binary(
                    layout, settings or AgentConfig(agent=spec.key)
                )
                if spec.requires_pin
                else None
            )
            try:
                settled = drive_turn(
                    layout,
                    runs,
                    run_dir_fd,
                    run_id=claim.run_id,
                    turn_id=claim.turn_id,
                    turn_seq=claim.turn_seq,
                    delivery=claim.delivery,
                    base_sha=claim.base_sha,
                    parent_sha=claim.revision_sha,
                    thread_id=claim.thread_id,
                    prompt=claim.prompt,
                    prompt_digest=claim.prompt_digest,
                    clock=clock,
                    lock_fd=lock_fd,
                    drain=drain,
                    spec=spec,
                    pin=pin,
                    settings=settings,
                    sandbox=sandbox,
                    egress_watch=egress_watch,
                    stopping=stopping,
                    stop_lock=stop_lock,
                    turn_timeout=turn_timeout,
                    screen=screen,
                    gui=gui,
                )
            except LaunchStopped:
                abort_launch(
                    layout,
                    runs,
                    run_dir_fd,
                    claim=claim,
                    clock=clock,
                    stopping=stopping,
                    stop_lock=stop_lock,
                )
                return
            if settled != RunState.STARTING:
                return
            # The turn settled with another queued behind it, which launches
            # under this claim with no new check: the checkout is the one the
            # turn just captured.
            following = runs.read_launch(claim.run_id)
            if following is None:
                return
            claim = following
    except WorkerAbandoned:
        # The daemon settles this run before it exits, so the row is left
        # exactly as it is and no event is appended here.
        pass
    except LaunchFailed as failure:
        fail_launch(
            layout,
            runs,
            run_dir_fd,
            claim=claim,
            code=failure.code,
            clock=clock,
        )
    except RunError as error:
        # `ScopeUndrained` arrives here too, with its own reason code. Its
        # hold is the same rule as every other failure's: a worker that may
        # still be alive keeps the run's slot, which only a later proof of its
        # exit gives back.
        fail_run(
            runs,
            claim.run_id,
            claim.turn_id,
            error.code,
            clock,
            worker_held=not drain.proved,
        )
    except BaseException:
        fail_run(
            runs,
            claim.run_id,
            claim.turn_id,
            "run_failed",
            clock,
            worker_held=not drain.proved,
        )
        raise
    finally:
        # The lock and the run directory go last and always: one left open
        # reads as a worker that still holds this run, for as long as this
        # daemon lives.
        try:
            if screen is not None:
                # No worker of this run can start again under this claim, so
                # the display goes back now, unless this turn's own drain
                # proved nothing: a worker that may still be alive may still
                # be drawing, so it keeps the screen as well as the slot, and
                # the pass that proves its exit releases both. That is one
                # rule, read in one place, and `drain.proved` is the place.
                #
                # A release the row says has happened already stops nothing.
                # The lease's own descriptors go either way: no launch of this
                # run can use them again.
                try:
                    if drain.proved:
                        release_display(
                            runs,
                            run_id=claim.run_id,
                            number=screen.display,
                            generation=screen.generation,
                        )
                finally:
                    screen.close()
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            if run_dir_fd is not None:
                os.close(run_dir_fd)


def fail_launch(
    layout: RunsLayout,
    runs: store.RunStore,
    run_dir_fd: int | None,
    *,
    claim: store.RunClaim,
    code: str,
    clock: MonotonicClock,
) -> None:
    """Settle a launch that never reached its worker's first reply.

    What the checkout holds is captured first, so a run whose launch failed
    after its workspace was ready is still resumable from the work that is
    there. A capture that cannot be trusted settles the run closed with no
    revision of its own.
    """
    snapshot = None
    if run_dir_fd is not None and code != WORKTREE_CHANGED:
        try:
            snapshot = worktree.capture_snapshot(
                run_dir_fd,
                layout.run_dir(claim.run_id),
                claim.revision_sha or claim.base_sha,
                layout,
                turn_seq=claim.turn_seq,
            )
        except (RunError, OSError):
            snapshot = None
    if snapshot is None:
        try:
            runs.fail_launch(
                run_id=claim.run_id,
                turn_id=claim.turn_id,
                code=code,
                snapshot=Snapshot.FAILED,
                finished_at=clock.now(),
            )
        except (RunError, OSError):
            pass
        return
    previous_revision = claim.revision_sha if claim.turn_seq > 1 else None
    try:
        with staged_snapshot_refs(
            runs,
            layout,
            run_dir_fd,
            layout.run_dir(claim.run_id),
            run_id=claim.run_id,
            revision_sha=snapshot.revision_sha,
            turn_seq=claim.turn_seq,
            previous_revision=previous_revision,
        ) as publish_refs:
            runs.fail_launch(
                run_id=claim.run_id,
                turn_id=claim.turn_id,
                code=code,
                snapshot=Snapshot.VERIFIED,
                finished_at=clock.now(),
                revision=(snapshot.revision_sha, snapshot.tree_sha),
                before_commit=publish_refs,
            )
    except (RunError, OSError):
        pass


def abort_launch(
    layout: RunsLayout,
    runs: store.RunStore,
    run_dir_fd: int,
    *,
    claim: store.RunClaim,
    clock: MonotonicClock,
    stopping: Callable[[], bool] | None = None,
    stop_lock: AbstractContextManager[bool] | None = None,
) -> None:
    """Settle a launch a stop ended before a worker took its turn, with a
    snapshot of the checkout it had marked ready. Like a turn's settle, it
    publishes and commits under the daemon's stop lock."""
    run_dir = layout.run_dir(claim.run_id)
    try:
        snapshot = worktree.capture_snapshot(
            run_dir_fd,
            run_dir,
            claim.revision_sha or claim.base_sha,
            layout,
            turn_seq=claim.turn_seq,
        )
    except (RunError, OSError) as error:
        runs.abort_launch(
            run_id=claim.run_id,
            turn_id=claim.turn_id,
            snapshot=Snapshot.FAILED,
            code=error.code if isinstance(error, RunError) else "snapshot_unsafe",
            finished_at=clock.now(),
        )
        return
    with stop_lock if stop_lock is not None else nullcontext():
        abandon_if_stopping(stopping)
        with staged_snapshot_refs(
            runs,
            layout,
            run_dir_fd,
            run_dir,
            run_id=claim.run_id,
            revision_sha=snapshot.revision_sha,
            turn_seq=claim.turn_seq,
            previous_revision=claim.revision_sha if claim.turn_seq > 1 else None,
        ) as publish_refs:
            runs.abort_launch(
                run_id=claim.run_id,
                turn_id=claim.turn_id,
                snapshot=Snapshot.VERIFIED,
                finished_at=clock.now(),
                revision=(snapshot.revision_sha, snapshot.tree_sha),
                before_commit=publish_refs,
            )


def fail_run(
    runs: store.RunStore,
    run_id: str,
    turn_id: int,
    reason: str,
    clock: MonotonicClock,
    *,
    worker_held: bool = False,
) -> None:
    """Settle an active run failed. A settled run keeps its committed row.

    `worker_held` keeps the run's slot, for a failure that could not prove the
    run's worker gone.
    """
    try:
        runs.fail_run(
            run_id=run_id,
            turn_id=turn_id,
            reason=reason,
            finished_at=clock.now(),
            worker_held=worker_held,
        )
    except (RunError, OSError):
        pass
