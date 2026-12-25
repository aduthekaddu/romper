"""The one map from a run's state to what the next event changes.

`apply(view, event)` is pure: it reads a `RunView` the store took inside its
write transaction, and answers with an `Outcome` the store writes or a
`Refusal` the caller turns into its own error. It opens no file, takes no clock
and raises nothing, so crash recovery, a shutdown and every command can ask it
the same question and get the same answer.

Four rules hold for every outcome, so no cell of the table can forget one:

* W1. A turn that leaves `queued`, and a steer that leaves `pending`, lose
  their raw prompt text. The store's write function reads the old state from
  the view and applies this to every change. The columns arrive with schema
  v2, so there is nothing to clear yet.
* W2. A turn that leaves `running` or `interrupting` settles its steers:
  `pending` ones `rejected(turn_ended)`, `sent` ones `rejected(no_reply)`.
* W3. A run that enters a settled state turns every remaining `queued` turn
  into `stopped(<run reason>)`. Its `run.finished` lists every turn behind the
  one it settles on, whether this settle or an earlier stop cancelled it.
* W4. `resumable` is 1 exactly when the run then has a verified revision and
  the settle was neither a drain nor a snapshot failure.
"""

from dataclasses import dataclass
from enum import Enum, StrEnum

from romper.runs.adapters.base import AdapterSpec, Steer


class RunState(StrEnum):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"
    FAILED = "failed"


class TurnState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    INTERRUPTING = "interrupting"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"
    FAILED = "failed"


class SteerState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    DELIVERED = "delivered"
    REJECTED = "rejected"


class SnapshotStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"


class Delivery(StrEnum):
    """How a turn's input reached the run."""

    INITIAL = "initial"
    QUEUE = "queue"
    RESUME = "resume"


class Action(StrEnum):
    """What a command asked for when it queued a turn."""

    MESSAGE = "message"
    RESUME = "resume"


ACTIVE_RUN_STATES = frozenset(
    {RunState.QUEUED, RunState.STARTING, RunState.RUNNING, RunState.STOPPING}
)
SETTLED_RUN_STATES = frozenset(RunState) - ACTIVE_RUN_STATES
# The states the partial index turns_one_active covers.
ACTIVE_TURN_STATES = frozenset({TurnState.RUNNING, TurnState.INTERRUPTING})
# Why a steer that never reached the worker was settled (W2).
TURN_ENDED = "turn_ended"
NO_REPLY = "no_reply"
# Why a steer the worker refused was settled.
WORKER_REJECTED = "worker_rejected"
# How a delivered steer's input reached the turn, in its `message.user`.
STEER_DELIVERY = "steer"
# Why a pending steer of a turn an operator interrupts never reaches it.
TURN_INTERRUPTING = "turn_interrupting"
# Why a turn ended interrupted: an operator asked, the turn ran past its
# timeout, or the worker ended it on its own.
OPERATOR = "operator"
TURN_TIMEOUT = "turn_timeout"
WORKER = "worker"
# Why a queued turn was cancelled when its run settled stopped (W3).
RUN_STOPPED = "run_stopped"
# Why a daemon start or shutdown left a run interrupted. One code for both, so
# a restart and a stop write the same rows.
DAEMON_RESTART = "daemon_restart"


class TurnOutcome(StrEnum):
    """How the driver saw a turn end: the worker's own report, the timeout the
    driver decided, or a failure the driver found while the turn ran."""

    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    TURN_TIMEOUT = "turn_timeout"
    FAILED = "failed"


class Control(StrEnum):
    """What the driver's poll reads the active turn is asked to do."""

    RUN = "run"
    INTERRUPT = "interrupt"
    STOP = "stop"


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
class TurnView:
    """One turn of the run, as the store read it."""

    turn_id: int
    seq: int
    state: TurnState


@dataclass(frozen=True)
class SteerView:
    """One steer of the active turn, as the store read it."""

    seq: int
    state: SteerState


