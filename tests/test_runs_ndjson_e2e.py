"""Run a configured NDJSON worker through the CLI and daemon."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    CLI_TIMEOUT_SECONDS,
    LocalRunsEnv,
    _cli_payload,
    _create_args,
    _git_store,
    _read_table_rows,
    _run_id_args,
    _wait_for_observer_line,
    _wait_for_run_state,
)
from test_runs_egress_e2e import _add_egress_config
from test_runs_interrupt_e2e import _interrupt, _interrupted, _with_turn_timeout
from test_runs_queue_e2e import (
    _gated,
    _queue,
    _release_turn,
    _settled,
    _start,
    _worktree,
)
from test_runs_resume_e2e import _events, _resume, _run_row, _shown, _snapshot_ref
from test_runs_sandbox_e2e import _add_sandbox_config
from test_runs_steer_e2e import _steer, _steer_rows

from romper.runs import MAX_PROMPT_BYTES, RunError
from romper.runs.adapters import ADAPTERS
from romper.runs.adapters.base import Interrupt, NdjsonInput, Transport
from romper.runs.adapters.ndjson import NdjsonSession
from romper.runs.transitions import Control, TurnOutcome

pytest_plugins = ["test_runs_core_e2e", "test_runs_egress_e2e"]

ONESHOT = Path(__file__).parent / "fixtures" / "runs" / "ndjson_oneshot_fixture.py"
SESSION = "ndjson-session-42"


def _configure(
    env: LocalRunsEnv,
    fixture: Path = ONESHOT,
    *,
    mode: int = 0o700,
    relative: bool = False,
    mismatch: bool = False,
    agent: str = "fixture-cli",
    worker: str = "cli",
) -> None:
    command = env.local_root / "ndjson-worker"
    content = fixture.read_bytes()
    command.write_bytes(content)
    command.chmod(mode)
    digest = hashlib.sha256(b"wrong executable" if mismatch else content).hexdigest()
    executable = "./ndjson-worker" if relative else str(command)
    with env.config_path.open("a", encoding="utf-8") as stream:
        stream.write(
            f"\n[runs.agents.{agent}]\n"
            f"worker = {json.dumps(worker)}\n"
            f"command = {json.dumps([executable, '{prompt_file}', '{session}'])}\n"
            f"binary_sha256 = {json.dumps(digest)}\n"
        )


@pytest.fixture
def oneshot_env(unserved_runs_env, sandbox_binary, run_daemon):
    env = unserved_runs_env
    _add_sandbox_config(env, sandbox_binary)
    _configure(env)
    _start(run_daemon, env)
    return env


def _create(env, prompt, *options, agent="fixture-cli"):
    result, payload = _cli_payload(
        env, _create_args(env, prompt, "--agent", agent, *options)
    )
    assert result.returncode == 0, payload
    return payload["run_id"]


def _fixture_log(env, run_id, name="ndjson-turns.jsonl"):
    path = _worktree(env, run_id) / name
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_oneshot_adapter_completes_a_turn_with_a_verified_snapshot(oneshot_env):
    run_id = _create(oneshot_env, "first", "--wait")
    assert _settled(oneshot_env, run_id)["state"] == "completed"
    root = oneshot_env.state_dir / "runs" / run_id / "snapshots.git"
    revision = _snapshot_ref(oneshot_env, run_id, "refs/romper/snapshots/1")
    assert _git_store(oneshot_env, root, "show", f"{revision}:answer.txt") == (
        "NDJSON snapshot\n"
    )
    assert _run_row(oneshot_env, run_id)["revision_sha"] == revision
    assert any(
        event["type"] == "message.assistant" for event in _events(oneshot_env, run_id)
    )


def test_prompt_never_appears_in_the_worker_command_line(oneshot_env):
    prompt = "SYNTHETIC-ARGV-PROMPT-FILE-MARKER"
    run_id = _create(oneshot_env, prompt, "--wait")
    [record] = _fixture_log(oneshot_env, run_id)
    assert record["prompt_locations"] == [False, False, True]


@pytest.mark.parametrize("prompt", ["first", "late session"])
def test_oneshot_resume_passes_the_stored_session_key(oneshot_env, prompt):
    run_id = _create(oneshot_env, prompt, "--wait")
    assert _run_row(oneshot_env, run_id)["adapter_thread_id"] == SESSION
    resumed = _resume(oneshot_env, run_id, "second", "--wait")
    assert resumed.returncode == 0, resumed.stdout
    first, second = _fixture_log(oneshot_env, run_id)
    assert (first["session_arg"], second["session_arg"]) == ("", SESSION)
    assert second["prompt_sha256"] == hashlib.sha256(b"second").hexdigest()


def test_oneshot_resume_refuses_a_different_session_id(oneshot_env):
    run_id = _create(oneshot_env, "first", "--wait")
    resumed = _resume(oneshot_env, run_id, "different session", "--wait")
    assert resumed.returncode == 1, resumed.stdout
    assert (
        _settled(oneshot_env, run_id)["turns"][-1]["reason"] == "worker_protocol_error"
    )
    assert _run_row(oneshot_env, run_id)["adapter_thread_id"] == SESSION


def test_oneshot_queue_runs_a_second_turn_in_a_new_process(oneshot_env):
    run_id = _create(oneshot_env, "hold")
    _wait_for_run_state(oneshot_env, run_id, frozenset({"running", "failed"}))
    code, refused = _steer(oneshot_env, run_id, "steer unsupported")
    assert (code, refused["error"]) == (1, "steer_unsupported")
    assert _steer_rows(oneshot_env, run_id) == []
    _queue(oneshot_env, run_id, "second", seq=2)
    _release_turn(oneshot_env, run_id)
    assert _settled(oneshot_env, run_id)["state"] == "completed"
    first, second = _fixture_log(oneshot_env, run_id)
    assert first["process"] != second["process"]
    assert second["session_arg"] == SESSION


def _refused(env, error, reason):
    result, payload = _cli_payload(
        env, _create_args(env, "first", "--agent", "fixture-cli")
    )
    assert result.returncode == 1, payload
    assert payload["error"] == error, payload
    assert reason in payload["message"], payload
    db = env.state_dir / "runs.sqlite3"
    for table in ("runs", "turns", "events"):
        assert not db.exists() or _read_table_rows(db, table) == []


def test_generic_cli_refuses_a_relative_command(unserved_runs_env):
    _configure(unserved_runs_env, relative=True)
    _refused(unserved_runs_env, "invalid_config", "absolute")


@pytest.mark.parametrize("worker", ["cli", "acp"])
def test_a_generic_worker_row_with_no_command_is_refused(unserved_runs_env, worker):
    """A generic row runs whatever command it names, so a row naming that
    worker and no command has nothing to run and is refused where it is
    written.

    An agent's own key is a different thing: `cli` and `acp` are two of the
    registry's own rows, and naming one with no table runs the bundled
    fixture, as naming any other built-in with no table does (decision 27).
    """
    with unserved_runs_env.config_path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[runs.agents.{worker}]\nworker = {json.dumps(worker)}\n")
    _refused(unserved_runs_env, "invalid_config", "command must be an argv array")


@pytest.mark.parametrize("mode", [0o720, 0o702], ids=["group", "other"])
def test_generic_cli_refuses_a_group_writable_command(unserved_runs_env, mode):
    _configure(unserved_runs_env, mode=mode)
    _refused(unserved_runs_env, "agent_not_ready", "binary_mismatch")


def test_generic_cli_refuses_a_digest_mismatch(unserved_runs_env):
    _configure(unserved_runs_env, mismatch=True)
    _refused(unserved_runs_env, "agent_not_ready", "binary_mismatch")


@pytest.mark.parametrize(
    ("ended_by", "ending"),
    [
        ("a stop", ("stopped", "run_stopped")),
        ("the turn timeout", ("failed", "worker_timeout")),
    ],
)
def test_a_worker_that_never_answers_ends_its_launch_and_keeps_its_work(
    unserved_runs_env, sandbox_binary, run_daemon, tmp_path, ended_by, ending
):
    """A turn its worker never took ends as a launch does. It settled as a
    turn the store did not know, so the run failed with `store_unavailable`
    and lost the checkout (3E-V-4). A stop that ended the wait is a stop and
    no timeout, so the run settles stopped, as one stopped before its worker
    was spawned does (3E-Y-1)."""
    env = unserved_runs_env
    _add_sandbox_config(env, sandbox_binary)
    _configure(env)
    if ended_by == "a stop":
        _start(run_daemon, env)
    else:
        _with_turn_timeout(env, 3)
        _gated(run_daemon, env, tmp_path, "minute_scale")
    run_id = _create(env, "silent")
    made = _worktree(env, run_id) / "silent.txt"
    deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
    while not made.exists():
        assert time.monotonic() < deadline, _shown(env, run_id)
        time.sleep(0.05)
    if ended_by == "a stop":
        stop, _ = _cli_payload(env, _run_id_args(env, "stop", run_id))
        assert stop.returncode == 0, stop.stdout + stop.stderr

    settled = _settled(env, run_id)

    assert (settled["state"], settled["turns"][0]["reason"]) == ending, settled
    assert (settled["snapshot_status"], settled["resumable"]) == ("verified", True)
    root = env.state_dir / "runs" / run_id / "snapshots.git"
    assert _git_store(env, root, "show", "refs/romper/latest:silent.txt") == "SILENT\n"


def test_unparsable_frame_fails_the_turn_with_worker_protocol_error(oneshot_env):
    run_id = _create(oneshot_env, "malformed")
    settled = _settled(oneshot_env, run_id)
    assert settled["state"] == "failed"
    assert settled["turns"][0]["reason"] == "worker_protocol_error"


BIDI = ONESHOT.with_name("ndjson_bidi_fixture.py")
CRASH_STEER = "E5-CRASH-STEER"


def _bidi_command(observer: Path | None = None) -> list[str]:
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "--bidi-cli",
        "-" if observer is None else str(observer),
    ]


class BidiEnv(LocalRunsEnv):
    def run_cli(self, *args, timeout=CLI_TIMEOUT_SECONDS):
        return subprocess.run(
            [*_bidi_command(), *args],
            cwd=self.local_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )


@pytest.fixture
def bidi_env(unserved_runs_env, sandbox_binary):
    env = BidiEnv(**vars(unserved_runs_env))
    _add_sandbox_config(env, sandbox_binary)
    _configure(env, BIDI)
    return env


def _running_bidi(env, prompt="hold"):
    run_id = _create(env, prompt)
    state = _wait_for_run_state(env, run_id, frozenset({"running", "failed"}))
    assert state["state"] == "running", state
    return run_id


def test_stdin_steer_reaches_a_running_turn(bidi_env, run_daemon):
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env)
    code, reply = _steer(bidi_env, run_id, "steer to fixture")
    assert (code, reply["steer"]["state"]) == (0, "delivered"), reply
    expected = {"sha256": hashlib.sha256(b"steer to fixture").hexdigest()}
    _wait_for_observer_line(
        _worktree(bidi_env, run_id) / "ndjson-stdin.jsonl", expected
    )
    _wait_for_run_state(bidi_env, run_id, frozenset({"running"}))
    _release_turn(bidi_env, run_id)
    assert _settled(bidi_env, run_id)["state"] == "completed"
    assert _fixture_log(bidi_env, run_id, "ndjson-stdin.jsonl") == [
        {"sha256": hashlib.sha256(value).hexdigest()}
        for value in (b"hold", b"steer to fixture")
    ]
    assert any(
        event["type"] == "message.user" and event["payload"]["delivery"] == "steer"
        for event in _events(bidi_env, run_id)
    )


def test_a_steer_answered_as_a_second_turn_is_waited_for(bidi_env, run_daemon):
    """Claude Code ends the turn it is in and opens another for a message that
    reached it late. The first result started a two second wait for the worker
    to exit, so an answer that took longer failed the run (3E-DD-5)."""
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env)
    code, reply = _steer(bidi_env, run_id, "second turn")
    assert (code, reply["steer"]["state"]) == (0, "delivered"), reply

    settled = _settled(bidi_env, run_id)

    assert settled["state"] == "completed", settled
    assert [
        event["payload"]["text"]
        for event in _events(bidi_env, run_id)
        if event["type"] == "message.assistant"
    ] == ["steer received", "second answer"]


def test_a_second_turn_that_ends_with_no_result_fails(bidi_env, run_daemon):
    """The result before it was the first turn's. A worker that goes away in the
    middle of the second one has not answered the steer (3E-EE-1)."""
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env)
    code, reply = _steer(bidi_env, run_id, "second turn, no result")
    assert (code, reply["steer"]["state"]) == (0, "delivered"), reply

    settled = _settled(bidi_env, run_id)

    assert (settled["state"], settled["turns"][0]["reason"]) == (
        "failed",
        "worker_failed",
    ), settled


def test_a_steer_during_the_second_turn_is_refused_and_costs_nothing(
    bidi_env, run_daemon
):
    """The worker's input closed with its first result, so nothing more can be
    sent to it, and trying must not end the answer it is giving (3E-EE-1)."""
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env)
    assert _steer(bidi_env, run_id, "second turn")[0] == 0
    code, reply = _steer(bidi_env, run_id, "too late")
    assert (code, reply["error"]) == (1, "steer_rejected"), reply
    assert _settled(bidi_env, run_id)["state"] == "completed"


def test_a_long_steer_is_written_whole_after_the_first_result(bidi_env, run_daemon):
    """A steer longer than a pipe holds was cut off when the worker's result
    arrived while romper was still writing it (3E-FF-1), and a worker slow to
    read the rest was given two seconds to exit (3E-HH-1)."""
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env, "finish before reading")
    steer = "x" * MAX_PROMPT_BYTES
    code, reply = _steer(bidi_env, run_id, steer)
    assert (code, reply["steer"]["state"]) == (0, "delivered"), reply

    assert _settled(bidi_env, run_id)["state"] == "completed"
    assert _fixture_log(bidi_env, run_id, "ndjson-stdin.jsonl")[1:] == [
        {"sha256": hashlib.sha256(steer.encode()).hexdigest()}
    ]


def _direct_turn(
    script: str,
    prompt: str,
    steers: list[str],
    written: list[int],
    transport: Transport = Transport.NDJSON_BIDI,
    check_egress: Callable[[], None] | None = None,
):
    """One turn of a worker with no sandbox around it, whose parent would keep
    the worker's input open. A steer waits for the first frame."""
    worker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import json, os, subprocess, sys, time\n"
            "def emit(**frame): print(json.dumps(frame), flush=True)\n" + script,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    spec = replace(
        ADAPTERS["cli"],
        transport=transport,
        ndjson=replace(
            ADAPTERS["cli"].ndjson,
            input=NdjsonInput(template='{"type":"user"}', text="/text"),
        ),
    )
    interrupt_read, interrupt_write = os.pipe()
    session = NdjsonSession(worker, spec, None, False, interrupt_write)
    started: list[bool] = []
    try:
        return session.run_turn(
            prompt=prompt,
            on_event=lambda kind, payload: None,
            on_started=lambda: started.append(True),
            on_thread_id=lambda thread: None,
            on_request=lambda request: None,
            on_usage=lambda usage: None,
            read_control=lambda: (Control.RUN, 1 if started and steers else None),
            check_egress=check_egress,
            should_abandon=None,
            claim_steer=lambda seq: steers.pop(),
            on_steer=lambda seq, reply: written.append(seq),
            interrupt=Interrupt.SIGINT,
            idle_timeout=None,
            turn_timeout=30,
        )
    finally:
        session.close()
        os.close(interrupt_read)


