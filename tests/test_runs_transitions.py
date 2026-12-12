"""One transition table owns every run and turn state change.

`romper/runs/transitions.py` answers `(view, event)` with an outcome or a
refusal, and `romper/runs/store.py` has one function that writes an outcome.
These tests are the three checks the Sub-slice 3C plan asks for: the table is
total, the run invariants hold after every outcome it returns, and no other
module writes a `state` or `prompt` column. The first test drives the real
store, so it fails on its own assertion before the table exists.
"""

import ast
import random
import re
from pathlib import Path

import pytest

from romper.runs import AgentConfig, RunError, RunsConfig
from romper.runs.adapters import ADAPTERS
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.transitions import (
    ACTIVE_TURN_STATES,
    Action,
    ClaimReleased,
    Delivery,
    Drain,
    DriverFailed,
    InterruptRequested,
    LaunchAborted,
    NewTurn,
    Outcome,
    RecoveryObserved,
    Refusal,
    RunClaimed,
    RunCreated,
    RunState,
    RunView,
    Snapshot,
    SnapshotStatus,
    StartFailed,
    SteerChange,
    SteerClaimed,
    SteerRequested,
    SteerSettled,
    SteerState,
    SteerView,
    StopRequested,
    TurnChange,
    TurnOutcome,
    TurnQueued,
    TurnReported,
    TurnStarted,
    TurnState,
    TurnView,
    WorktreeVerified,
    apply,
)

ROMPER_ROOT = Path(__file__).resolve().parent.parent / "romper"
WRITE_FUNCTION = "_write_outcome"
STORE_MODULE = ROMPER_ROOT / "runs" / "store.py"
# A statement that changes a run's or a turn's own state or prompt text.
UPDATE_RE = re.compile(
    r"UPDATE\s+(?:runs|turns|steers)\b[^;]*?\bSET\b([^;]*)", re.IGNORECASE | re.DOTALL
)
SET_PROMPT_RE = re.compile(r"\bSET\s+prompt\b", re.IGNORECASE)
STATE_COLUMN_RE = re.compile(r"\b(?:state|prompt)\s*=", re.IGNORECASE)
PROMPT = "SYNTHETIC-TRANSITION-PROMPT"
AT = "2026-01-01T00:00:00+00:00"


def _store(tmp_path: Path) -> tuple[RunsLayout, RunStore]:
    root = tmp_path.resolve() / "local"
    # A local root nobody else can reach, whatever umask the suite runs
    # under: the store refuses to open any other kind.
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    layout = RunsLayout.local(root)
    runs = RunStore(
        layout,
        scheduler=RunsConfig(
            repos={},
            sandbox=None,
            agents={"codex": AgentConfig("codex", max_concurrent=2)},
        ),
    )
    # Only a run daemon builds a store, so these tests stand in for one before
    # they drive the write paths.
    runs.prepare_store()
    return layout, runs


def _create(runs: RunStore, layout: RunsLayout, run_id: str) -> int:
    result = runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / WORKTREE),
        base_sha="0" * 40,
        created_at=AT,
        prompt_digest=digest_text(PROMPT),
    )
    assert result.turn_id is not None
    return result.turn_id


def test_turn_started_needs_a_ready_worktree(tmp_path: Path) -> None:
    """A turn never starts on a run whose worktree was not verified, and the
    start of a turn never sets that flag itself. The paired case follows: once
    the worktree check has run, the same call starts the turn."""
    layout, runs = _store(tmp_path)
    try:
        outcomes: dict[str, object] = {}

        run_id = "transitionsnoworktree"
        turn_id = _create(runs, layout, run_id)
        claim = runs.claim_run(run_id)
        assert claim is not None
        try:
            runs.mark_running(
                run_id=run_id,
                turn_id=turn_id,
                turn_seq=1,
                delivery="initial",
                started_at=AT,
                base_sha="0" * 40,
                message_at=AT,
                prompt_digest=digest_text(PROMPT),
            )
        except RunError as error:
            outcomes["refused"] = error.code
        else:
            outcomes["refused"] = None
        run = runs.show_run(run_id)
        outcomes["state"] = run["state"]
        outcomes["events"] = [event["type"] for event in run["events"]]

        ready_id = "transitionsreadyworktree"
        ready_turn = _create(runs, layout, ready_id)
        assert runs.claim_run(ready_id) is not None
        runs.mark_worktree_ready(ready_id)
        runs.mark_running(
            run_id=ready_id,
            turn_id=ready_turn,
            turn_seq=1,
            delivery="initial",
            started_at=AT,
            base_sha="0" * 40,
            message_at=AT,
            prompt_digest=digest_text(PROMPT),
        )
        outcomes["ready state"] = runs.show_run(ready_id)["state"]

        assert outcomes == {
            "refused": "invalid_transition",
            "state": "starting",
            "events": ["run.queued"],
            "ready state": "running",
        }
    finally:
        layout.close()


def _turn(state: TurnState) -> TurnView:
    return TurnView(turn_id=10, seq=1, state=state)


