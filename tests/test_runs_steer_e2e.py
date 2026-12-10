"""`romper run steer` sends more input to the turn that is running.

The command stores a pending steer and waits. The run's driver claims it,
which clears its text, and only then writes `turn/steer` to the same worker
process; the worker's reply settles it delivered or rejected. A steer the
turn ends without answering is rejected when the turn settles.
"""

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _finish_cli,
    _spawn_cli,
    _start_background_run,
    _wait_for_observer_line,
)
from test_runs_queue_e2e import (
    _crash,
    _gated,
    _gated_run,
    _release_turn,
    _seed_gate,
    _settled,
    _spawn_stop,
    _start,
    _worktree,
)
from test_runs_resume_e2e import _completed_run, _events, _fixture_turns, _shown

import romper.runs
from romper.runs.audit import digest_text

pytest_plugins = ["test_runs_core_e2e"]

P1 = "SYNTHETIC-STEER-FIRST-PROMPT"
P2 = "SYNTHETIC-STEER-SECOND-PROMPT"
FIXTURE = Path(romper.runs.__file__).with_name("_codex_fixture.py")
GATE_MARKER = "fixture-gate.txt"
GATE_RELEASE = "fixture-release.txt"
STEERS_LOG = "fixture-steers.jsonl"
STEER_REJECT = "fixture-steer-reject.txt"
STEER_SILENT = "fixture-steer-silent.txt"
FRAME_TIMEOUT_SECONDS = 10.0


class _Fixture:
    """The fixture worker driven by hand over its stdin and stdout."""

    def __init__(self, worktree: Path, home: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(FIXTURE)],
            cwd=worktree,
            env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert self.proc.stdout is not None
        self._selector = selectors.DefaultSelector()
        self._selector.register(self.proc.stdout, selectors.EVENT_READ)
        self._buf = b""

    def send(self, frame: dict[str, object]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def read(self, timeout: float = FRAME_TIMEOUT_SECONDS) -> dict[str, object] | None:
        """The next frame, or None when none arrives in time."""
        assert self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._selector.select(remaining):
                return None
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                return None
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        frame: dict[str, object] = json.loads(line)
        return frame

    def until(self, match: dict[str, object]) -> dict[str, object]:
        """Read frames until one carries every field of `match`."""
        while True:
            frame = self.read()
            assert frame is not None, f"no frame matched {match}"
            if match.items() <= frame.items():
                return frame

    def close(self) -> int:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=FRAME_TIMEOUT_SECONDS)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self._selector.close()
            assert self.proc.stdout is not None
            self.proc.stdout.close()


