"""`romper run message` queues follow-up turns behind the turn that runs.

The run's driver launches each queued turn under the same claim once the turn
before it settles, with no new check of the checkout it just captured. A stop
cancels every queued turn except one the driver is already launching, and a
daemon restart keeps a queued run's next turn but cancels the ones behind it.
Every settle lists the turns it cancelled, whoever cancelled them.
"""

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _git_store,
    _run_git,
    _run_id_args,
    _spawn_cli,
    _start_background_run,
    _wait_for_observer_line,
    _wait_for_run_state,
    _wait_worker_gone,
)
from test_runs_resume_e2e import (
    P1,
    P2,
    _completed_run,
    _events,
    _fixture_turns,
    _missing_ref,
    _resume,
    _run_row,
    _shown,
    _snapshot_ref,
    _turn_rows,
)

from romper.runs.audit import digest_text

pytest_plugins = ["test_runs_core_e2e"]

P3 = "SYNTHETIC-QUEUE-THIRD-PROMPT"
P4 = "SYNTHETIC-QUEUE-FOURTH-PROMPT"
GATE_MARKER = "fixture-gate.txt"
GATE_RELEASE = "fixture-release.txt"
RESUME_REJECT = "fixture-resume-reject.txt"
RUNNING = frozenset({"running"})
STOPPING = frozenset({"stopping"})


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _start(run_daemon, runs_env: LocalRunsEnv, **kwargs: object) -> RunDaemon:
    daemon: RunDaemon = run_daemon(runs_env.local_root, runs_env.config_path, **kwargs)
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


def _gated(
    run_daemon, runs_env: LocalRunsEnv, tmp_path: Path, fault: str
) -> tuple[RunDaemon, Path, Path]:
    observer = tmp_path / f"{fault}.jsonl"
    release = tmp_path / f"release-{fault}"
    daemon = _start(
        run_daemon, runs_env, launcher=_fault_launcher(fault, observer, release)
    )
    return daemon, observer, release


def _crash(daemon: RunDaemon) -> None:
    """SIGKILL one daemon by its exact PID."""
    assert daemon.proc.poll() is None, daemon.output()
    os.kill(daemon.proc.pid, signal.SIGKILL)
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)


def _seed_gate(runs_env: LocalRunsEnv) -> None:
    """Every turn of a run made from here on waits for its release file."""
    (runs_env.scratch_repo / GATE_MARKER).write_text("gate\n", encoding="utf-8")
    for args in (("add", GATE_MARKER), ("commit", "--quiet", "-m", "Seed gate")):
        _run_git(runs_env.scratch_repo, *args, ceiling=runs_env.local_root)


def _worktree(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return runs_env.state_dir / "runs" / run_id / "worktree"


def _release_turn(runs_env: LocalRunsEnv, run_id: str) -> None:
    (_worktree(runs_env, run_id) / GATE_RELEASE).write_text("go\n", encoding="utf-8")


def _gated_run(runs_env: LocalRunsEnv) -> str:
    """A run whose first turn is running and held by the fixture's gate."""
    run_id = _start_background_run(runs_env, P1)
    _wait_for_run_state(runs_env, run_id, RUNNING)
    return run_id


def _message(
    runs_env: LocalRunsEnv, run_id: str, prompt: str
) -> subprocess.CompletedProcess[str]:
    return _resume(runs_env, run_id, prompt, action="message")


def _queue(runs_env: LocalRunsEnv, run_id: str, prompt: str, seq: int) -> None:
    """Queue one follow-up turn, and check the reply names it."""
    queued = _message(runs_env, run_id, prompt)
    assert queued.returncode == 0, _cli_output(queued)
    payload = json.loads(queued.stdout)
    assert payload["run_id"] == run_id, payload
    assert payload["turn"] == {"seq": seq, "state": "queued", "delivery": "queue"}, (
        payload
    )


def _turn_states(shown: dict[str, object]) -> list[tuple[object, object, object]]:
    turns = shown["turns"]
    assert isinstance(turns, list), shown
    return [(turn["seq"], turn["state"], turn["reason"]) for turn in turns]


def _finished(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """The one `run.finished` of a run that settled once."""
    [finished] = [
        event for event in _events(runs_env, run_id) if event["type"] == "run.finished"
    ]
    payload: dict[str, object] = finished["payload"]
    return payload


def _settled(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    return _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)


def _stop_in_background(runs_env: LocalRunsEnv, run_id: str) -> subprocess.Popen[str]:
    """Start a stop, which waits for the settle. The caller proves the stop
    committed from the rows it wrote, not from the `stopping` state: a run the
    driver fails straight after that commit has left the state before a poll
    of `show` can read it."""
    return _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))


