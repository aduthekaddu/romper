"""`romper run interrupt` ends the active turn, and `[runs] turn_timeout` ends
a turn that runs too long the same way.

The command marks the active turn `interrupting`, which rejects its pending
steers in the same transaction. The driver reads that at its next poll and
sends `turn/interrupt` once; a worker that does not end the turn within the
grace is stopped. The turn's checkout is captured either way, and the turn
settles by the ranking: a failure, then a stop, then the timeout, then the
operator. Only an operator interrupt lets the turns queued behind it run.
"""

import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    STUBBORN_HOLD,
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _kill_leftover_group,
    _read_audit_records,
    _run_git,
    _run_id_args,
    _seed_hold_scratch_repo,
    _spawn_cli,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_observer_line,
    _wait_for_run_state,
    _wait_group_gone,
)
from test_runs_queue_e2e import (
    RUNNING,
    _crash,
    _finished,
    _gated,
    _gated_run,
    _queue,
    _release_turn,
    _seed_gate,
    _settled,
    _spawn_stop,
    _start,
    _turn_states,
    _worktree,
)
from test_runs_resume_e2e import (
    _completed_run,
    _fixture_turns,
    _shown,
    _turn_rows,
)
from test_runs_steer_e2e import P1, P2, _steer, _steer_args, _steer_rows

pytest_plugins = ["test_runs_core_e2e"]

INTERRUPTS_LOG = "fixture-interrupts.jsonl"
PARTIAL_FILE = "fixture-partial.txt"
# The driver's wait for `turn/completed` after it sent `turn/interrupt`.
INTERRUPT_GRACE_SECONDS = 10.0
# What the host may add to a bound: process reaping, polls, a loaded runner.
MARGIN_SECONDS = 5.0
WAIT_SECONDS = 30.0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemons."""
    return unserved_runs_env


def _interrupt_args(runs_env: LocalRunsEnv, run_id: str) -> list[str]:
    return _run_id_args(runs_env, "interrupt", run_id)


def _interrupt(runs_env: LocalRunsEnv, run_id: str) -> tuple[int, dict]:
    result = runs_env.run_cli(*_interrupt_args(runs_env, run_id))
    try:
        return result.returncode, json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(_cli_output(result)) from None


def _turn_state(runs_env: LocalRunsEnv, run_id: str, seq: int) -> object:
    return next(
        row["state"] for row in _turn_rows(runs_env, run_id) if row["seq"] == seq
    )


def _wait_for_turn(runs_env: LocalRunsEnv, run_id: str, seq: int, state: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while _turn_state(runs_env, run_id, seq) != state:
        assert time.monotonic() < deadline, f"turn {seq} never became {state}"
        time.sleep(0.05)


def _spawn_interrupt(runs_env: LocalRunsEnv, run_id: str) -> subprocess.Popen[str]:
    """Start an interrupt, which waits for the turn to settle, and wait for
    its commit."""
    proc = _spawn_cli(runs_env, _interrupt_args(runs_env, run_id))
    try:
        _wait_for_turn(runs_env, run_id, 1, "interrupting")
    except BaseException:
        _end_cli_if_running(proc)
        raise
    return proc


def _with_turn_timeout(runs_env: LocalRunsEnv, minutes: int) -> None:
    """Set `[runs] turn_timeout` for the daemons this test starts next."""
    text = runs_env.config_path.read_text("utf-8")
    if text.startswith("[runs]\n"):
        text = text.split("\n\n", 1)[1]
    runs_env.config_path.write_text(
        f"[runs]\nturn_timeout = {minutes}\n\n{text}", encoding="utf-8"
    )


def _snapshot_files(runs_env: LocalRunsEnv, run_id: str) -> list[str]:
    git_dir = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    listed = _run_git(
        runs_env.local_root,
        "--git-dir",
        str(git_dir),
        "ls-tree",
        "--name-only",
        "refs/romper/latest",
        ceiling=runs_env.local_root,
    )
    return listed.stdout.split()


def _logged_interrupts(runs_env: LocalRunsEnv, run_id: str) -> list[dict]:
    path = _worktree(runs_env, run_id) / INTERRUPTS_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def _turn_seconds(shown: dict[str, object], seq: int) -> float:
    turns = shown["turns"]
    assert isinstance(turns, list), shown
    [turn] = [turn for turn in turns if turn["seq"] == seq]
    started = datetime.fromisoformat(turn["started_at"])
    finished = datetime.fromisoformat(turn["finished_at"])
    return (finished - started).total_seconds()


def _interrupted(code: int, payload: dict, reason: str) -> None:
    assert code == 0, payload
    assert payload["turn"] == {"seq": 1, "state": "interrupted", "reason": reason}, (
        payload
    )


def test_interrupt_settles_turn_with_verified_snapshot(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """The worker gets one `turn/interrupt` naming its turn and ends it; the
    turn and the run settle `interrupted(operator)` with the partial edit in
    a verified snapshot, and the run can be resumed."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    code, payload = _interrupt(runs_env, run_id)
    _interrupted(code, payload, "operator")
    assert payload["run_id"] == run_id, payload

    shown = _settled(runs_env, run_id)
    assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
        "interrupted",
        "verified",
        True,
    ), shown
    assert _turn_states(_shown(runs_env, run_id)) == [(1, "interrupted", "operator")]
    assert PARTIAL_FILE in _snapshot_files(runs_env, run_id)
    finished = _finished(runs_env, run_id)
    assert (finished["status"], finished["reason"]) == ("interrupted", "operator")
    [logged] = _logged_interrupts(runs_env, run_id)
    [turn] = _fixture_turns(runs_env, run_id)
    assert logged == {
        "thread_id": turn["thread_id"],
        "turn_id": "fixture-turn-1",
        "pid": turn["pid"],
    }, logged
    _, records = _read_audit_records(runs_env.audit_log)
    assert [
        record["outcome"]
        for record in records
        if record.get("action") == "interrupt" and record.get("run_id") == run_id
    ] == ["requested"], records