def test_a_worker_that_closed_its_input_settles_its_own_turn():
    """A steer written as the worker finished met a closed pipe and failed a
    turn the worker had completed (3E-FF-2)."""
    steers, written = ["too late"], []
    outcome = _direct_turn(
        "sys.stdin.readline()\n"
        "os.close(0)\n"
        "emit(type='session', id='one')\n"
        "time.sleep(1)\n"
        "emit(type='done', outcome='completed')\n",
        "go",
        steers,
        written,
    )
    assert (outcome, steers, written) == (TurnOutcome.COMPLETED, [], [])


@pytest.mark.parametrize(
    "leave_input",
    [
        "os.close(0)",
        # A child keeps the pipe whole, so no write to it ever fails.
        "subprocess.Popen(['/usr/bin/sleep', '20'], stdout=subprocess.DEVNULL)",
    ],
    ids=["closed", "held"],
)
def test_a_worker_that_never_took_its_prompt_completes_nothing(leave_input):
    """A worker that reported success with its prompt still in romper's hands
    settled as completed (3E-HH-2)."""
    with pytest.raises(RunError) as failure:
        _direct_turn(
            f"{leave_input}\n"
            "emit(type='session', id='one')\n"
            "emit(type='done', outcome='completed')\n",
            "x" * MAX_PROMPT_BYTES,
            [],
            [],
        )
    assert failure.value.code == "worker_failed"