@dataclass(frozen=True)
class RunView:
    """What one event is judged against. `state` is None for no such run."""

    state: RunState | None
    snapshot_status: SnapshotStatus = SnapshotStatus.PENDING
    worktree_ready: bool = False
    # A revision this run can resume from: a verified snapshot with valid ids.
    has_verified_revision: bool = False
    # The stored flag W4 wrote when this run settled.
    resumable: bool = False
    # The turn in running or interrupting. At most one (turns_one_active).
    active_turn: TurnView | None = None
    # Every queued turn, lowest seq first.
    queued_turns: tuple[TurnView, ...] = ()
    steers: tuple[SteerView, ...] = ()
    # Every turn of the run, lowest seq first.
    turns: tuple[TurnView, ...] = ()
    # The reason a settled run gives for its failure.
    failure_reason: str | None = None
    capabilities: AdapterSpec | None = None

    @property
    def launching_turn(self) -> TurnView | None:
        """The queued turn the driver is launching: the lowest-seq queued turn
        while the run is starting, or while it is stopping after a stop that
        arrived in starting. The driver owns it, so no command cancels it."""
        if self.active_turn is not None:
            return None
        if self.state not in (RunState.STARTING, RunState.STOPPING):
            return None
        return self.queued_turns[0] if self.queued_turns else None

    @property
    def settling_turn(self) -> TurnView | None:
        """The turn a settle of this run ends."""
        return self.active_turn or self.launching_turn


@dataclass(frozen=True)
class NewTurn:
    """A turn this outcome appends to the run, and how its input arrived."""

    state: TurnState
    delivery: Delivery


@dataclass(frozen=True)
class TurnChange:
    """One turn this outcome moves."""

    turn_id: int
    seq: int
    state: TurnState
    reason: str | None = None


@dataclass(frozen=True)
class SteerChange:
    """One steer this outcome settles."""

    seq: int
    state: SteerState
    reason: str | None = None


@dataclass(frozen=True)
class Outcome:
    """What the store writes for one event. A None field is left unchanged."""

    run_state: RunState | None = None
    worktree_ready: int | None = None
    snapshot_status: SnapshotStatus | None = None
    resumable: int | None = None
    # True when this outcome ends the run without a revision to keep.
    clears_revision: bool = False
    # The run reason a settled run reports.
    reason: str | None = None
    # A turn this outcome appends: the first turn of a new run, or a turn a
    # command queued.
    new_turn: NewTurn | None = None
    # True when this outcome appends a pending steer to the active turn.
    new_steer: bool = False
    turns: tuple[TurnChange, ...] = ()
    steers: tuple[SteerChange, ...] = ()
    # The canonical event types this outcome is written with, in order.
    events: tuple[str, ...] = ()
    # The turns behind the settling turn that never ran, for `run.finished`.
    cancelled_turns: tuple[int, ...] = ()

    @property
    def starts_turn(self) -> bool:
        return any(change.state is TurnState.RUNNING for change in self.turns)

    @property
    def settles_run(self) -> bool:
        return self.run_state in SETTLED_RUN_STATES

    @property
    def changes_nothing(self) -> bool:
        return self == Outcome()


@dataclass(frozen=True)
class Refusal:
    """Why this event cannot be applied. The caller owns what it does next."""

    code: str
    message: str


@dataclass(frozen=True)
class RunCreated:
    """A command created the run with its first turn queued."""


@dataclass(frozen=True)
class RunClaimed:
    """The daemon took a queued run to drive."""


@dataclass(frozen=True)
class ClaimReleased:
    """The daemon gave back a claim it made as a stop arrived, before it built
    anything for it."""


@dataclass(frozen=True)
class WorktreeVerified:
    """The run's checkout was built and verified."""


@dataclass(frozen=True)
class TurnStarted:
    """The worker accepted the turn's input."""

    turn_id: int


@dataclass(frozen=True)
class TurnQueued:
    """A command asked for another turn of this run."""

    action: Action


@dataclass(frozen=True)
class StartFailed:
    """The launch of a turn failed before the worker accepted its input."""

    turn_id: int
    code: str
    snapshot: Snapshot


@dataclass(frozen=True)
class LaunchAborted:
    """A stop ended the launch before a worker took the launching turn: the
    driver read it before it spawned one, or while it waited for one to answer.

    `snapshot` is what capturing a ready checkout produced, and `code` why it
    failed; a checkout that was never marked ready is not captured.
    """

    turn_id: int
    snapshot: Snapshot
    code: str | None = None


@dataclass(frozen=True)
class StopRequested:
    """An operator asked the run to stop."""


@dataclass(frozen=True)
class InterruptRequested:
    """An operator asked the active turn to end."""


@dataclass(frozen=True)
class SteerRequested:
    """A command asked to send more input to the running turn."""