@pytest.mark.parametrize(
    "control_read_error",
    [False, True],
    ids=["healthy_store", "store_unavailable_after_interrupt"],
)
def test_interrupt_escalates_when_the_worker_ignores_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, control_read_error: bool
) -> None:
    """A worker that never answers the interrupt is stopped after the grace:
    the turn still settles `interrupted(operator)` with a verified snapshot,
    and the worker and its child are gone."""
    observer = tmp_path / "control-read.jsonl"
    fault = "control_read_error_after_interrupt"
    if control_read_error:
        _start(run_daemon, runs_env, launcher=_fault_launcher(fault, observer))
    else:
        _start(run_daemon, runs_env)
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, P1)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, RUNNING)

        began = time.monotonic()
        code, payload = _interrupt(runs_env, run_id)
        elapsed = time.monotonic() - began
        _interrupted(code, payload, "operator")
        if control_read_error:
            _wait_for_observer_line(observer, {"fault": fault, "failed": True})
            _wait_for_observer_line(observer, {"fault": fault, "retried": True})
        assert elapsed <= INTERRUPT_GRACE_SECONDS + MARGIN_SECONDS, elapsed
        assert _wait_group_gone(pids) == [], pids
        shown = _settled(runs_env, run_id)
        assert (shown["state"], shown["snapshot_status"]) == (
            "interrupted",
            "verified",
        ), shown
        assert PARTIAL_FILE in _snapshot_files(runs_env, run_id)
    finally:
        _kill_leftover_group(pids)