def test_a_one_shot_worker_that_names_its_session_last_has_completed():
    """Nothing can be sent to a one-shot worker, so a session frame after its
    result opens no turn. It took the result back, and the run failed
    (3E-JJ-1)."""
    outcome = _direct_turn(
        "emit(type='session', id='one')\n"
        "emit(type='done', outcome='completed')\n"
        "emit(type='session', id='one')\n",
        "go",
        [],
        [],
        Transport.NDJSON_ONESHOT,
    )
    assert outcome is TurnOutcome.COMPLETED


@pytest.mark.parametrize(
    "ending",
    [
        "time.sleep(1.5)\n",
        "time.sleep(1.5); emit(type='message', text='bye')\n",
        (
            "time.sleep(1.5)\n"
            "emit(type='session', id='one')\n"
            "emit(type='done', outcome='completed')\n"
            "time.sleep(3)\n"
        ),
    ],
    ids=["exits", "speaks", "answers"],
)
def test_what_a_worker_did_during_a_slow_check_counts(ending):
    """The firewall is read while a worker runs, and nothing else is read
    meanwhile. A reading of three seconds used up the two a finished worker
    has to exit, and its completed turn failed (3E-KK-1)."""
    began = time.monotonic()
    waits: list[float] = []

    def check_egress() -> None:
        if time.monotonic() - began > 1.5:
            # Every later check outlasts the pause between two polls.
            waits.append(0.3 if waits else 3.0)
            time.sleep(waits[-1])

    outcome = _direct_turn(
        "sys.stdin.readline()\n"
        "emit(type='session', id='one')\n"
        "time.sleep(1)\n"
        "emit(type='done', outcome='completed')\n" + ending,
        "go",
        [],
        [],
        check_egress=check_egress,
    )
    assert (outcome, waits[0]) == (TurnOutcome.COMPLETED, 3.0)