@dataclass(frozen=True)
class SteerClaimed:
    """The driver took a pending steer to write to the worker."""

    seq: int


@dataclass(frozen=True)
class SteerSettled:
    """The worker answered a sent steer: delivered when `code` is None, else
    rejected with it."""

    seq: int
    code: str | None = None


@dataclass(frozen=True)
class TurnReported:
    """The active turn ended, with how the driver saw it end.

    `failure` is the code of a failure the driver found while the turn ran: a
    cap, a protocol error, a refused request, an unresponsive worker. It
    belongs to the `failed` outcome and to no other, so a caller cannot report
    a failure without saying what it was, or a code without a failure.
    """

    turn_id: int
    outcome: TurnOutcome = TurnOutcome.COMPLETED
    failure: str | None = None

    def __post_init__(self) -> None:
        if (self.outcome is TurnOutcome.FAILED) != (self.failure is not None):
            raise ValueError("a failed turn reports its code, and only it")


@dataclass(frozen=True)
class DriverFailed:
    """The driver ended the turn itself, with the reason it found."""

    turn_id: int
    code: str


@dataclass(frozen=True)
class RecoveryObserved:
    """A daemon start or shutdown read what an earlier owner left behind.
    `code` is the reason a run it fails gives, and the turns it cancels."""

    drain: Drain
    snapshot: Snapshot
    code: str | None = None


Event = (
    RunCreated
    | RunClaimed
    | ClaimReleased
    | WorktreeVerified
    | TurnQueued
    | TurnStarted
    | StartFailed
    | LaunchAborted
    | StopRequested
    | InterruptRequested
    | SteerRequested
    | SteerClaimed
    | SteerSettled
    | TurnReported
    | DriverFailed
    | RecoveryObserved
)

NO_RUN = Refusal("run_not_found", "run was not found")


@dataclass(frozen=True)
class Settle:
    """The row a recovery or shutdown writes for one run."""

    state: str
    snapshot_status: str
    resumable: int


def needs_snapshot(state: str, worktree_ready: bool) -> bool:
    """Whether this run's worktree must be captured before it settles."""
    return worktree_ready and state in (
        RunState.STARTING,
        RunState.RUNNING,
        RunState.STOPPING,
    )


def _settled(
    view: RunView,
    *,
    run_state: RunState,
    snapshot_status: SnapshotStatus | None,
    reason: str | None = None,
) -> Outcome:
    """One settled outcome, with W2, W3 and W4 applied to it.

    Every settle of a run goes through here, so no caller can write a settled
    row that forgets a leftover turn, a leftover steer or the resumable rule.
    """
    turn_state = TurnState(run_state.value)
    settling = view.settling_turn
    run_reason = reason if reason is not None else _run_reason(run_state)
    turns = (
        ()
        if settling is None
        else (
            TurnChange(
                turn_id=settling.turn_id,
                seq=settling.seq,
                state=turn_state,
                # A stopped turn says why, as the turns a stop cancels do.
                reason=RUN_STOPPED if run_state is RunState.STOPPED else reason,
            ),
        )
    )
    # W3: every queued turn the driver does not own is cancelled.
    cancelled = _cancel(
        tuple(
            turn
            for turn in view.queued_turns
            if settling is None or turn.turn_id != settling.turn_id
        ),
        run_reason,
    )
    steers = _end_steers(view)
    # W4: a run is resumable exactly when it then has a verified revision and
    # this settle was not a drain or snapshot failure. A failure with no
    # snapshot cannot say what the worktree holds, so it fails closed; a
    # revision an earlier turn verified is still the run's and is kept.
    keeps_revision = (
        view.has_verified_revision or snapshot_status is SnapshotStatus.VERIFIED
    )
    resumable = keeps_revision and snapshot_status is not SnapshotStatus.FAILED
    # Turns run in seq order, so every turn behind the settling one never ran:
    # W3 cancels it here, or a stop cancelled it before.
    behind = (
        tuple(turn.seq for turn in view.turns if turn.seq > settling.seq)
        if settling is not None
        else tuple(change.seq for change in cancelled)
    )
    return Outcome(
        run_state=run_state,
        snapshot_status=snapshot_status,
        resumable=1 if resumable else 0,
        clears_revision=not keeps_revision,
        reason=reason,
        turns=turns + cancelled,
        steers=steers,
        events=("run.finished",),
        cancelled_turns=behind,
    )