def _spawn_stop(runs_env: LocalRunsEnv, run_id: str) -> subprocess.Popen[str]:
    """Start a stop and wait for its commit. Only for a run that stays
    `stopping` until the test releases it; otherwise use
    `_stop_in_background`."""
    proc = _stop_in_background(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, STOPPING)
    return proc


def _tree(runs_env: LocalRunsEnv, run_id: str, ref: str) -> str:
    return _snapshot_ref(runs_env, run_id, f"{ref}^{{tree}}")


def test_gate_holds_the_turn_until_release(runs_env: LocalRunsEnv, run_daemon) -> None:
    """The fixture's gate mode: a turn waits, with its partial edit made,
    until its release file exists, and then completes as usual."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)
    time.sleep(0.5)
    assert _shown(runs_env, run_id)["state"] == "running"

    _release_turn(runs_env, run_id)
    done = _settled(runs_env, run_id)
    assert (done["state"], done["snapshot_status"]) == ("completed", "verified"), done
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    files = _git_store(
        runs_env, snapshots_git, "ls-tree", "--name-only", "refs/romper/latest"
    ).split()
    assert {"fixture-partial.txt", "fixture-output.txt", GATE_RELEASE} <= set(files)


def test_message_queues_a_turn_behind_the_running_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A message to a running run queues a turn. Once the running turn
    settles, the run goes back to starting and its driver launches the queued
    turn in a new worker process that resumes the same thread."""
    _seed_gate(runs_env)
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_between_turns")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    assert _shown(runs_env, run_id)["state"] == "running"

    _release_turn(runs_env, run_id)
    _wait_for_observer_line(observer, {"fault": "hold_between_turns", "run_id": run_id})
    between = _shown(runs_env, run_id)
    assert between["state"] == "starting", between
    assert _turn_states(between) == [(1, "completed", None), (2, "queued", None)]
    release.write_text("go\n", encoding="utf-8")

    done = _settled(runs_env, run_id)
    assert (done["state"], done["resumable"]) == ("completed", True), done
    shown = _shown(runs_env, run_id)
    assert [
        (turn["seq"], turn["state"], turn["delivery"]) for turn in shown["turns"]
    ] == [(1, "completed", "initial"), (2, "completed", "queue")], shown
    turns = _fixture_turns(runs_env, run_id)
    assert [turn["opened_by"] for turn in turns] == ["start", "resume"], turns
    assert turns[0]["thread_id"] == turns[1]["thread_id"], turns
    assert turns[0]["pid"] != turns[1]["pid"], turns
    assert turns[1]["input_sha256"] == digest_text(P2)["sha256"], turns
    first = _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/1")
    second = _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/2")
    assert _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/2^") == first
    assert _snapshot_ref(runs_env, run_id, "refs/romper/latest") == second
    finished = _finished(runs_env, run_id)
    assert (finished["status"], finished["turn_seq"]) == ("completed", 2), finished
    assert finished["cancelled_turns"] == [], finished
    assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None, None]


def test_stop_cancels_queued_turns(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A stop of a running run cancels the turns queued behind it in its own
    transaction, and no worker is launched for them."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _queue(runs_env, run_id, P3, 3)

    stopped = runs_env.run_cli(*_run_id_args(runs_env, "stop", run_id))
    assert stopped.returncode == 0, _cli_output(stopped)
    assert json.loads(stopped.stdout)["state"] == "stopped", stopped.stdout
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "stopped", "run_stopped"),
        (2, "stopped", "run_stopped"),
        (3, "stopped", "run_stopped"),
    ]
    assert len(_fixture_turns(runs_env, run_id)) == 1
    assert _finished(runs_env, run_id)["cancelled_turns"] == [2, 3]
    assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None] * 3