def test_slow_checks_give_a_worker_that_stays_no_more_time():
    """The time of each check was added to the wait, so checks that were always
    slow let a finished worker hold its slot (3E-LL-1)."""
    with pytest.raises(RunError) as failure:
        _direct_turn(
            "sys.stdin.readline()\n"
            "emit(type='session', id='one')\n"
            "emit(type='done', outcome='completed')\n"
            "time.sleep(9)\n",
            "go",
            [],
            [],
            check_egress=lambda: time.sleep(1),
        )
    assert failure.value.code == "worker_timeout"


@pytest.mark.parametrize(
    "repeat",
    [
        "emit(type='done', outcome='completed'); time.sleep(0.5)",
        # More than one read takes, so whole lines always wait for the reader.
        "sys.stdout.write((json.dumps(done) + '\\n') * 5000)",
    ],
    ids=["paused", "flood"],
)
def test_a_worker_that_only_repeats_its_result_is_not_waited_for(repeat):
    """Every result began the wait for the worker's exit again, so one that
    kept sending them held its slot until the turn's own limit (3E-II-1). A
    worker that sent them without a pause still did (3E-MM-1)."""
    with pytest.raises(RunError) as failure:
        _direct_turn(
            "sys.stdin.readline()\n"
            "emit(type='session', id='one')\n"
            "done = {'type': 'done', 'outcome': 'completed'}\n"
            "end = time.monotonic() + 8\n"
            "while time.monotonic() < end:\n"
            f"    {repeat}\n",
            "go",
            [],
            [],
        )
    assert failure.value.code == "worker_timeout"