def _request(req_id: int, method: str, params: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def _text(prompt: str) -> list[dict[str, object]]:
    return [{"type": "text", "text": f"sha256:{digest_text(prompt)['sha256']}"}]


@pytest.mark.parametrize("mode", ("answer", "reject", "silent"))
def test_fixture_answers_steers_of_a_gated_turn(tmp_path: Path, mode: str) -> None:
    """The fixture's steer modes: while a gated turn waits, each turn/steer is
    logged with its digest and the worker's pid, then answered with the turn
    id, refused as a turn mismatch, or left without a reply."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / GATE_MARKER).write_text("gate\n", encoding="utf-8")
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    if mode == "reject":
        (worktree / STEER_REJECT).write_text("1\n", encoding="utf-8")
    if mode == "silent":
        (worktree / STEER_SILENT).write_text("1\n", encoding="utf-8")
    fixture = _Fixture(worktree, home)
    try:
        fixture.send(_request(1, "initialize", {"clientInfo": {"name": "t"}}))
        fixture.until({"id": 1})
        fixture.send({"jsonrpc": "2.0", "method": "initialized"})
        fixture.send(_request(2, "thread/start", {}))
        thread = fixture.until({"id": 2})["result"]["thread"]["id"]
        fixture.send(
            _request(3, "turn/start", {"threadId": thread, "input": _text(P1)})
        )
        started = fixture.until({"method": "turn/started"})
        turn_id = started["params"]["turn"]["id"]
        fixture.until({"method": "item/completed"})

        fixture.send(
            _request(
                10,
                "turn/steer",
                {"threadId": thread, "expectedTurnId": turn_id, "input": _text(P2)},
            )
        )
        if mode == "silent":
            assert fixture.read(timeout=0.5) is None
        else:
            reply = fixture.until({"id": 10})
            if mode == "answer":
                assert reply["result"] == {"turnId": turn_id}, reply
            else:
                assert reply["error"]["code"] == -32600, reply
        [logged] = [
            json.loads(line)
            for line in (worktree / STEERS_LOG).read_text("utf-8").splitlines()
        ]
        assert logged == {
            "expected_turn_id": turn_id,
            "input_sha256": digest_text(P2)["sha256"],
            "pid": fixture.proc.pid,
        }, logged

        (worktree / GATE_RELEASE).write_text("go\n", encoding="utf-8")
        completed = fixture.until({"method": "turn/completed"})
        assert completed["params"]["turn"]["status"] == "completed", completed
        fixture.until({"id": 3})
    finally:
        returncode = fixture.close()
    assert returncode == 0


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemons."""
    return unserved_runs_env


def _steer_args(runs_env: LocalRunsEnv, run_id: str, prompt: str) -> list[str]:
    return [
        "run",
        "steer",
        run_id,
        "--prompt",
        prompt,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    ]


def _steer(runs_env: LocalRunsEnv, run_id: str, prompt: str) -> tuple[int, dict]:
    result = runs_env.run_cli(*_steer_args(runs_env, run_id, prompt))
    try:
        return result.returncode, json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(_cli_output(result)) from None


def _steer_rows(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    import sqlite3

    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM steers WHERE run_id = ? ORDER BY seq", (run_id,)
            )
        ]
    finally:
        conn.close()