def _end_steers(view: RunView) -> tuple[SteerChange, ...]:
    """W2: a turn that ends settles the steers that never got a reply."""
    return tuple(
        SteerChange(
            seq=steer.seq,
            state=SteerState.REJECTED,
            reason=TURN_ENDED if steer.state is SteerState.PENDING else NO_REPLY,
        )
        for steer in view.steers
        if steer.state in (SteerState.PENDING, SteerState.SENT)
    )


def _cancel(turns: tuple[TurnView, ...], reason: str) -> tuple[TurnChange, ...]:
    """Queued turns that will never run, each stopped with this reason."""
    return tuple(
        TurnChange(
            turn_id=turn.turn_id, seq=turn.seq, state=TurnState.STOPPED, reason=reason
        )
        for turn in turns
    )


def _run_reason(run_state: RunState) -> str:
    """What a settled run gives as its reason, for the turns it cancels."""
    return RUN_STOPPED if run_state is RunState.STOPPED else run_state.value


def _recover(view: RunView, event: RecoveryObserved) -> Outcome | Refusal:
    """The rule table a daemon start and a daemon shutdown share.

    A `queued` run never started, so its next turn is claimed again; the
    turns queued behind that one are cancelled.
    """
    state = view.state
    if state not in ACTIVE_RUN_STATES:
        return Refusal("store_unavailable", f"{state} is not an active run state")
    if state is RunState.QUEUED:
        return Outcome(turns=_cancel(view.queued_turns[1:], DAEMON_RESTART))
    failed = _settled(
        view,
        run_state=RunState.FAILED,
        snapshot_status=SnapshotStatus.FAILED,
        reason=event.code,
    )
    if event.drain is Drain.HELD or event.snapshot is Snapshot.FAILED:
        # Fail closed: a worker that may still write, and work that cannot be
        # captured safely, are never reported as resumable.
        return failed
    if not view.worktree_ready:
        # No worker wrote to a checkout the run has not verified, so nothing
        # is captured. A run resumed from a verified revision keeps it, with
        # its checkout still unchecked for the next resume to check; a fresh
        # run has nothing durable. A requested stop still happened.
        if state is RunState.STOPPING:
            return _settled(
                view, run_state=RunState.STOPPED, snapshot_status=_kept_status(view)
            )
        if view.has_verified_revision:
            return _settled(
                view,
                run_state=RunState.INTERRUPTED,
                snapshot_status=SnapshotStatus.VERIFIED,
                reason=DAEMON_RESTART,
            )
        return failed
    if event.snapshot is not Snapshot.VERIFIED:
        return failed
    if state is RunState.STOPPING:
        return _settled(
            view, run_state=RunState.STOPPED, snapshot_status=SnapshotStatus.VERIFIED
        )
    return _settled(
        view,
        run_state=RunState.INTERRUPTED,
        snapshot_status=SnapshotStatus.VERIFIED,
        reason=DAEMON_RESTART,
    )


def _kept_status(view: RunView) -> SnapshotStatus:
    """The snapshot status of a run that settles without a capture: the
    revision it already had, if any."""
    return (
        SnapshotStatus.VERIFIED
        if view.has_verified_revision
        else SnapshotStatus.PENDING
    )


def _abort_launch(view: RunView, event: LaunchAborted) -> Outcome | Refusal:
    """A stop the driver read after the checkout check and before a worker
    took the turn: the turn never starts, and the run settles stopped with
    what its checkout holds."""
    if view.state not in ACTIVE_RUN_STATES:
        return Refusal("store_unavailable", "run settled before its launch ended")
    turn = view.launching_turn
    if (
        view.state is not RunState.STOPPING
        or turn is None
        or turn.turn_id != event.turn_id
    ):
        return Refusal("invalid_transition", "run has no launch a stop can end")
    if not view.worktree_ready:
        return _settled(
            view, run_state=RunState.STOPPED, snapshot_status=_kept_status(view)
        )
    if event.snapshot is not Snapshot.VERIFIED:
        return _settled(
            view,
            run_state=RunState.FAILED,
            snapshot_status=SnapshotStatus.FAILED,
            reason=event.code or "snapshot_unsafe",
        )
    return _settled(
        view, run_state=RunState.STOPPED, snapshot_status=SnapshotStatus.VERIFIED
    )