def test_steer_claimed_commits_before_the_frame_is_written(
    bidi_env, run_daemon, tmp_path
):
    observer = tmp_path / "claim.jsonl"
    daemon = _start(run_daemon, bidi_env, launcher=_bidi_command(observer))
    run_id = _running_bidi(bidi_env)
    code, reply = _steer(bidi_env, run_id, CRASH_STEER)
    assert (code, reply["error"]) == (1, "daemon_unavailable"), reply
    daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS)
    assert daemon.proc.returncode == -signal.SIGKILL
    assert observer.is_file()
    [sent] = _steer_rows(bidi_env, run_id)
    assert (sent["state"], sent["prompt"]) == ("sent", None), sent
    assert not observer.with_suffix(".write").exists()
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    assert _settled(bidi_env, run_id)["state"] == "interrupted"
    [rejected] = _steer_rows(bidi_env, run_id)
    assert (rejected["state"], rejected["reason"]) == ("rejected", "no_reply")
    assert _fixture_log(bidi_env, run_id, "ndjson-stdin.jsonl") == [
        {"sha256": hashlib.sha256(b"hold").hexdigest()}
    ]


def test_a_worker_that_stops_reading_stdin_fails_worker_unresponsive(
    bidi_env, run_daemon
):
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env, "deaf")
    before = time.monotonic()
    code, reply = _steer(bidi_env, run_id, "x" * MAX_PROMPT_BYTES)
    elapsed = time.monotonic() - before
    assert (code, reply["error"]) == (1, "steer_rejected"), reply
    settled = _settled(bidi_env, run_id)
    assert settled["turns"][0]["reason"] == "worker_unresponsive"
    assert 4.5 <= elapsed <= 12.0, elapsed