# One view per run state, each the shape the driver and the commands really
# meet, so a matrix cell reads as the answer to a question somebody asks.
FIXTURE_CAPABILITIES = ADAPTERS["fixture"]
VIEWS: dict[str, RunView] = {
    "none": RunView(state=None),
    "queued": RunView(
        state=RunState.QUEUED,
        capabilities=FIXTURE_CAPABILITIES,
        queued_turns=(_turn(TurnState.QUEUED),),
    ),
    "starting": RunView(
        state=RunState.STARTING,
        capabilities=FIXTURE_CAPABILITIES,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    ),
    "running": RunView(
        state=RunState.RUNNING,
        capabilities=FIXTURE_CAPABILITIES,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
    ),
    "interrupting": RunView(
        state=RunState.RUNNING,
        capabilities=FIXTURE_CAPABILITIES,
        worktree_ready=True,
        active_turn=_turn(TurnState.INTERRUPTING),
    ),
    "stopping": RunView(
        state=RunState.STOPPING,
        capabilities=FIXTURE_CAPABILITIES,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
    ),
    "completed": RunView(
        state=RunState.COMPLETED,
        capabilities=FIXTURE_CAPABILITIES,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
        resumable=True,
    ),
    "interrupted": RunView(
        state=RunState.INTERRUPTED,
        capabilities=FIXTURE_CAPABILITIES,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
        resumable=True,
    ),
    "stopped": RunView(
        state=RunState.STOPPED,
        capabilities=FIXTURE_CAPABILITIES,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
        resumable=True,
    ),
    "failed": RunView(
        state=RunState.FAILED,
        capabilities=FIXTURE_CAPABILITIES,
        snapshot_status=SnapshotStatus.FAILED,
        worktree_ready=True,
        failure_reason="worker_failed",
    ),
}

EVENTS = {
    "created": RunCreated(),
    "claimed": RunClaimed(),
    "claim_released": ClaimReleased(),
    "worktree_verified": WorktreeVerified(),
    "turn_started": TurnStarted(turn_id=10),
    "stop_requested": StopRequested(),
    "turn_reported": TurnReported(turn_id=10),
    "driver_failed": DriverFailed(turn_id=10, code="worker_failed"),
    "recovery_observed": RecoveryObserved(drain=Drain.FREE, snapshot=Snapshot.VERIFIED),
    "turn_queued_message": TurnQueued(action=Action.MESSAGE),
    "turn_queued_resume": TurnQueued(action=Action.RESUME),
    "start_failed": StartFailed(
        turn_id=10, code="thread_missing", snapshot=Snapshot.VERIFIED
    ),
    "launch_aborted": LaunchAborted(turn_id=10, snapshot=Snapshot.VERIFIED),
    "steer_requested": SteerRequested(),
    "steer_claimed": SteerClaimed(seq=1),
    "steer_settled": SteerSettled(seq=1),
    "interrupt_requested": InterruptRequested(),
    "turn_timed_out": TurnReported(turn_id=10, outcome=TurnOutcome.TURN_TIMEOUT),
    "turn_failed": TurnReported(
        turn_id=10, outcome=TurnOutcome.FAILED, failure="approval_limit"
    ),
}