def _start_turn(view: RunView, event: TurnStarted) -> Outcome | Refusal:
    if view.state not in (RunState.STARTING, RunState.STOPPING):
        return Refusal("store_unavailable", "run state changed before start")
    if not view.worktree_ready:
        # The checkout is what a snapshot captures and what the worker edits,
        # so no turn runs before the worktree check verified it.
        return Refusal("invalid_transition", "run has no verified worktree")
    turn = view.launching_turn
    if turn is None or turn.turn_id != event.turn_id:
        return Refusal("invalid_transition", "run has no turn to start")
    # A stop that arrived first keeps the run stopping: the driver stops the
    # worker it just started.
    stopping = view.state is RunState.STOPPING
    return Outcome(
        run_state=RunState.STOPPING if stopping else RunState.RUNNING,
        turns=(
            TurnChange(turn_id=turn.turn_id, seq=turn.seq, state=TurnState.RUNNING),
        ),
        events=("run.started", "message.user"),
    )


def _queue_turn(view: RunView, event: TurnQueued) -> Outcome | Refusal:
    """Another turn of this run, asked for by `message` or `resume`.

    On a settled run both mean the same thing: the run goes back to queued
    with one more turn, and its worktree flag is cleared so the next claim
    checks the checkout before a worker writes to it. On an active run a
    `message` queues the turn behind the ones it already has, and the driver
    launches it under the same claim.
    """
    if view.state is RunState.STOPPING:
        return Refusal("run_stopping", "run is stopping")
    if view.state in ACTIVE_RUN_STATES:
        if event.action is Action.RESUME:
            return Refusal("run_active", "run is still active")
        return Outcome(
            new_turn=NewTurn(state=TurnState.QUEUED, delivery=Delivery.QUEUE)
        )
    if not view.resumable:
        return Refusal("run_not_resumable", "run cannot be resumed")
    return Outcome(
        run_state=RunState.QUEUED,
        worktree_ready=0,
        new_turn=NewTurn(state=TurnState.QUEUED, delivery=Delivery.RESUME),
        events=("run.queued",),
    )


def _fail_launch(view: RunView, event: StartFailed) -> Outcome | Refusal:
    """A launch that failed before its worker accepted the turn's input.

    A failure the driver detected ranks above a stop that arrived first, so
    the run reports the code that ended the launch either way.
    """
    if view.state not in ACTIVE_RUN_STATES:
        return Refusal("store_unavailable", "run settled before its launch failed")
    turn = view.launching_turn
    if turn is None or turn.turn_id != event.turn_id:
        return Refusal("invalid_transition", "run has no launching turn")
    return _settled(
        view,
        run_state=RunState.FAILED,
        snapshot_status=(
            SnapshotStatus.VERIFIED
            if event.snapshot is Snapshot.VERIFIED
            else SnapshotStatus.FAILED
        ),
        reason=event.code,
    )


def _request_stop(view: RunView) -> Outcome | Refusal:
    state = view.state
    if state is RunState.QUEUED:
        # No daemon thread holds a queued run, so the stop settles it here.
        return _settled(view, run_state=RunState.STOPPED, snapshot_status=None)
    if state in (RunState.STARTING, RunState.RUNNING):
        # The driver keeps the launching or active turn and stops it; every
        # turn queued behind it is cancelled now.
        launching = view.launching_turn
        behind = tuple(
            turn
            for turn in view.queued_turns
            if launching is None or turn.turn_id != launching.turn_id
        )
        # A pending steer never reaches the worker; a sent one stays for the
        # driver, which settles it from the reply or at the turn's end.
        return Outcome(
            run_state=RunState.STOPPING,
            turns=_cancel(behind, RUN_STOPPED),
            steers=_reject_pending(view, RUN_STOPPED),
        )
    if state is RunState.STOPPING:
        # The driver already has it; the caller waits for the settle.
        return Outcome()
    if state is RunState.STOPPED:
        if view.worktree_ready and not view.has_verified_revision:
            return Refusal(
                "run_failed", "stopped run does not have a verified snapshot"
            )
        return Outcome()
    if state is RunState.COMPLETED:
        return Refusal("run_already_completed", "run already completed")
    if state is RunState.INTERRUPTED:
        return Refusal("run_interrupted", "run is already interrupted")
    return Refusal(view.failure_reason or "run_failed", "run already failed")