def _logged_steers(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    path = _worktree(runs_env, run_id) / STEERS_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def _rejected(code: int, payload: dict, reason: str) -> None:
    assert code == 1, payload
    assert payload["error"] == "steer_rejected", payload
    assert payload["steer"]["reason"] == reason, payload


def test_steer_reaches_the_running_turn_in_the_same_process(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A steer goes to the worker that runs the turn, as `turn/steer` naming
    that turn; its reply delivers it, and the turn carries on to complete."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    code, payload = _steer(runs_env, run_id, P2)
    assert code == 0, payload
    assert payload["run_id"] == run_id, payload
    assert payload["steer"] == {"seq": 1, "state": "delivered", "reason": None}

    [logged] = _logged_steers(runs_env, run_id)
    [turn] = _fixture_turns(runs_env, run_id)
    assert logged["pid"] == turn["pid"], (logged, turn)
    assert logged["input_sha256"] == digest_text(P2)["sha256"], logged
    messages = [
        event["payload"]
        for event in _events(runs_env, run_id)
        if event["type"] == "message.user"
    ]
    assert messages[-1] == {
        "turn_seq": 1,
        "delivery": "steer",
        "prompt": digest_text(P2),
    }, messages
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["prompt"]) == ("delivered", None), row

    _release_turn(runs_env, run_id)
    assert _settled(runs_env, run_id)["state"] == "completed"
    [shown_turn] = _shown(runs_env, run_id)["turns"]
    assert shown_turn["steers"] == [{"seq": 1, "state": "delivered", "reason": None}], (
        shown_turn
    )


def test_steer_refuses_without_a_running_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A run with no running turn takes no steer: queued and starting runs
    answer `steer_unavailable`, a settled run `run_not_active`. Nothing is
    stored."""
    served = _start(run_daemon, runs_env)
    settled_run = str(_completed_run(runs_env, P1)["run_id"])
    code, payload = _steer(runs_env, settled_run, P2)
    assert (code, payload["error"]) == (1, "run_not_active"), payload
    assert served.stop() == 0, served.output()

    for fault, state in (("hold_claims", "queued"), ("hold_after_claim", "starting")):
        daemon, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
        run_id = _start_background_run(runs_env, P1)
        _wait_for_observer_line(observer, {"fault": fault, "run_id": run_id})
        assert _shown(runs_env, run_id)["state"] == state
        code, payload = _steer(runs_env, run_id, P2)
        assert (code, payload["error"]) == (1, "steer_unavailable"), (state, payload)
        assert _steer_rows(runs_env, run_id) == []
        release.write_text("go\n", encoding="utf-8")
        assert _settled(runs_env, run_id)["state"] == "completed"
        assert daemon.stop() == 0, daemon.output()
    assert _steer_rows(runs_env, settled_run) == []


def test_steer_refuses_without_a_daemon(runs_env: LocalRunsEnv, run_daemon) -> None:
    """No daemon would ever send a steer, so it is refused and not stored."""
    _seed_gate(runs_env)
    daemon = _start(run_daemon, runs_env)
    run_id = _gated_run(runs_env)
    _crash(daemon)

    code, payload = _steer(runs_env, run_id, P2)
    assert (code, payload["error"]) == (1, "daemon_unavailable"), payload
    assert _steer_rows(runs_env, run_id) == []


def test_steer_rejected_by_the_worker_is_reported(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that refuses the steer leaves it rejected, with the reason,
    and the turn runs on."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)
    (_worktree(runs_env, run_id) / STEER_REJECT).write_text("1\n", encoding="utf-8")

    code, payload = _steer(runs_env, run_id, P2)
    _rejected(code, payload, "worker_rejected")
    assert len(_logged_steers(runs_env, run_id)) == 1
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["reason"], row["prompt"]) == (
        "rejected",
        "worker_rejected",
        None,
    ), row
    _release_turn(runs_env, run_id)
    assert _settled(runs_env, run_id)["state"] == "completed"


def test_steer_accepted_during_drain_is_rejected_at_settle(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A steer stored after the worker finished its turn, while the driver
    captures the checkout, never reaches a worker: the settle rejects it
    `turn_ended` and clears its text."""
    _seed_gate(runs_env)
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_each_capture")
    run_id = _gated_run(runs_env)
    _release_turn(runs_env, run_id)
    _wait_for_observer_line(observer, {"fault": "hold_each_capture", "calls": 1})
    assert _shown(runs_env, run_id)["state"] == "running"

    steer = _spawn_cli(runs_env, _steer_args(runs_env, run_id, P2))
    try:
        deadline = time.monotonic() + FRAME_TIMEOUT_SECONDS
        while not _steer_rows(runs_env, run_id):
            assert time.monotonic() < deadline, "the steer was never stored"
            time.sleep(0.05)
        release.with_name(f"{release.name}.1").write_text("go\n", encoding="utf-8")
        result = _finish_cli(steer)
    finally:
        _end_cli_if_running(steer)
    _rejected(result.returncode, json.loads(result.stdout), "turn_ended")
    assert _settled(runs_env, run_id)["state"] == "completed"
    assert _logged_steers(runs_env, run_id) == []
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["prompt"]) == ("rejected", None), row