# What apply answers for each pair: `refuse:<code>`, `run:<state>` for an
# outcome that moves the run, `worktree` for the worktree flag alone,
# `turn:<delivery>` for a turn queued behind an active run, or `unchanged`
# for an outcome that writes nothing.
MATRIX: dict[str, dict[str, str]] = {
    "none": {
        "created": "run:queued",
        "claimed": "refuse:run_not_found",
        "claim_released": "refuse:run_not_found",
        "worktree_verified": "refuse:run_not_found",
        "turn_started": "refuse:run_not_found",
        "stop_requested": "refuse:run_not_found",
        "turn_reported": "refuse:run_not_found",
        "driver_failed": "refuse:run_not_found",
        "recovery_observed": "refuse:run_not_found",
        "turn_queued_message": "refuse:run_not_found",
        "turn_queued_resume": "refuse:run_not_found",
        "start_failed": "refuse:run_not_found",
        "launch_aborted": "refuse:run_not_found",
        "steer_requested": "refuse:run_not_found",
        "steer_claimed": "refuse:run_not_found",
        "steer_settled": "refuse:run_not_found",
        "interrupt_requested": "refuse:run_not_found",
        "turn_timed_out": "refuse:run_not_found",
        "turn_failed": "refuse:run_not_found",
    },
    "queued": {
        "created": "refuse:run_exists",
        "claimed": "run:starting",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "run:stopped",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "run:failed",
        "recovery_observed": "unchanged",
        "turn_queued_message": "turn:queue",
        "turn_queued_resume": "refuse:run_active",
        "start_failed": "refuse:invalid_transition",
        "launch_aborted": "refuse:invalid_transition",
        "steer_requested": "refuse:steer_unavailable",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
    "starting": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:invalid_transition",
        "turn_started": "run:running",
        "stop_requested": "run:stopping",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "run:failed",
        "recovery_observed": "run:interrupted",
        "turn_queued_message": "turn:queue",
        "turn_queued_resume": "refuse:run_active",
        "start_failed": "run:failed",
        "launch_aborted": "refuse:invalid_transition",
        "steer_requested": "refuse:steer_unavailable",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
    "running": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "run:stopping",
        "turn_reported": "run:completed",
        "driver_failed": "run:failed",
        "recovery_observed": "run:interrupted",
        "turn_queued_message": "turn:queue",
        "turn_queued_resume": "refuse:run_active",
        "start_failed": "refuse:invalid_transition",
        "launch_aborted": "refuse:invalid_transition",
        "steer_requested": "steer:pending",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "turn:interrupting",
        "turn_timed_out": "run:interrupted",
        "turn_failed": "run:failed",
    },
    "interrupting": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "run:stopping",
        "turn_reported": "run:interrupted",
        "driver_failed": "run:failed",
        "recovery_observed": "run:interrupted",
        "turn_queued_message": "turn:queue",
        "turn_queued_resume": "refuse:run_active",
        "start_failed": "refuse:invalid_transition",
        "launch_aborted": "refuse:invalid_transition",
        "steer_requested": "refuse:steer_unavailable",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "unchanged",
        "turn_timed_out": "run:interrupted",
        "turn_failed": "run:failed",
    },
    "stopping": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:invalid_transition",
        "turn_started": "refuse:invalid_transition",
        "stop_requested": "unchanged",
        "turn_reported": "run:stopped",
        "driver_failed": "run:failed",
        "recovery_observed": "run:stopped",
        "turn_queued_message": "refuse:run_stopping",
        "turn_queued_resume": "refuse:run_stopping",
        "start_failed": "refuse:invalid_transition",
        "launch_aborted": "refuse:invalid_transition",
        "steer_requested": "refuse:run_stopping",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:run_stopping",
        "turn_timed_out": "run:stopped",
        "turn_failed": "run:failed",
    },
    "completed": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:run_already_completed",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
        "turn_queued_message": "run:queued",
        "turn_queued_resume": "run:queued",
        "start_failed": "refuse:store_unavailable",
        "launch_aborted": "refuse:store_unavailable",
        "steer_requested": "refuse:run_not_active",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
    "interrupted": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:run_interrupted",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
        "turn_queued_message": "run:queued",
        "turn_queued_resume": "run:queued",
        "start_failed": "refuse:store_unavailable",
        "launch_aborted": "refuse:store_unavailable",
        "steer_requested": "refuse:run_not_active",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
    "stopped": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "unchanged",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
        "turn_queued_message": "run:queued",
        "turn_queued_resume": "run:queued",
        "start_failed": "refuse:store_unavailable",
        "launch_aborted": "refuse:store_unavailable",
        "steer_requested": "refuse:run_not_active",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
    "failed": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "claim_released": "refuse:not_starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:worker_failed",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
        "turn_queued_message": "refuse:run_not_resumable",
        "turn_queued_resume": "refuse:run_not_resumable",
        "start_failed": "refuse:store_unavailable",
        "launch_aborted": "refuse:store_unavailable",
        "steer_requested": "refuse:run_not_active",
        "steer_claimed": "refuse:invalid_transition",
        "steer_settled": "refuse:invalid_transition",
        "interrupt_requested": "refuse:no_active_turn",
        "turn_timed_out": "refuse:store_unavailable",
        "turn_failed": "refuse:store_unavailable",
    },
}


def _answer(result: Outcome | Refusal) -> str:
    if isinstance(result, Refusal):
        return f"refuse:{result.code}"
    if result.changes_nothing:
        return "unchanged"
    if result.run_state is not None:
        return f"run:{result.run_state.value}"
    if result.worktree_ready == 1:
        return "worktree"
    if result.new_turn is not None:
        return f"turn:{result.new_turn.delivery.value}"
    if result.new_steer:
        return "steer:pending"
    if result.turns:
        return f"turn:{result.turns[0].state.value}"
    return f"other:{result}"


def test_transition_matrix_is_total() -> None:
    """Every (run state, event) pair answers, and answers what the table says.
    No pair raises, so no caller meets an unhandled state."""
    assert set(MATRIX) == set(VIEWS)
    answers = {
        state: {name: _answer(apply(view, event)) for name, event in EVENTS.items()}
        for state, view in VIEWS.items()
    }
    assert answers == MATRIX