def _reject_pending(view: RunView, reason: str) -> tuple[SteerChange, ...]:
    return tuple(
        SteerChange(seq=steer.seq, state=SteerState.REJECTED, reason=reason)
        for steer in view.steers
        if steer.state is SteerState.PENDING
    )


def _request_interrupt(view: RunView) -> Outcome | Refusal:
    """D6: the active turn goes `interrupting`, and its pending steers are
    rejected in the same transaction, so the driver claims none of them. The
    driver sends the interrupt at its next poll."""
    if view.state is RunState.STOPPING:
        return Refusal("run_stopping", "run is stopping")
    active = view.active_turn
    if view.state is not RunState.RUNNING or active is None:
        return Refusal("no_active_turn", "run has no active turn to interrupt")
    if active.state is TurnState.INTERRUPTING:
        # Already asked; the caller waits for the same settle.
        return Outcome()
    return Outcome(
        turns=(
            TurnChange(
                turn_id=active.turn_id, seq=active.seq, state=TurnState.INTERRUPTING
            ),
        ),
        steers=_reject_pending(view, TURN_INTERRUPTING),
    )


def _steer_of(view: RunView, seq: int) -> SteerView | None:
    return next((steer for steer in view.steers if steer.seq == seq), None)


def _request_steer(view: RunView) -> Outcome | Refusal:
    """More input for the turn that runs, held until the driver claims it."""
    if view.capabilities is None or view.capabilities.steer is Steer.NONE:
        return Refusal("steer_unsupported", "the run's adapter does not support steer")
    if view.state in (RunState.QUEUED, RunState.STARTING):
        return Refusal("steer_unavailable", "run has no running turn to steer")
    if view.state is RunState.STOPPING:
        return Refusal("run_stopping", "run is stopping")
    if view.state is not RunState.RUNNING:
        return Refusal("run_not_active", "run is not active")
    if view.active_turn is None or view.active_turn.state is not TurnState.RUNNING:
        return Refusal("steer_unavailable", "the active turn is not running")
    return Outcome(new_steer=True)


def _claim_steer(view: RunView, event: SteerClaimed) -> Outcome | Refusal:
    """D5: a pending steer of a running turn becomes sent before its frame
    is written, so a stop or an interrupt that rejected it first wins."""
    steer = _steer_of(view, event.seq)
    if (
        view.state is not RunState.RUNNING
        or view.active_turn is None
        or view.active_turn.state is not TurnState.RUNNING
        or steer is None
        or steer.state is not SteerState.PENDING
    ):
        return Refusal("invalid_transition", "no pending steer to claim")
    return Outcome(steers=(SteerChange(seq=steer.seq, state=SteerState.SENT),))


def _settle_steer(view: RunView, event: SteerSettled) -> Outcome | Refusal:
    """The worker's reply to a sent steer, in a run that is running or
    stopping: a stop leaves sent steers for their reply."""
    steer = _steer_of(view, event.seq)
    if (
        view.state not in (RunState.RUNNING, RunState.STOPPING)
        or steer is None
        or steer.state is not SteerState.SENT
    ):
        return Refusal("invalid_transition", "no sent steer to settle")
    if event.code is not None:
        return Outcome(
            steers=(
                SteerChange(
                    seq=steer.seq, state=SteerState.REJECTED, reason=event.code
                ),
            )
        )
    return Outcome(
        steers=(SteerChange(seq=steer.seq, state=SteerState.DELIVERED),),
        events=("message.user",),
    )