@pytest.mark.parametrize("when", ("running", "starting", "restart"))
def test_run_finished_lists_turns_the_stop_cancelled(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, when: str
) -> None:
    """The stop's own transaction cancels the queued turns, so the settle's
    W3 finds none left. `run.finished` still lists every one of them: in a
    running run, in a starting run whose launching turn the stop keeps, and
    in a stopping run a restarted daemon settles."""
    _seed_gate(runs_env)
    if when == "running":
        _start(run_daemon, runs_env)
        run_id = _gated_run(runs_env)
        _queue(runs_env, run_id, P2, 2)
        _queue(runs_env, run_id, P3, 3)
        stopped = runs_env.run_cli(*_run_id_args(runs_env, "stop", run_id))
        assert stopped.returncode == 0, _cli_output(stopped)
        expected = (1, [2, 3])
    elif when == "starting":
        _, observer, release = _gated(
            run_daemon, runs_env, tmp_path, "hold_between_turns"
        )
        run_id = _gated_run(runs_env)
        for seq, prompt in ((2, P2), (3, P3), (4, P4)):
            _queue(runs_env, run_id, prompt, seq)
        _release_turn(runs_env, run_id)
        _wait_for_observer_line(
            observer, {"fault": "hold_between_turns", "run_id": run_id}
        )
        stop = _spawn_stop(runs_env, run_id)
        try:
            # The launching turn stays for the driver; only the turns behind
            # it are cancelled by the stop.
            assert _turn_states(_shown(runs_env, run_id))[1:] == [
                (2, "queued", None),
                (3, "stopped", "run_stopped"),
                (4, "stopped", "run_stopped"),
            ]
            release.write_text("go\n", encoding="utf-8")
            stopped = _finish_cli(stop)
        finally:
            _end_cli_if_running(stop)
        assert stopped.returncode == 0, _cli_output(stopped)
        expected = (2, [3, 4])
    else:
        daemon, observer, _ = _gated(run_daemon, runs_env, tmp_path, "ignore_stop")
        run_id = _gated_run(runs_env)
        _queue(runs_env, run_id, P2, 2)
        _queue(runs_env, run_id, P3, 3)
        stop = _spawn_stop(runs_env, run_id)
        try:
            _crash(daemon)
            lost = _finish_cli(stop)
        finally:
            _end_cli_if_running(stop)
        # The stop committed; its daemon died before the settle it waited for.
        assert lost.returncode == 1, _cli_output(lost)
        assert json.loads(lost.stdout)["error"] == "worker_unavailable", lost.stdout
        _start(run_daemon, runs_env)
        expected = (1, [2, 3])

    assert _settled(runs_env, run_id)["state"] == "stopped"
    finished = _finished(runs_env, run_id)
    assert (finished["turn_seq"], finished["cancelled_turns"]) == expected, finished


def test_stop_before_the_next_turn_launches(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits after a turn settled and before the driver read
    the run for the next launch: no worker starts, and the launching turn
    settles stopped with a snapshot of the checkout as it is."""
    _seed_gate(runs_env)
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_between_turns")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _release_turn(runs_env, run_id)
    _wait_for_observer_line(observer, {"fault": "hold_between_turns", "run_id": run_id})
    stop = _spawn_stop(runs_env, run_id)
    try:
        release.write_text("go\n", encoding="utf-8")
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 0, _cli_output(stopped)
    payload = json.loads(stopped.stdout)
    assert (payload["state"], payload["resumable"]) == ("stopped", True), payload

    shown = _shown(runs_env, run_id)
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "stopped", "run_stopped"),
    ]
    assert shown["turns"][1]["started_at"] is None, shown
    assert len(_fixture_turns(runs_env, run_id)) == 1
    # The launching turn has its own ref, of the checkout turn 1 left.
    assert _tree(runs_env, run_id, "refs/romper/snapshots/2") == _tree(
        runs_env, run_id, "refs/romper/snapshots/1"
    )


def test_stop_after_the_prelaunch_read_lets_the_turn_start_then_stops_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits after the driver's last read and before the spawn:
    the worker starts, its turn starts while the run is stopping, and the
    driver then stops it and settles the run stopped with a verified
    snapshot."""
    _seed_gate(runs_env)
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_before_spawn")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _release_turn(runs_env, run_id)
    _wait_for_observer_line(
        observer, {"fault": "hold_before_spawn", "run_id": run_id, "turn_seq": 2}
    )
    # Turn 2 holds at the gate too, so the stop has a running turn to end.
    (_worktree(runs_env, run_id) / GATE_RELEASE).unlink()
    stop = _spawn_stop(runs_env, run_id)
    try:
        release.write_text("go\n", encoding="utf-8")
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 0, _cli_output(stopped)
    payload = json.loads(stopped.stdout)
    assert (payload["state"], payload["snapshot_status"]) == ("stopped", "verified")

    shown = _shown(runs_env, run_id)
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "stopped", "run_stopped"),
    ]
    assert shown["turns"][1]["started_at"] is not None, shown
    messages = [
        event["payload"]["turn_seq"]
        for event in _events(runs_env, run_id)
        if event["type"] == "message.user"
    ]
    assert messages == [1, 2], messages
    turns = _fixture_turns(runs_env, run_id)
    assert len(turns) == 2, turns
    assert _wait_worker_gone(int(turns[1]["pid"])) == []
    assert shown["turns"][1]["revision_sha"] == _snapshot_ref(
        runs_env, run_id, "refs/romper/snapshots/2"
    )