def test_operator_interrupt_continues_the_queue(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """An operator interrupt ends only its turn: the turn queued behind it
    runs next and the run completes."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    code, payload = _interrupt(runs_env, run_id)
    _interrupted(code, payload, "operator")
    _wait_for_turn(runs_env, run_id, 2, "running")
    _release_turn(runs_env, run_id)
    assert _settled(runs_env, run_id)["state"] == "completed"
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "operator"),
        (2, "completed", None),
    ]
    assert len(_fixture_turns(runs_env, run_id)) == 2


def _settle_or_release(runs_env: LocalRunsEnv, run_id: str, seconds: float) -> None:
    """Wait this long for the run to settle on its own, then release the
    gate so a turn the timeout missed ends anyway."""
    deadline = time.monotonic() + seconds
    while _shown(runs_env, run_id)["state"] not in ("interrupted", "completed"):
        if time.monotonic() >= deadline:
            _release_turn(runs_env, run_id)
            break
        time.sleep(0.1)
    _settled(runs_env, run_id)


def test_turn_timeout_interrupts_and_cancels_the_queue(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A turn that runs past turn_timeout is interrupted by the driver: the
    turn and the run settle `interrupted(turn_timeout)` and the turn queued
    behind it is cancelled with that reason. The fault driver makes a minute
    one second."""
    _seed_gate(runs_env)
    _with_turn_timeout(runs_env, 2)
    daemon, _, _ = _gated(run_daemon, runs_env, tmp_path, "minute_scale")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    _settle_or_release(runs_env, run_id, 2 + INTERRUPT_GRACE_SECONDS + MARGIN_SECONDS)
    shown = _shown(runs_env, run_id)
    assert _turn_states(shown) == [
        (1, "interrupted", "turn_timeout"),
        (2, "stopped", "turn_timeout"),
    ]
    assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
        "interrupted",
        "verified",
        True,
    ), shown
    assert 2 <= _turn_seconds(shown, 1) <= 2 + INTERRUPT_GRACE_SECONDS + 1
    finished = _finished(runs_env, run_id)
    assert (finished["reason"], finished["cancelled_turns"]) == ("turn_timeout", [2])
    assert daemon.stop() == 0, daemon.output()

    # Control: a timeout the turn stays inside never fires.
    _with_turn_timeout(runs_env, 60)
    _gated(run_daemon, runs_env, tmp_path, "minute_scale")
    control = _gated_run(runs_env)
    time.sleep(1)
    _release_turn(runs_env, control)
    assert _settled(runs_env, control)["state"] == "completed"
    assert _turn_states(_shown(runs_env, control)) == [(1, "completed", None)]


def test_timeout_decided_before_an_operator_interrupt_still_cancels_the_queue(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The timeout is the driver's decision, held in memory. An operator
    interrupt that commits after it does not undo it: the timeout outranks
    the operator, so the queued turn is cancelled, and `interrupt` exits 0
    with the timeout's reason."""
    _seed_gate(runs_env)
    _with_turn_timeout(runs_env, 2)
    fault = "hold_after_timeout_decided"
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _wait_for_observer_line(observer, {"fault": fault})
    interrupt = _spawn_interrupt(runs_env, run_id)
    try:
        release.write_text("go\n", encoding="utf-8")
        interrupted = _finish_cli(interrupt)
    finally:
        _end_cli_if_running(interrupt)
    _interrupted(interrupted.returncode, json.loads(interrupted.stdout), "turn_timeout")
    assert _settled(runs_env, run_id)["state"] == "interrupted"
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "turn_timeout"),
        (2, "stopped", "turn_timeout"),
    ]
    assert len(_logged_interrupts(runs_env, run_id)) == 1


