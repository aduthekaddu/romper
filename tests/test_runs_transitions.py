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

from romper.runs import RunError
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.transitions import (
    ACTIVE_TURN_STATES,
    Drain,
    DriverFailed,
    Outcome,
    RecoveryObserved,
    Refusal,
    RunClaimed,
    RunCreated,
    RunState,
    RunView,
    Snapshot,
    SnapshotStatus,
    SteerState,
    SteerView,
    StopRequested,
    TurnChange,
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
    root.mkdir()
    layout = RunsLayout.local(root)
    runs = RunStore(layout)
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
VIEWS: dict[str, RunView] = {
    "none": RunView(state=None),
    "queued": RunView(state=RunState.QUEUED, queued_turns=(_turn(TurnState.QUEUED),)),
    "starting": RunView(
        state=RunState.STARTING,
        worktree_ready=True,
        queued_turns=(_turn(TurnState.QUEUED),),
    ),
    "running": RunView(
        state=RunState.RUNNING,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
    ),
    "stopping": RunView(
        state=RunState.STOPPING,
        worktree_ready=True,
        active_turn=_turn(TurnState.RUNNING),
    ),
    "completed": RunView(
        state=RunState.COMPLETED,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
    ),
    "interrupted": RunView(
        state=RunState.INTERRUPTED,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
    ),
    "stopped": RunView(
        state=RunState.STOPPED,
        snapshot_status=SnapshotStatus.VERIFIED,
        worktree_ready=True,
        has_verified_revision=True,
    ),
    "failed": RunView(
        state=RunState.FAILED,
        snapshot_status=SnapshotStatus.FAILED,
        worktree_ready=True,
        failure_reason="worker_failed",
    ),
}

EVENTS = {
    "created": RunCreated(),
    "claimed": RunClaimed(),
    "worktree_verified": WorktreeVerified(),
    "turn_started": TurnStarted(turn_id=10),
    "stop_requested": StopRequested(),
    "turn_reported": TurnReported(turn_id=10),
    "driver_failed": DriverFailed(turn_id=10, code="worker_failed"),
    "recovery_observed": RecoveryObserved(drain=Drain.FREE, snapshot=Snapshot.VERIFIED),
}


# What apply answers for each pair: `refuse:<code>`, `run:<state>` for an
# outcome that moves the run, `worktree` for the worktree flag alone, or
# `unchanged` for an outcome that writes nothing.
MATRIX: dict[str, dict[str, str]] = {
    "none": {
        "created": "run:queued",
        "claimed": "refuse:run_not_found",
        "worktree_verified": "refuse:run_not_found",
        "turn_started": "refuse:run_not_found",
        "stop_requested": "refuse:run_not_found",
        "turn_reported": "refuse:run_not_found",
        "driver_failed": "refuse:run_not_found",
        "recovery_observed": "refuse:run_not_found",
    },
    "queued": {
        "created": "refuse:run_exists",
        "claimed": "run:starting",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "run:stopped",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "run:failed",
        "recovery_observed": "unchanged",
    },
    "starting": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "worktree",
        "turn_started": "run:running",
        "stop_requested": "run:stopping",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "run:failed",
        "recovery_observed": "run:interrupted",
    },
    "running": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "run:stopping",
        "turn_reported": "run:completed",
        "driver_failed": "run:failed",
        "recovery_observed": "run:interrupted",
    },
    "stopping": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "worktree",
        "turn_started": "refuse:invalid_transition",
        "stop_requested": "unchanged",
        "turn_reported": "run:stopped",
        "driver_failed": "run:failed",
        "recovery_observed": "run:stopped",
    },
    "completed": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:run_already_completed",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
    },
    "interrupted": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:run_interrupted",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
    },
    "stopped": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "unchanged",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
    },
    "failed": {
        "created": "refuse:run_exists",
        "claimed": "refuse:not_queued",
        "worktree_verified": "refuse:store_unavailable",
        "turn_started": "refuse:store_unavailable",
        "stop_requested": "refuse:worker_failed",
        "turn_reported": "refuse:store_unavailable",
        "driver_failed": "refuse:store_unavailable",
        "recovery_observed": "refuse:store_unavailable",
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


def _fold(view: RunView, outcome: Outcome) -> RunView:
    """The view a store would read back after writing this outcome. This is
    the test's own model of the write function, which is what lets a random
    sequence of events be checked against the invariant table."""
    turns = {turn.turn_id: turn for turn in view.queued_turns}
    if view.active_turn is not None:
        turns[view.active_turn.turn_id] = view.active_turn
    if outcome.new_turn is not None:
        turns[1] = TurnView(turn_id=1, seq=1, state=outcome.new_turn)
    for change in outcome.turns:
        turns[change.turn_id] = TurnView(
            turn_id=change.turn_id, seq=change.seq, state=change.state
        )
    steers = {steer.seq: steer for steer in view.steers}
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
        failure_reason=(
            outcome.reason
            if outcome.run_state is RunState.FAILED
            else view.failure_reason
        ),
    )


def _check_invariants(view: RunView, resumable: int | None) -> None:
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
    elif view.state is RunState.STOPPING:
        assert not pending
        non_terminal = len(view.queued_turns) + (view.active_turn is not None)
        assert non_terminal <= 1
    elif view.state is not None:
        assert view.active_turn is None
        assert not view.queued_turns
        assert not open_steers
        if resumable == 1:
            assert view.has_verified_revision


SEQUENCE_EVENTS = (
    "claimed",
    "worktree_verified",
    "turn_started",
    "stop_requested",
    "turn_reported",
    "driver_failed",
    "recovery_observed",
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
    resumable: int | None = created.resumable
    _check_invariants(view, resumable)
    for _ in range(12):
        name = rng.choice(SEQUENCE_EVENTS)
        result = apply(view, EVENTS[name])
        if isinstance(result, Refusal):
            continue
        view = _fold(view, result)
        if result.resumable is not None:
            resumable = result.resumable
        _check_invariants(view, resumable)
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