def test_restart_while_the_next_turn_launches_drains_it(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed while it launches a queued turn leaves that turn to
    the next daemon, which captures the checkout for it, settles it
    interrupted, and cancels the turn behind it."""
    _seed_gate(runs_env)
    daemon, observer, _ = _gated(run_daemon, runs_env, tmp_path, "hold_before_spawn")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _queue(runs_env, run_id, P3, 3)
    _release_turn(runs_env, run_id)
    _wait_for_observer_line(
        observer, {"fault": "hold_before_spawn", "run_id": run_id, "turn_seq": 2}
    )
    _crash(daemon)

    _start(run_daemon, runs_env)
    done = _settled(runs_env, run_id)
    assert (done["state"], done["resumable"]) == ("interrupted", True), done
    shown = _shown(runs_env, run_id)
    assert _turn_states(shown) == [
        (1, "completed", None),
        (2, "interrupted", "daemon_restart"),
        (3, "stopped", "daemon_restart"),
    ]
    turn_two = shown["turns"][1]
    assert turn_two["snapshot_status"] == "verified", turn_two
    assert turn_two["revision_sha"] == _snapshot_ref(
        runs_env, run_id, "refs/romper/snapshots/2"
    )
    assert len(_fixture_turns(runs_env, run_id)) == 1
    assert _finished(runs_env, run_id)["cancelled_turns"] == [3]


def test_restart_cancels_queued_turns(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A daemon killed while a turn runs leaves the run to the next daemon,
    which settles it interrupted and resumable and cancels every queued
    turn, listing them."""
    _seed_gate(runs_env)
    daemon = _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _queue(runs_env, run_id, P3, 3)
    _crash(daemon)

    _start(run_daemon, runs_env)
    done = _settled(runs_env, run_id)
    assert (done["state"], done["resumable"]) == ("interrupted", True), done
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "daemon_restart"),
        (2, "stopped", "daemon_restart"),
        (3, "stopped", "daemon_restart"),
    ]
    assert _finished(runs_env, run_id)["cancelled_turns"] == [2, 3]
    assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None] * 3