def test_interrupt_refuses_without_an_active_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Queued, starting and settled runs have no turn to interrupt; a
    stopping run is the stop's. Each refusal changes no row."""
    served = _start(run_daemon, runs_env)
    settled_run = str(_completed_run(runs_env, P1)["run_id"])
    code, payload = _interrupt(runs_env, settled_run)
    assert (code, payload["error"]) == (1, "no_active_turn"), payload
    assert _turn_states(_shown(runs_env, settled_run)) == [(1, "completed", None)]
    assert served.stop() == 0, served.output()

    for fault, state in (("hold_claims", "queued"), ("hold_after_claim", "starting")):
        daemon, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
        run_id = _start_background_run(runs_env, P1)
        _wait_for_observer_line(observer, {"fault": fault, "run_id": run_id})
        assert _shown(runs_env, run_id)["state"] == state
        code, payload = _interrupt(runs_env, run_id)
        assert (code, payload["error"]) == (1, "no_active_turn"), (state, payload)
        assert _turn_states(_shown(runs_env, run_id)) == [(1, "queued", None)]
        release.write_text("go\n", encoding="utf-8")
        assert _settled(runs_env, run_id)["state"] == "completed"
        assert daemon.stop() == 0, daemon.output()

    _seed_gate(runs_env)
    _gated(run_daemon, runs_env, tmp_path, "ignore_stop")
    run_id = _gated_run(runs_env)
    stop = _spawn_stop(runs_env, run_id)
    try:
        code, payload = _interrupt(runs_env, run_id)
        assert (code, payload["error"]) == (1, "run_stopping"), payload
        assert _turn_states(_shown(runs_env, run_id)) == [(1, "running", None)]
        _release_turn(runs_env, run_id)
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 0, _cli_output(stopped)


def test_interrupt_refuses_without_a_daemon(runs_env: LocalRunsEnv, run_daemon) -> None:
    """No daemon would ever send the interrupt, so it is refused and the
    turn is left running."""
    _seed_gate(runs_env)
    daemon = _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    _crash(daemon)

    code, payload = _interrupt(runs_env, run_id)
    assert (code, payload["error"]) == (1, "daemon_unavailable"), payload
    assert _turn_state(runs_env, run_id, 1) == "running"


def test_stop_while_interrupting_settles_stopped(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A stop outranks an interrupt that has not ended its turn yet: the
    turn and the run settle stopped, the stop exits 0, and the interrupt
    exits 1 with the stop's reason."""
    _start(run_daemon, runs_env)
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    interrupt = stop = None
    try:
        run_id = _start_background_run(runs_env, P1)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, RUNNING)
        interrupt = _spawn_interrupt(runs_env, run_id)
        stop = _spawn_stop(runs_env, run_id)
        stopped = _finish_cli(stop)
        interrupted = _finish_cli(interrupt)
    finally:
        _end_cli_if_running(interrupt)
        _end_cli_if_running(stop)
        _kill_leftover_group(pids)
    assert stopped.returncode == 0, _cli_output(stopped)
    assert json.loads(stopped.stdout)["state"] == "stopped", stopped.stdout
    assert interrupted.returncode == 1, _cli_output(interrupted)
    assert json.loads(interrupted.stdout)["error"] == "run_stopped"
    assert _turn_states(_shown(runs_env, run_id)) == [(1, "stopped", "run_stopped")]