def test_steer_without_a_reply_is_rejected_no_reply(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A steer the worker never answers stays sent until its turn ends; the
    settle then rejects it `no_reply`."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)
    (_worktree(runs_env, run_id) / STEER_SILENT).write_text("1\n", encoding="utf-8")

    steer = _spawn_cli(runs_env, _steer_args(runs_env, run_id, P2))
    try:
        deadline = time.monotonic() + FRAME_TIMEOUT_SECONDS
        while not _logged_steers(runs_env, run_id):
            assert time.monotonic() < deadline, "the steer never reached the worker"
            time.sleep(0.05)
        assert _steer_rows(runs_env, run_id)[0]["state"] == "sent"
        _release_turn(runs_env, run_id)
        result = _finish_cli(steer)
    finally:
        _end_cli_if_running(steer)
    _rejected(result.returncode, json.loads(result.stdout), "no_reply")
    assert _settled(runs_env, run_id)["state"] == "completed"


def _spawn_steer(
    runs_env: LocalRunsEnv, run_id: str, observer: Path, fault: str
) -> subprocess.Popen[str]:
    """Start a steer and wait until the driver reaches the gate with it."""
    steer = _spawn_cli(runs_env, _steer_args(runs_env, run_id, P2))
    try:
        _wait_for_observer_line(observer, {"fault": fault})
    except BaseException:
        _end_cli_if_running(steer)
        raise
    return steer


def test_stop_before_the_claim_rejects_the_steer_unsent(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits after the driver read the pending steer and before
    it claimed it rejects the steer in the stop's own transaction: the claim
    then matches nothing, so nothing is sent and the text is gone."""
    _seed_gate(runs_env)
    fault = "hold_before_steer_claim"
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _gated_run(runs_env)
    steer = _spawn_steer(runs_env, run_id, observer, fault)
    stop = None
    try:
        stop = _spawn_stop(runs_env, run_id)
        release.write_text("go\n", encoding="utf-8")
        steered = _finish_cli(steer)
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(steer)
        _end_cli_if_running(stop)
    _rejected(steered.returncode, json.loads(steered.stdout), "run_stopped")
    assert stopped.returncode == 0, _cli_output(stopped)
    assert _logged_steers(runs_env, run_id) == []
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["reason"], row["prompt"]) == (
        "rejected",
        "run_stopped",
        None,
    ), row


def test_stop_after_the_claim_still_delivers_the_steer(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A stop that commits after the claim leaves the sent steer to its
    reply: the worker gets it, the steer is delivered, and the run then
    settles stopped."""
    _seed_gate(runs_env)
    fault = "hold_after_steer_claim"
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _gated_run(runs_env)
    steer = _spawn_steer(runs_env, run_id, observer, fault)
    stop = None
    try:
        assert _steer_rows(runs_env, run_id)[0]["state"] == "sent"
        stop = _spawn_stop(runs_env, run_id)
        release.write_text("go\n", encoding="utf-8")
        steered = _finish_cli(steer)
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(steer)
        _end_cli_if_running(stop)
    assert steered.returncode == 0, _cli_output(steered)
    assert json.loads(steered.stdout)["steer"]["state"] == "delivered"
    assert stopped.returncode == 0, _cli_output(stopped)
    assert json.loads(stopped.stdout)["state"] == "stopped", stopped.stdout
    assert len(_logged_steers(runs_env, run_id)) == 1


def test_fault_after_steer_claim_never_sends_twice(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A daemon killed after it claimed a steer and before it wrote the
    frame leaves a sent steer no worker got. The next daemon never sends it
    again: the settle rejects it `no_reply`."""
    _seed_gate(runs_env)
    fault = "kill_after_steer_claim"
    daemon, observer, _ = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _gated_run(runs_env)
    steer = _spawn_steer(runs_env, run_id, observer, fault)
    try:
        daemon.proc.wait(timeout=FRAME_TIMEOUT_SECONDS)
        lost = _finish_cli(steer)
    finally:
        _end_cli_if_running(steer)
    assert json.loads(lost.stdout)["error"] == "daemon_unavailable", lost.stdout

    _start(run_daemon, runs_env)
    assert _settled(runs_env, run_id)["state"] == "interrupted"
    assert len(_logged_steers(runs_env, run_id)) <= 1
    [row] = _steer_rows(runs_env, run_id)
    assert (row["state"], row["reason"], row["prompt"]) == (
        "rejected",
        "no_reply",
        None,
    ), row