def test_restart_keeps_a_queued_run_and_cancels_its_follow_ups(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A queued run never started, so a restart claims its next turn again;
    the turns queued behind that one are cancelled."""
    served = _start(run_daemon, runs_env)
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])
    assert served.stop() == 0, served.output()

    daemon, observer, _ = _gated(run_daemon, runs_env, tmp_path, "hold_claims")
    resumed = _resume(runs_env, run_id, P2)
    assert resumed.returncode == 0, _cli_output(resumed)
    _wait_for_observer_line(observer, {"fault": "hold_claims", "run_id": run_id})
    _queue(runs_env, run_id, P3, 3)
    assert _run_row(runs_env, run_id)["state"] == "queued"
    _crash(daemon)

    _start(run_daemon, runs_env)
    done = _settled(runs_env, run_id)
    assert done["state"] == "completed", done
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "completed", None),
        (2, "completed", None),
        (3, "stopped", "daemon_restart"),
    ]
    assert [turn["turn"] for turn in _fixture_turns(runs_env, run_id)] == [1, 2]
    assert _finished_last(runs_env, run_id)["cancelled_turns"] == [3]


def _finished_last(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """The `run.finished` of a run's latest settle."""
    finished = [
        event for event in _events(runs_env, run_id) if event["type"] == "run.finished"
    ]
    payload: dict[str, object] = finished[-1]["payload"]
    return payload


def test_restart_before_the_check_of_a_fresh_run_cancels_its_follow_up(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A fresh run killed between its claim and its first checkout has no
    revision to keep: it fails with the restart's code, and the turn queued
    behind it is cancelled with that code and its text cleared."""
    daemon, observer, _ = _gated(run_daemon, runs_env, tmp_path, "hold_after_claim")
    run_id = _start_background_run(runs_env, P1)
    _wait_for_observer_line(observer, {"fault": "hold_after_claim", "run_id": run_id})
    _queue(runs_env, run_id, P2, 2)
    row = _run_row(runs_env, run_id)
    assert (row["state"], row["worktree_ready"]) == ("starting", 0), row
    _crash(daemon)

    _start(run_daemon, runs_env)
    done = _settled(runs_env, run_id)
    assert (done["state"], done["resumable"]) == ("failed", False), done
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "daemon_crashed"),
        (2, "stopped", "daemon_crashed"),
    ]
    assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None, None]
    assert _finished(runs_env, run_id)["cancelled_turns"] == [2]


def test_message_refuses_a_stopping_run(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stopping run takes no more turns."""
    _seed_gate(runs_env)
    _gated(run_daemon, runs_env, tmp_path, "ignore_stop")
    run_id = _gated_run(runs_env)
    stop = _spawn_stop(runs_env, run_id)
    try:
        refused = _message(runs_env, run_id, P2)
        assert refused.returncode == 1, _cli_output(refused)
        assert json.loads(refused.stdout)["error"] == "run_stopping", refused.stdout
        assert [row["seq"] for row in _turn_rows(runs_env, run_id)] == [1]
        _release_turn(runs_env, run_id)
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 0, _cli_output(stopped)


def test_message_refuses_without_a_daemon(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A turn queued behind a run no daemon drives would never run, so the
    message is refused and nothing is written."""
    _seed_gate(runs_env)
    daemon = _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    _crash(daemon)
    before = _run_row(runs_env, run_id)

    refused = _message(runs_env, run_id, P2)
    assert refused.returncode == 1, _cli_output(refused)
    assert json.loads(refused.stdout)["error"] == "daemon_unavailable", refused.stdout
    assert [row["seq"] for row in _turn_rows(runs_env, run_id)] == [1]
    assert _run_row(runs_env, run_id) == before


def test_fault_after_queue_commit_still_runs_the_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A message killed right after its turn committed still gets its turn:
    the daemon, not the command, runs it."""
    _seed_gate(runs_env)
    _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    observer = tmp_path / "kill-after-queue.jsonl"
    killed = subprocess.run(
        [
            *_fault_launcher("kill_after_queue_commit", observer),
            "run",
            "message",
            run_id,
            "--prompt",
            P2,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL, _cli_output(killed)
    _wait_for_observer_line(observer, {"fault": "kill_after_queue_commit"})

    _release_turn(runs_env, run_id)
    done = _settled(runs_env, run_id)
    assert done["state"] == "completed", done
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "completed", None),
        (2, "completed", None),
    ]
    turns = _fixture_turns(runs_env, run_id)
    assert turns[1]["input_sha256"] == digest_text(P2)["sha256"], turns


def test_start_failure_during_stop_settles_failed(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A launch that fails after a stop committed ranks above the stop: the
    launching turn and the run fail with the launch's code, and the stop
    reports that code."""
    _seed_gate(runs_env)
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_before_spawn")
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    _queue(runs_env, run_id, P3, 3)
    _release_turn(runs_env, run_id)
    _wait_for_observer_line(
        observer, {"fault": "hold_before_spawn", "run_id": run_id, "turn_seq": 2}
    )
    # The next worker's thread/resume is refused: a failure the driver
    # detects during the launch.
    (_worktree(runs_env, run_id) / RESUME_REJECT).write_text("1\n", encoding="utf-8")
    stop = _spawn_stop(runs_env, run_id)
    try:
        release.write_text("go\n", encoding="utf-8")
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 1, _cli_output(stopped)
    assert json.loads(stopped.stdout)["error"] == "thread_missing", stopped.stdout

    done = _settled(runs_env, run_id)
    assert done["state"] == "failed", done
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "completed", None),
        (2, "failed", "thread_missing"),
        (3, "stopped", "run_stopped"),
    ]
    finished = _finished(runs_env, run_id)
    assert (finished["reason"], finished["cancelled_turns"]) == (
        "thread_missing",
        [3],
    ), finished
    assert _missing_ref(runs_env, run_id, "refs/romper/snapshots/3")