def _report_turn(view: RunView, event: TurnReported) -> Outcome | Refusal:
    """A turn that ended with a verified snapshot, settled by the ranking: a
    failure the driver found, then a stop, then the timeout, then an operator
    interrupt, then the worker's own report. Only an operator interrupt and a
    completed turn let the queue go on."""
    # The turn a worker accepted, never the one the driver is still
    # launching: only an accepted turn ends with a snapshot of its own work
    # (3C-A1-3).
    turn = view.active_turn
    if turn is None or turn.turn_id != event.turn_id:
        return Refusal("store_unavailable", "turn state changed before settlement")
    if view.state not in (RunState.RUNNING, RunState.STOPPING):
        return Refusal("store_unavailable", "run state changed before settlement")
    if event.failure is not None:
        # Rank 2: a failure the driver found outranks a stop that arrived
        # first, so the run reports what ended the turn. The checkout the
        # worker left is captured and kept, so the run is still resumable.
        return _settled(
            view,
            run_state=RunState.FAILED,
            snapshot_status=SnapshotStatus.VERIFIED,
            reason=event.failure,
        )
    if view.state is RunState.STOPPING:
        return _settled(
            view, run_state=RunState.STOPPED, snapshot_status=SnapshotStatus.VERIFIED
        )
    if event.outcome is TurnOutcome.TURN_TIMEOUT:
        reason: str | None = TURN_TIMEOUT
    elif turn.state is TurnState.INTERRUPTING:
        reason = OPERATOR
    elif event.outcome is TurnOutcome.INTERRUPTED:
        reason = WORKER
    else:
        reason = None
    if reason in (None, OPERATOR) and view.queued_turns:
        # The next queued turn launches under the same claim, on the checkout
        # this turn left, so the run goes back to starting without settling.
        return Outcome(
            run_state=RunState.STARTING,
            snapshot_status=SnapshotStatus.VERIFIED,
            turns=(
                TurnChange(
                    turn_id=turn.turn_id,
                    seq=turn.seq,
                    state=TurnState.COMPLETED
                    if reason is None
                    else TurnState.INTERRUPTED,
                    reason=reason,
                ),
            ),
            steers=_end_steers(view),
        )
    return _settled(
        view,
        run_state=RunState.COMPLETED if reason is None else RunState.INTERRUPTED,
        snapshot_status=SnapshotStatus.VERIFIED,
        reason=reason,
    )


def apply(view: RunView, event: Event) -> Outcome | Refusal:
    """What this event changes about this run, or why it cannot."""
    if view.state is None:
        if isinstance(event, RunCreated):
            return Outcome(
                run_state=RunState.QUEUED,
                snapshot_status=SnapshotStatus.PENDING,
                resumable=0,
                worktree_ready=0,
                new_turn=NewTurn(state=TurnState.QUEUED, delivery=Delivery.INITIAL),
                events=("run.queued",),
            )
        return NO_RUN
    if isinstance(event, RunCreated):
        return Refusal("run_exists", "run already exists")
    if isinstance(event, RunClaimed):
        if view.state is not RunState.QUEUED:
            return Refusal("not_queued", "run is no longer queued")
        return Outcome(run_state=RunState.STARTING)
    if isinstance(event, ClaimReleased):
        if view.state is not RunState.STARTING or view.worktree_ready:
            return Refusal("not_starting", "run has left its claim")
        # No worker started and no checkout was built, so the run goes back
        # in the queue for the next daemon (B10).
        return Outcome(run_state=RunState.QUEUED)
    if isinstance(event, WorktreeVerified):
        if view.state not in (RunState.STARTING, RunState.STOPPING):
            return Refusal(
                "store_unavailable", "run state changed before its worktree was ready"
            )
        if view.worktree_ready:
            # The flag moves only from 0, so a check whose run was re-queued
            # by a resume in between cannot mark the new checkout ready.
            return Refusal("invalid_transition", "run worktree is already ready")
        return Outcome(worktree_ready=1)
    if isinstance(event, TurnQueued):
        return _queue_turn(view, event)
    if isinstance(event, StartFailed):
        return _fail_launch(view, event)
    if isinstance(event, LaunchAborted):
        return _abort_launch(view, event)
    if isinstance(event, TurnStarted):
        return _start_turn(view, event)
    if isinstance(event, StopRequested):
        return _request_stop(view)
    if isinstance(event, InterruptRequested):
        return _request_interrupt(view)
    if isinstance(event, SteerRequested):
        return _request_steer(view)
    if isinstance(event, SteerClaimed):
        return _claim_steer(view, event)
    if isinstance(event, SteerSettled):
        return _settle_steer(view, event)
    if isinstance(event, TurnReported):
        return _report_turn(view, event)
    if isinstance(event, DriverFailed):
        if view.state not in ACTIVE_RUN_STATES:
            return Refusal("store_unavailable", "run settled before it failed")
        settling = view.settling_turn
        if settling is not None and settling.turn_id != event.turn_id:
            # A driver reports the turn it drives. A report that names another
            # turn comes from a turn that already ended, so it fails neither
            # the run nor the turn that is running now (3C-A1-2).
            return Refusal("store_unavailable", "turn changed before it failed")
        return _settled(
            view,
            run_state=RunState.FAILED,
            snapshot_status=SnapshotStatus.FAILED,
            reason=event.code,
        )
    return _recover(view, event)