def test_restart_while_interrupting_settles_interrupted_and_cancels_the_queue(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A daemon that shuts down while a turn is interrupting settles it as a
    restart would: `interrupted(daemon_restart)`, with the queue cancelled.
    The next daemon leaves the settled run alone."""
    daemon = _start(run_daemon, runs_env)
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    interrupt = None
    try:
        run_id = _start_background_run(runs_env, P1)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, RUNNING)
        _queue(runs_env, run_id, P2, 2)
        interrupt = _spawn_interrupt(runs_env, run_id)
        assert daemon.stop() == 0, daemon.output()
        interrupted = _finish_cli(interrupt)
        assert _wait_group_gone(pids) == [], pids
    finally:
        _end_cli_if_running(interrupt)
        _kill_leftover_group(pids)
    _interrupted(
        interrupted.returncode, json.loads(interrupted.stdout), "daemon_restart"
    )
    _start(run_daemon, runs_env)
    shown = _settled(runs_env, run_id)
    assert shown["state"] == "interrupted", shown
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "daemon_restart"),
        (2, "stopped", "daemon_restart"),
    ]
    assert _finished(runs_env, run_id)["cancelled_turns"] == [2]


def test_interrupt_rejects_pending_steers(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """An interrupt that commits after the driver read a pending steer and
    before it claimed it rejects the steer `turn_interrupting` in its own
    transaction: nothing is sent, and the text is gone."""
    _seed_gate(runs_env)
    fault = "hold_before_steer_claim"
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _gated_run(runs_env)
    steer = _spawn_cli(runs_env, _steer_args(runs_env, run_id, P2))
    interrupt = None
    try:
        _wait_for_observer_line(observer, {"fault": fault})
        interrupt = _spawn_interrupt(runs_env, run_id)
        release.write_text("go\n", encoding="utf-8")
        steered = _finish_cli(steer)
        interrupted = _finish_cli(interrupt)
    finally:
        _end_cli_if_running(steer)
        _end_cli_if_running(interrupt)
    payload = json.loads(steered.stdout)
    assert (steered.returncode, payload["error"]) == (1, "steer_rejected"), payload
    assert payload["steer"]["reason"] == "turn_interrupting", payload
    _interrupted(interrupted.returncode, json.loads(interrupted.stdout), "operator")
    assert not (_worktree(runs_env, run_id) / "fixture-steers.jsonl").exists()
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["reason"], row["prompt"]) == (
        "rejected",
        "turn_interrupting",
        None,
    ), row


def test_steer_refuses_while_interrupting(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A turn that is being interrupted takes no more input."""
    _start(run_daemon, runs_env)
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    interrupt = None
    try:
        run_id = _start_background_run(runs_env, P1)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, RUNNING)
        interrupt = _spawn_interrupt(runs_env, run_id)
        code, payload = _steer(runs_env, run_id, P2)
        assert (code, payload["error"]) == (1, "steer_unavailable"), payload
        assert _steer_rows(runs_env, run_id) == []
        interrupted = _finish_cli(interrupt)
    finally:
        _end_cli_if_running(interrupt)
        _kill_leftover_group(pids)
    _interrupted(interrupted.returncode, json.loads(interrupted.stdout), "operator")
    assert _shown(runs_env, run_id)["state"] == "interrupted"


def _control_records(
    runs_env: LocalRunsEnv, run_id: str
) -> list[tuple[object, object, bool]]:
    """Every audit record of an interrupt of this run: its outcome, the reason
    it names, and whether it names a repository."""
    _, records = _read_audit_records(runs_env.audit_log)
    return [
        (record["outcome"], record.get("reason"), "repo" in record)
        for record in records
        if record.get("action") == "interrupt" and record.get("run_id") == run_id
    ]


def test_a_refused_interrupt_is_recorded_as_denied(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """Every refusal exits 1 after a denied audit record. An interrupt the
    store refuses leaves the request's own record and a denial that names the
    code (3C-A1-7); one for a run this host does not hold is refused before
    the request, so it leaves a denial alone, with no repository to name
    (3C-A1-pre)."""
    served = _start(run_daemon, runs_env)
    settled_run = str(_completed_run(runs_env, P1)["run_id"])
    unknown_run = "f" * 16

    settled_code, settled_payload = _interrupt(runs_env, settled_run)
    unknown_code, unknown_payload = _interrupt(runs_env, unknown_run)

    assert (settled_code, settled_payload["error"]) == (1, "no_active_turn"), (
        settled_payload
    )
    assert (unknown_code, unknown_payload["error"]) == (1, "run_not_found"), (
        unknown_payload
    )
    assert _control_records(runs_env, settled_run) == [
        ("requested", None, True),
        ("denied", "no_active_turn", True),
    ]
    assert _control_records(runs_env, unknown_run) == [
        ("denied", "run_not_found", False)
    ]
    assert served.stop() == 0, served.output()