def test_a_turn_its_worker_reports_as_failed_settles_failed(bidi_env, run_daemon):
    """A worker may report a failed turn and exit with success. That turn had no
    failure code, so its settle raised and the checkout was lost (3E-W-2)."""
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _create(bidi_env, "report a failure")

    settled = _settled(bidi_env, run_id)

    assert (settled["state"], settled["turns"][0]["reason"]) == (
        "failed",
        "worker_failed",
    ), settled
    assert (settled["snapshot_status"], settled["resumable"]) == ("verified", True)
    root = bidi_env.state_dir / "runs" / run_id / "snapshots.git"
    assert (
        _git_store(bidi_env, root, "show", "refs/romper/latest:failed.txt")
        == "FAILED\n"
    )


def test_bidi_interrupt_uses_the_row_s_channel(
    unserved_runs_env, sandbox_binary, egress_binary, run_daemon
):
    bidi_env = BidiEnv(**vars(unserved_runs_env))
    _add_egress_config(bidi_env, sandbox_binary, egress_binary)
    _configure(bidi_env, BIDI)
    _start(run_daemon, bidi_env, launcher=_bidi_command())
    run_id = _running_bidi(bidi_env)
    code, interrupted = _interrupt(bidi_env, run_id)
    _interrupted(code, interrupted, "operator")
    assert _settled(bidi_env, run_id)["state"] == "interrupted"
    root = bidi_env.state_dir / "runs" / run_id / "snapshots.git"
    assert _git_store(
        bidi_env, root, "show", "refs/romper/latest:ndjson-sigint.txt"
    ) == ("SIGINT\n")
    assert _fixture_log(bidi_env, run_id, "ndjson-stdin.jsonl") == [
        {"sha256": hashlib.sha256(b"hold").hexdigest()}
    ]


def _bidi_cli(observer: str, argv: list[str]) -> int:
    from _runs_cli_fault_driver import _install_steer_claim_gate

    from romper.cli import main
    from romper.runs.adapters import ADAPTERS, Steer, Transport, stdio
    from romper.runs.adapters.base import NdjsonInput

    spec = ADAPTERS["cli"]
    ADAPTERS["cli"] = replace(
        spec,
        transport=Transport.NDJSON_BIDI,
        steer=Steer.STDIN,
        ndjson=replace(
            spec.ndjson,
            outcomes=(*spec.ndjson.outcomes, ("failed", "failed")),
            input=NdjsonInput(
                template='{"type":"user","message":{"role":"user"}}',
                text="/message/content",
            ),
        ),
    )
    if observer != "-":
        path = Path(observer)
        _install_steer_claim_gate(path, "kill_after_steer_claim", None)
        original = stdio.FrameWriter.send

        def note_steer(writer, data, *args, **kwargs):
            if CRASH_STEER.encode() in data:
                path.with_suffix(".write").touch()
            return original(writer, data, *args, **kwargs)

        stdio.FrameWriter.send = note_steer
    return main(argv)


if __name__ == "__main__":
    assert sys.argv[1] == "--bidi-cli"
    raise SystemExit(_bidi_cli(sys.argv[2], sys.argv[3:]))
