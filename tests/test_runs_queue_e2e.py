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
    _fault_launcher,
    _git_store,
    _run_git,
    _run_id_args,
    _spawn_cli,
    _start_background_run,
    _wait_for_run_state,
)
from test_runs_resume_e2e import (
    P1,
    _events,
    _resume,
    _shown,
    _snapshot_ref,
)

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


def _spawn_stop(runs_env: LocalRunsEnv, run_id: str) -> subprocess.Popen[str]:
    """Start a stop, which waits for the settle, and wait for its commit."""
    proc = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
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