def test_a_stop_during_starting_still_lets_its_turn_start() -> None:
    """The driver owns the launching turn, so a stop that arrived while the
    run was starting does not stop the turn from starting: the run stays
    stopping and the driver then stops the worker it started."""
    view = RunView(
        state=RunState.STOPPING,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(view, TurnStarted(turn_id=10))
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.STOPPING
    assert result.turns == (TurnChange(turn_id=10, seq=1, state=TurnState.RUNNING),)


@pytest.mark.parametrize("state", ("starting", "stopping"))
def test_turn_started_refuses_an_unverified_worktree(state: str) -> None:
    """The pure table says the same thing the store said above, for both run
    states a turn can start in."""
    view = RunView(
        state=RunState(state),
        worktree_ready=False,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(view, TurnStarted(turn_id=10))
    assert isinstance(result, Refusal)
    assert result.code == "invalid_transition"


def test_resume_queues_one_turn_and_clears_the_worktree_flag() -> None:
    """A settled run that is resumable goes back to queued with one new turn,
    and its worktree flag is cleared, so the next claim checks the checkout
    before any worker writes to it."""
    for name in ("completed", "interrupted", "stopped"):
        for action in Action:
            result = apply(VIEWS[name], TurnQueued(action=action))
            assert isinstance(result, Outcome), (name, action)
            assert result.run_state is RunState.QUEUED, (name, action)
            assert result.worktree_ready == 0, (name, action)
            assert result.new_turn == NewTurn(
                state=TurnState.QUEUED, delivery=Delivery.RESUME
            ), (name, action)
            assert result.events == ("run.queued",), (name, action)
            # The run keeps the revision it was resumed from.
            assert not result.clears_revision, (name, action)
            assert result.snapshot_status is None, (name, action)


def test_resume_refuses_a_settled_run_that_is_not_resumable() -> None:
    """The stored flag decides, not the snapshot status: a run that settled
    without a revision it can resume from refuses both commands."""
    view = RunView(
        state=RunState.COMPLETED,
        snapshot_status=SnapshotStatus.VERIFIED,
        has_verified_revision=True,
        resumable=False,
    )
    for action in Action:
        result = apply(view, TurnQueued(action=action))
        assert isinstance(result, Refusal), action
        assert result.code == "run_not_resumable", action


def test_worktree_verified_only_moves_the_flag_once() -> None:
    """The check writes the flag only while it is 0 (plan D2), so a second
    report cannot mark a worktree ready that a resume has since cleared."""
    view = RunView(
        state=RunState.STARTING,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(view, WorktreeVerified())
    assert isinstance(result, Refusal)
    assert result.code == "invalid_transition"


@pytest.mark.parametrize("state", ("starting", "stopping"))
def test_worktree_verified_moves_the_flag_from_zero(state: str) -> None:
    """The move itself, for both run states a check can finish in."""
    view = RunView(
        state=RunState(state),
        worktree_ready=False,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(view, WorktreeVerified())
    assert isinstance(result, Outcome)
    assert result.worktree_ready == 1
    assert result.run_state is None


def _launching(*, worktree_ready: bool, revision: bool) -> RunView:
    """A stopping run whose driver has not spawned the launching turn yet."""
    return RunView(
        state=RunState.STOPPING,
        snapshot_status=SnapshotStatus.VERIFIED if revision else SnapshotStatus.PENDING,
        worktree_ready=worktree_ready,
        has_verified_revision=revision,
        resumable=revision,
        queued_turns=(TurnView(turn_id=10, seq=2, state=TurnState.QUEUED),),
    )


@pytest.mark.parametrize(
    ("worktree_ready", "snapshot", "run_state", "status", "resumable"),
    (
        (True, Snapshot.VERIFIED, RunState.STOPPED, SnapshotStatus.VERIFIED, 1),
        (True, Snapshot.FAILED, RunState.FAILED, SnapshotStatus.FAILED, 0),
        (False, Snapshot.NOT_NEEDED, RunState.STOPPED, SnapshotStatus.VERIFIED, 1),
    ),
)
def test_launch_aborted_stops_the_launching_turn(
    worktree_ready: bool,
    snapshot: Snapshot,
    run_state: RunState,
    status: SnapshotStatus,
    resumable: int,
) -> None:
    """A stop read before the spawn ends the launch: a ready checkout settles
    by its capture, an unchecked one keeps the revision the run already had."""
    result = apply(
        _launching(worktree_ready=worktree_ready, revision=True),
        LaunchAborted(turn_id=10, snapshot=snapshot, code="snapshot_unsafe"),
    )
    assert isinstance(result, Outcome)
    assert (result.run_state, result.snapshot_status, result.resumable) == (
        run_state,
        status,
        resumable,
    )
    assert result.clears_revision is False
    [turn] = result.turns
    assert (turn.seq, turn.state) == (2, TurnState(run_state.value))


def test_recovery_keeps_the_revision_of_an_unchecked_resumed_run() -> None:
    """A daemon start that finds a resumed run claimed but not yet checked
    settles it interrupted, or stopped after a stop, with no capture and the
    revision it had, so the next resume checks the checkout again."""
    observed = RecoveryObserved(drain=Drain.FREE, snapshot=Snapshot.NOT_NEEDED)
    starting = RunView(
        state=RunState.STARTING,
        snapshot_status=SnapshotStatus.VERIFIED,
        has_verified_revision=True,
        queued_turns=(TurnView(turn_id=10, seq=2, state=TurnState.QUEUED),),
    )
    for view, run_state, reason in (
        (starting, RunState.INTERRUPTED, "daemon_restart"),
        (
            _launching(worktree_ready=False, revision=True),
            RunState.STOPPED,
            "run_stopped",
        ),
    ):
        result = apply(view, observed)
        assert isinstance(result, Outcome)
        assert (result.run_state, result.snapshot_status, result.resumable) == (
            run_state,
            SnapshotStatus.VERIFIED,
            1,
        )
        assert result.clears_revision is False
        [turn] = result.turns
        assert (turn.seq, turn.state, turn.reason) == (
            2,
            TurnState(run_state.value),
            reason,
        )
    # A fresh run has no revision to keep, and still fails (B9).
    fresh = apply(
        RunView(state=RunState.STARTING, queued_turns=starting.queued_turns), observed
    )
    assert isinstance(fresh, Outcome)
    assert (fresh.run_state, fresh.resumable) == (RunState.FAILED, 0)


def test_claim_released_puts_a_claim_with_no_checkout_back_in_the_queue() -> None:
    """A claim the daemon gives back as a stop arrives goes back to queued,
    with its turn still queued, only while nothing was built for it (B10)."""
    view = RunView(
        state=RunState.STARTING,
        worktree_ready=False,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(view, ClaimReleased())
    assert result == Outcome(run_state=RunState.QUEUED)


def test_start_failed_keeps_a_verified_snapshot_resumable() -> None:
    """A launch that failed after its snapshot was captured leaves the run
    failed with that code, and resumable: the work is safe to resume from."""
    view = RunView(
        state=RunState.STARTING,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(
        view,
        StartFailed(turn_id=10, code="thread_missing", snapshot=Snapshot.VERIFIED),
    )
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.FAILED
    assert result.reason == "thread_missing"
    assert result.snapshot_status is SnapshotStatus.VERIFIED
    assert result.resumable == 1
    assert not result.clears_revision
    assert result.turns == (
        TurnChange(turn_id=10, seq=1, state=TurnState.FAILED, reason="thread_missing"),
    )


def test_start_failed_without_a_snapshot_is_not_resumable() -> None:
    """A launch whose snapshot could not be captured fails closed: nothing
    says what the worktree holds, so the run is not resumable."""
    view = RunView(
        state=RunState.STARTING,
        worktree_ready=True,
        has_verified_revision=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(
        view,
        StartFailed(turn_id=10, code="handshake_failed", snapshot=Snapshot.FAILED),
    )
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.FAILED
    assert result.snapshot_status is SnapshotStatus.FAILED
    assert result.resumable == 0
    # An earlier turn's revision is still what the run has: a failure here
    # never erases work that was verified before it.
    assert not result.clears_revision


def test_start_failed_outranks_a_stop_that_arrived_first() -> None:
    """A failure the driver detected ranks above a committed stop, so the run
    reports why the launch failed rather than that it was stopped."""
    view = RunView(
        state=RunState.STOPPING,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    )
    result = apply(
        view,
        StartFailed(turn_id=10, code="egress_stale", snapshot=Snapshot.VERIFIED),
    )
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.FAILED
    assert result.reason == "egress_stale"


def test_a_failure_keeps_a_revision_an_earlier_turn_verified() -> None:
    """A run whose second turn fails keeps the revision its first turn
    verified: only a run that never had one ends with none."""
    verified = RunView(
        state=RunState.RUNNING,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
        active_turn=_turn(TurnState.RUNNING),
    )
    kept = apply(verified, DriverFailed(turn_id=10, code="worker_failed"))
    assert isinstance(kept, Outcome)
    assert not kept.clears_revision
    assert kept.resumable == 0

    first = RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
    )
    cleared = apply(first, DriverFailed(turn_id=10, code="worker_failed"))
    assert isinstance(cleared, Outcome)
    assert cleared.clears_revision


def _fold(view: RunView, outcome: Outcome) -> RunView:
    """The view a store would read back after writing this outcome. This is
    the test's own model of the write function, which is what lets a random
    sequence of events be checked against the invariant table."""
    turns = {turn.turn_id: turn for turn in view.turns}
    turns.update({turn.turn_id: turn for turn in view.queued_turns})
    if view.active_turn is not None:
        turns[view.active_turn.turn_id] = view.active_turn
    if outcome.new_turn is not None:
        turn_id = max(turns, default=0) + 1
        seq = max((turn.seq for turn in turns.values()), default=0) + 1
        turns[turn_id] = TurnView(
            turn_id=turn_id, seq=seq, state=outcome.new_turn.state
        )
    for change in outcome.turns:
        turns[change.turn_id] = TurnView(
            turn_id=change.turn_id, seq=change.seq, state=change.state
        )
    steers = {steer.seq: steer for steer in view.steers}
    if outcome.new_steer:
        seq = max(steers, default=0) + 1
        steers[seq] = SteerView(seq=seq, state=SteerState.PENDING)
    for steer_change in outcome.steers:
        steers[steer_change.seq] = SteerView(
            seq=steer_change.seq, state=steer_change.state
        )
    snapshot_status = (
        view.snapshot_status
        if outcome.snapshot_status is None
        else outcome.snapshot_status
    )
    has_revision = view.has_verified_revision
    if outcome.clears_revision:
        has_revision = False
    elif outcome.snapshot_status is SnapshotStatus.VERIFIED:
        has_revision = True
    active = [turn for turn in turns.values() if turn.state in ACTIVE_TURN_STATES]
    assert len(active) <= 1, "turns_one_active"
    return RunView(
        state=view.state if outcome.run_state is None else outcome.run_state,
        snapshot_status=snapshot_status,
        resumable=(
            view.resumable if outcome.resumable is None else bool(outcome.resumable)
        ),
        worktree_ready=(
            view.worktree_ready
            if outcome.worktree_ready is None
            else bool(outcome.worktree_ready)
        ),
        has_verified_revision=has_revision,
        active_turn=active[0] if active else None,
        queued_turns=tuple(
            sorted(
                (turn for turn in turns.values() if turn.state is TurnState.QUEUED),
                key=lambda turn: turn.seq,
            )
        ),
        steers=tuple(sorted(steers.values(), key=lambda steer: steer.seq)),
        turns=tuple(sorted(turns.values(), key=lambda turn: turn.seq)),
        failure_reason=(
            outcome.reason
            if outcome.run_state is RunState.FAILED
            else view.failure_reason
        ),
    )


def _check_invariants(view: RunView) -> None:
    """The invariant table of the plan, for the facts a view carries. Prompt
    text and the steers of an inactive turn arrive with schema v2."""
    open_steers = [
        steer
        for steer in view.steers
        if steer.state in (SteerState.PENDING, SteerState.SENT)
    ]
    pending = [steer for steer in open_steers if steer.state is SteerState.PENDING]
    if view.state is RunState.QUEUED:
        assert view.active_turn is None
        assert view.queued_turns
        assert not open_steers
        assert not view.worktree_ready
    elif view.state is RunState.STARTING:
        assert view.active_turn is None
        assert view.queued_turns
        assert not open_steers
    elif view.state is RunState.RUNNING:
        assert view.active_turn is not None
        assert view.worktree_ready
        if view.active_turn.state is not TurnState.RUNNING:
            assert not pending
    elif view.state is RunState.STOPPING:
        assert not pending
        non_terminal = len(view.queued_turns) + (view.active_turn is not None)
        assert non_terminal <= 1
    elif view.state is not None:
        assert view.active_turn is None
        assert not view.queued_turns
        assert not open_steers
        if view.resumable:
            assert view.has_verified_revision


SEQUENCE_EVENTS = (
    "claimed",
    "worktree_verified",
    "turn_started",
    "stop_requested",
    "turn_reported",
    "driver_failed",
    "recovery_observed",
    "turn_queued_message",
    "turn_queued_resume",
    "start_failed",
    "interrupt_requested",
    "turn_timed_out",
    "turn_failed",
)


@pytest.mark.parametrize("seed", range(120))
def test_invariants_hold_after_every_outcome(seed: int) -> None:
    """A random run of events from a fresh run. After every outcome the write
    function would apply, the invariant table holds."""
    rng = random.Random(seed)
    view = RunView(state=None)
    created = apply(view, RunCreated())
    assert isinstance(created, Outcome)
    view = _fold(view, created)
    _check_invariants(view)
    for _ in range(12):
        name = rng.choice(SEQUENCE_EVENTS)
        result = apply(view, EVENTS[name])
        if isinstance(result, Refusal):
            continue
        view = _fold(view, result)
        _check_invariants(view)
        assert not (view.state is RunState.RUNNING and not view.worktree_ready), (
            "no sequence of events reaches running without a verified worktree"
        )


def _writes_state(text: str) -> bool:
    """Whether this SQL text sets a run's, turn's or steer's state or prompt.

    An UPDATE whose columns are built at run time counts, because the text
    cannot say what it sets: the write function is the only statement that
    does that. So does one that names `state` or `prompt` anywhere after its
    SET, its own guard included, which only the write function needs. An
    UPDATE that spells out other columns, such as the scope unit a host launch
    records or the snapshot the schema upgrade copies onto a turn, changes no
    state.
    """
    if SET_PROMPT_RE.search(text):
        return True
    for match in UPDATE_RE.finditer(text):
        rest = match.group(1)
        if not rest.strip() or "{" in rest or STATE_COLUMN_RE.search(rest):
            return True
    return False


def _function_at(tree: ast.Module, line: int) -> str | None:
    """The innermost function a line belongs to."""
    best: tuple[int, str] | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        end = node.end_lineno or node.lineno
        if node.lineno <= line <= end:
            span = end - node.lineno
            if best is None or span < best[0]:
                best = (span, node.name)
    return None if best is None else best[1]


def test_state_and_prompt_columns_change_only_in_the_write_function() -> None:
    """One function writes a run's or a turn's state and prompt. Anything else
    that writes one is a second transition table nobody reviews."""
    writers: dict[str, set[str | None]] = {}
    for path in sorted(ROMPER_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not _writes_state(source):
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if not _writes_state(node.value):
                continue
            key = str(path.relative_to(ROMPER_ROOT.parent))
            writers.setdefault(key, set()).add(_function_at(tree, node.lineno))
    assert {name: sorted(funcs) for name, funcs in writers.items()} == {
        str(STORE_MODULE.relative_to(ROMPER_ROOT.parent)): [WRITE_FUNCTION]
    }


def _queued(turn_id: int, seq: int) -> TurnView:
    return TurnView(turn_id=turn_id, seq=seq, state=TurnState.QUEUED)


def test_a_turn_with_one_queued_behind_it_sends_the_run_to_starting() -> None:
    """A completed turn with another queued behind it does not settle the
    run: the run goes back to starting with that turn launching, on the
    checkout this turn verified, and finishes nothing."""
    running = TurnView(turn_id=10, seq=1, state=TurnState.RUNNING)
    view = RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=running,
        queued_turns=(_queued(11, 2),),
        turns=(running, _queued(11, 2)),
    )
    result = apply(view, TurnReported(turn_id=10))
    assert isinstance(result, Outcome)
    assert (result.run_state, result.snapshot_status) == (
        RunState.STARTING,
        SnapshotStatus.VERIFIED,
    )
    assert result.turns == (TurnChange(10, 1, TurnState.COMPLETED),)
    assert result.events == () and result.worktree_ready is None
    assert _fold(view, result).launching_turn == _queued(11, 2)


def test_stop_keeps_the_launching_turn_and_cancels_the_rest() -> None:
    """The driver owns the launching turn, so a stop in starting cancels only
    the turns behind it; in running it cancels every queued turn."""
    queued = (_queued(11, 2), _queued(12, 3))
    starting = RunView(
        state=RunState.STARTING, worktree_ready=True, queued_turns=queued
    )
    result = apply(starting, StopRequested())
    assert isinstance(result, Outcome)
    assert result.turns == (TurnChange(12, 3, TurnState.STOPPED, "run_stopped"),)
    running = RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
        queued_turns=queued,
    )
    result = apply(running, StopRequested())
    assert isinstance(result, Outcome)
    assert [change.seq for change in result.turns] == [2, 3]


def test_a_settle_lists_the_turns_an_earlier_stop_cancelled() -> None:
    """`run.finished` lists every turn behind the one the run settles on,
    including turns the stop already cancelled, which W3 no longer sees."""
    running = TurnView(turn_id=10, seq=1, state=TurnState.RUNNING)
    cancelled = TurnView(turn_id=11, seq=2, state=TurnState.STOPPED)
    view = RunView(
        state=RunState.STOPPING,
        worktree_ready=True,
        active_turn=running,
        queued_turns=(_queued(12, 3),),
        turns=(running, cancelled, _queued(12, 3)),
    )
    result = apply(view, TurnReported(turn_id=10, outcome=TurnOutcome.INTERRUPTED))
    assert isinstance(result, Outcome)
    assert result.cancelled_turns == (2, 3)


def test_recovery_keeps_a_queued_runs_next_turn() -> None:
    """A queued run never started: recovery keeps its next turn for the next
    claim and cancels the ones behind it, without settling the run."""
    view = RunView(state=RunState.QUEUED, queued_turns=(_queued(11, 2), _queued(12, 3)))
    result = apply(
        view, RecoveryObserved(drain=Drain.FREE, snapshot=Snapshot.NOT_NEEDED)
    )
    assert isinstance(result, Outcome)
    assert result.run_state is None
    assert result.turns == (TurnChange(12, 3, TurnState.STOPPED, "daemon_restart"),)


def _steering(*steers: SteerView, state: RunState = RunState.RUNNING) -> RunView:
    return RunView(
        state=state,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
        steers=steers,
    )


def test_a_steer_is_claimed_once_then_settled_by_its_reply() -> None:
    """Pending becomes sent only from pending; sent becomes delivered, with
    its message.user, or rejected, in a running or stopping run."""
    pending = SteerView(seq=1, state=SteerState.PENDING)
    claimed = apply(_steering(pending), SteerClaimed(seq=1))
    assert isinstance(claimed, Outcome)
    assert claimed.steers == (SteerChange(1, SteerState.SENT),)
    sent = SteerView(seq=1, state=SteerState.SENT)
    assert isinstance(apply(_steering(sent), SteerClaimed(seq=1)), Refusal)
    for state in (RunState.RUNNING, RunState.STOPPING):
        delivered = apply(_steering(sent, state=state), SteerSettled(seq=1))
        assert isinstance(delivered, Outcome)
        assert delivered.steers == (SteerChange(1, SteerState.DELIVERED),)
        assert delivered.events == ("message.user",)
        rejected = apply(
            _steering(sent, state=state), SteerSettled(seq=1, code="worker_rejected")
        )
        assert isinstance(rejected, Outcome)
        assert rejected.steers == (
            SteerChange(1, SteerState.REJECTED, "worker_rejected"),
        )
    assert isinstance(apply(_steering(pending), SteerSettled(seq=1)), Refusal)


def test_stop_rejects_pending_steers_and_leaves_sent_ones() -> None:
    view = _steering(
        SteerView(seq=1, state=SteerState.SENT),
        SteerView(seq=2, state=SteerState.PENDING),
    )
    result = apply(view, StopRequested())
    assert isinstance(result, Outcome)
    assert result.steers == (SteerChange(2, SteerState.REJECTED, "run_stopped"),)


def test_a_turn_that_hands_over_to_the_next_settles_its_steers() -> None:
    """W2 holds when the run goes back to starting, not only when it
    settles."""
    running = TurnView(turn_id=10, seq=1, state=TurnState.RUNNING)
    view = RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=running,
        queued_turns=(_queued(11, 2),),
        steers=(
            SteerView(seq=1, state=SteerState.PENDING),
            SteerView(seq=2, state=SteerState.SENT),
        ),
    )
    result = apply(view, TurnReported(turn_id=10))
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.STARTING
    assert result.steers == (
        SteerChange(1, SteerState.REJECTED, "turn_ended"),
        SteerChange(2, SteerState.REJECTED, "no_reply"),
    )


def test_interrupt_marks_the_turn_and_rejects_its_pending_steers() -> None:
    """D6: the active turn goes interrupting and its pending steers are
    rejected in the same outcome; a sent steer stays for its reply."""
    view = _steering(
        SteerView(seq=1, state=SteerState.SENT),
        SteerView(seq=2, state=SteerState.PENDING),
    )
    result = apply(view, InterruptRequested())
    assert isinstance(result, Outcome)
    assert result.run_state is None
    assert result.turns == (TurnChange(10, 1, TurnState.INTERRUPTING),)
    assert result.steers == (SteerChange(2, SteerState.REJECTED, "turn_interrupting"),)


@pytest.mark.parametrize(
    ("run_state", "turn_state", "outcome", "expected"),
    [
        (
            RunState.RUNNING,
            TurnState.RUNNING,
            TurnOutcome.COMPLETED,
            ("starting", "completed", None, None),
        ),
        (
            RunState.RUNNING,
            TurnState.RUNNING,
            TurnOutcome.INTERRUPTED,
            ("interrupted", "interrupted", "worker", "worker"),
        ),
        (
            RunState.RUNNING,
            TurnState.RUNNING,
            TurnOutcome.TURN_TIMEOUT,
            ("interrupted", "interrupted", "turn_timeout", "turn_timeout"),
        ),
        (
            RunState.RUNNING,
            TurnState.INTERRUPTING,
            TurnOutcome.COMPLETED,
            ("starting", "interrupted", "operator", None),
        ),
        (
            RunState.RUNNING,
            TurnState.INTERRUPTING,
            TurnOutcome.INTERRUPTED,
            ("starting", "interrupted", "operator", None),
        ),
        (
            RunState.RUNNING,
            TurnState.INTERRUPTING,
            TurnOutcome.TURN_TIMEOUT,
            ("interrupted", "interrupted", "turn_timeout", "turn_timeout"),
        ),
        (
            RunState.STOPPING,
            TurnState.INTERRUPTING,
            TurnOutcome.TURN_TIMEOUT,
            ("stopped", "stopped", "run_stopped", "run_stopped"),
        ),
    ],
)
def test_a_turn_end_is_ranked_and_only_an_operator_interrupt_keeps_the_queue(
    run_state: RunState,
    turn_state: TurnState,
    outcome: TurnOutcome,
    expected: tuple[str, str, str | None, str | None],
) -> None:
    """A stop outranks the timeout, the timeout outranks an operator, and an
    operator outranks the worker's own report. A completed turn and an
    operator interrupt hand over to the queued turn; every other end
    cancels it with the run's reason."""
    active = TurnView(turn_id=10, seq=1, state=turn_state)
    queued = _queued(11, 2)
    view = RunView(
        state=run_state,
        worktree_ready=True,
        active_turn=active,
        queued_turns=(queued,),
        turns=(active, queued),
    )
    result = apply(view, TurnReported(turn_id=10, outcome=outcome))
    assert isinstance(result, Outcome)
    changes = {change.seq: change for change in result.turns}
    cancelled = changes.get(2)
    assert (
        result.run_state.value if result.run_state else None,
        changes[1].state.value,
        changes[1].reason,
        cancelled.reason if cancelled else None,
    ) == expected


@pytest.mark.parametrize(
    ("run_state", "turn_state"),
    [
        (RunState.RUNNING, TurnState.RUNNING),
        (RunState.RUNNING, TurnState.INTERRUPTING),
        (RunState.STOPPING, TurnState.RUNNING),
        (RunState.STOPPING, TurnState.INTERRUPTING),
    ],
)
def test_a_driver_failure_outranks_a_stop_and_an_interrupt(
    run_state: RunState, turn_state: TurnState
) -> None:
    """Rank 2: a failure the driver found while the turn ran settles the turn
    and the run with its own code, above a stop and an operator interrupt. The
    checkout the worker left is kept, so the run is still resumable, and the
    turn queued behind it is cancelled with the same code."""
    active = TurnView(turn_id=10, seq=1, state=turn_state)
    queued = _queued(11, 2)
    view = RunView(
        state=run_state,
        worktree_ready=True,
        active_turn=active,
        queued_turns=(queued,),
        turns=(active, queued),
    )
    result = apply(
        view,
        TurnReported(
            turn_id=10, outcome=TurnOutcome.FAILED, failure="worker_output_limit"
        ),
    )
    assert isinstance(result, Outcome)
    assert result.run_state is RunState.FAILED
    assert result.reason == "worker_output_limit"
    assert result.snapshot_status is SnapshotStatus.VERIFIED
    assert result.resumable == 1
    assert result.turns == (
        TurnChange(
            turn_id=10, seq=1, state=TurnState.FAILED, reason="worker_output_limit"
        ),
        TurnChange(
            turn_id=11, seq=2, state=TurnState.STOPPED, reason="worker_output_limit"
        ),
    )
    assert result.cancelled_turns == (2,)


def test_a_turn_end_names_its_failure_or_none() -> None:
    """A failed outcome carries its code, and no other outcome does: a caller
    cannot report a failure the run has no reason for."""
    with pytest.raises(ValueError):
        TurnReported(turn_id=10, outcome=TurnOutcome.FAILED)
    with pytest.raises(ValueError):
        TurnReported(turn_id=10, failure="worker_output_limit")


def test_a_report_of_another_turn_settles_nothing() -> None:
    """A driver reports the turn it drives. A report that names another turn
    is a report from a turn that already ended, so neither a failure the
    driver found nor the worker's own report settles the running turn
    (3C-A1-2, 3C-A1-3)."""
    running = TurnView(turn_id=10, seq=1, state=TurnState.RUNNING)
    view = RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=running,
        turns=(running,),
    )

    reported = apply(view, TurnReported(turn_id=11))
    failed = apply(view, DriverFailed(turn_id=11, code="run_failed"))

    assert isinstance(reported, Refusal), reported
    assert isinstance(failed, Refusal), failed


@pytest.mark.parametrize("run_state", [RunState.STARTING, RunState.STOPPING])
def test_a_turn_still_waiting_for_its_worker_is_not_reported(run_state) -> None:
    """Only a turn a worker accepted ends with a verified snapshot. A report
    for the turn the driver is still launching would settle a queued turn and
    mark its snapshot verified, whether the run is starting or stopping after
    a stop that arrived there (3C-A1-3)."""
    launching = _queued(10, 1)
    view = RunView(
        state=run_state,
        worktree_ready=True,
        queued_turns=(launching,),
        turns=(launching,),
    )

    result = apply(view, TurnReported(turn_id=10))

    assert isinstance(result, Refusal), result
