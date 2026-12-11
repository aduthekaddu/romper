"""romper answers every approval request a worker sends, and grants nothing.

Each server request is recorded first, as `approval.requested` with the
request's digest alone, and only then answered: a denial the pinned protocol
defines, or a JSON-RPC error for a request that has no refusal reply. A
request with no refusal reply fails the turn, and the 21st request of a turn
or of a launch fails it too, so a worker cannot keep a run waiting.
"""

import json
import re
import time
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _read_audit_records,
    _run_git,
    _start_background_run,
    _wait_for_observer_line,
    _wait_worker_gone,
)
from test_runs_interrupt_e2e import _interrupt, _logged_interrupts
from test_runs_queue_e2e import (
    _gated,
    _gated_run,
    _queue,
    _seed_gate,
    _settled,
    _start,
    _stop_in_background,
    _turn_states,
    _worktree,
)
from test_runs_resume_e2e import _events, _fixture_turns, _shown
from test_runs_steer_e2e import _Fixture, _request, _text

import romper.runs

pytest_plugins = ["test_runs_core_e2e"]

P1 = "SYNTHETIC-APPROVAL-FIRST-PROMPT"
P2 = "SYNTHETIC-APPROVAL-SECOND-PROMPT"
SENTINEL = "SYNTHETIC-APPROVAL-REQUEST-SENTINEL"
APPROVAL_MARKER = "fixture-approval.txt"
APPROVALS_LOG = "fixture-approvals.jsonl"
GATE_MARKER = "fixture-gate.txt"
GATE_RELEASE = "fixture-release.txt"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_CHANGE_APPROVAL = "item/fileChange/requestApproval"
LEGACY_COMMAND_APPROVAL = "execCommandApproval"
LEGACY_PATCH_APPROVAL = "applyPatchApproval"
PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
ELICITATION_REQUEST = "mcpServer/elicitation/request"
USER_INPUT_REQUEST = "item/tool/requestUserInput"
UNKNOWN_REQUEST = "fixture/unknownRequest"
FIXTURE = Path(romper.runs.__file__).with_name("_codex_fixture.py")
# The replies romper writes, byte for byte. Each one is a value the pinned
# protocol defines and none of them grants anything.
DECLINE = {"decision": "decline"}
CANCEL = {"decision": "cancel"}
DENIED = {"decision": {"denied": {"rejection": "romper grants no approval"}}}
ABORT = {"decision": "abort"}
NO_PERMISSIONS = {"permissions": {}}
DECLINE_ELICITATION = {"action": "decline"}
METHOD_NOT_FOUND = -32601
# How many server requests romper answers in one turn or launch before it
# fails it.
APPROVAL_LIMIT = 21
# The reply latency the plan allows, measured by the worker itself.
MAX_REPLY_MILLISECONDS = 500
WAIT_SECONDS = 30.0


def _approval_marker(
    *,
    when: str,
    methods: tuple[str, ...],
    loop: bool = False,
) -> str:
    lines = [f"when={when}", f"methods={','.join(methods)}", f"sentinel={SENTINEL}"]
    if loop:
        lines.append("loop=yes")
    return "\n".join(lines) + "\n"


def _logged_approvals(worktree: Path) -> list[dict[str, object]]:
    path = worktree / APPROVALS_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


@pytest.mark.parametrize("when", ("before-turn", "in-turn", "after-interrupt"))
def test_fixture_asks_for_approval_and_logs_the_reply(
    tmp_path: Path, when: str
) -> None:
    """The fixture's approval mode: the turn sends the request the marker
    names, where the marker puts it, and logs the reply with the wait."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / APPROVAL_MARKER).write_text(
        _approval_marker(when=when, methods=(COMMAND_APPROVAL,)), encoding="utf-8"
    )
    if when == "after-interrupt":
        (worktree / GATE_MARKER).write_text("gate\n", encoding="utf-8")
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
        if when == "after-interrupt":
            fixture.until({"method": "turn/started"})
            fixture.send(
                _request(
                    4,
                    "turn/interrupt",
                    {"threadId": thread, "turnId": "fixture-turn-1"},
                )
            )
        request = fixture.until({"method": COMMAND_APPROVAL})
        assert request["params"]["reason"] == SENTINEL, request
        assert request["params"]["turnId"] == "fixture-turn-1", request
        fixture.send(
            {"jsonrpc": "2.0", "id": request["id"], "result": {"decision": "decline"}}
        )
        if when == "before-turn":
            fixture.until({"method": "turn/started"})
        if when == "after-interrupt":
            completed = fixture.until({"method": "turn/completed"})
            assert completed["params"]["turn"]["status"] == "interrupted", completed
        else:
            completed = fixture.until({"method": "turn/completed"})
            assert completed["params"]["turn"]["status"] == "completed", completed
            fixture.until({"id": 3})
    finally:
        returncode = fixture.close()
    assert returncode == 0
    [logged] = _logged_approvals(worktree)
    assert logged["method"] == COMMAND_APPROVAL, logged
    assert logged["result"] == {"decision": "decline"}, logged
    assert logged["error_code"] is None, logged
    assert isinstance(logged["wait_ms"], int) and logged["wait_ms"] >= 0, logged


def test_fixture_loops_requests_until_it_gives_up(tmp_path: Path) -> None:
    """The looping marker keeps asking: every request is answered one at a
    time, so a romper that stops answering stops the loop."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / APPROVAL_MARKER).write_text(
        _approval_marker(when="in-turn", methods=(COMMAND_APPROVAL,), loop=True),
        encoding="utf-8",
    )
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
        fixture.until({"method": "turn/started"})
        for _ in range(3):
            request = fixture.until({"method": COMMAND_APPROVAL})
            fixture.send(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": {"decision": "decline"},
                }
            )
    finally:
        fixture.close()
    logged = _logged_approvals(worktree)
    assert len(logged) >= 3, logged
    assert [entry["id"] for entry in logged[:3]] == [1, 2, 3], logged


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts, crashes or stops its own daemons."""
    return unserved_runs_env


def _seed_approval(
    runs_env: LocalRunsEnv,
    *,
    when: str,
    methods: tuple[str, ...],
    loop: bool = False,
) -> None:
    """Every run made from here on sends these server requests."""
    (runs_env.scratch_repo / APPROVAL_MARKER).write_text(
        _approval_marker(when=when, methods=methods, loop=loop), encoding="utf-8"
    )
    for args in (
        ("add", APPROVAL_MARKER),
        ("commit", "--quiet", "-m", "Seed approval"),
    ):
        _run_git(runs_env.scratch_repo, *args, ceiling=runs_env.local_root)


def _wait_for_approvals(
    runs_env: LocalRunsEnv, run_id: str, count: int
) -> list[dict[str, object]]:
    """The replies the worker logged, once it has logged this many."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        logged = _logged_approvals(_worktree(runs_env, run_id))
        if len(logged) >= count:
            return logged
        assert time.monotonic() < deadline, f"worker logged {len(logged)} replies"
        time.sleep(0.05)


def _approval_records(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    return [
        event["payload"]
        for event in _events(runs_env, run_id)
        if event["type"] == "approval.requested"
    ]


def _answered(record: dict[str, object]) -> tuple[object, object, object]:
    return (record["method"], record["kind"], record["decision"])


def _queued_behind(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, fault: str = "hold_claims"
) -> str:
    """A run with two turns queued, held before its first claim, then
    released: the turn that runs has one behind it from the start."""
    _, observer, release = _gated(run_daemon, runs_env, tmp_path, fault)
    run_id = _start_background_run(runs_env, P1)
    _wait_for_observer_line(observer, {"fault": fault, "run_id": run_id})
    _queue(runs_env, run_id, P2, 2)
    release.write_text("go\n", encoding="utf-8")
    return run_id


def _failed_with(runs_env: LocalRunsEnv, run_id: str, code: str) -> dict[str, object]:
    """The run failed with this code, keeping the checkout its worker left."""
    shown = _settled(runs_env, run_id)
    assert (shown["state"], shown["snapshot_status"], shown["resumable"]) == (
        "failed",
        "verified",
        True,
    ), shown
    # The run reason a caller reads, so a test that names a code proves that
    # code and not just that something failed.
    finished = [
        event for event in _events(runs_env, run_id) if event["type"] == "run.finished"
    ]
    assert len(finished) == 1, finished
    payload = finished[0]["payload"]
    assert isinstance(payload, dict)
    assert (payload["status"], payload["reason"]) == ("failed", code), payload
    assert _shown(runs_env, run_id)["last_verified_revision"] is not None
    return shown


def test_command_approval_is_declined_and_recorded(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A command approval is recorded with its digest alone and declined at
    once, and the turn carries on to complete. The request's own text reaches
    no event, no audit record and no output."""
    _start(run_daemon, runs_env)
    _seed_approval(runs_env, when="in-turn", methods=(COMMAND_APPROVAL,))
    run_id = _start_background_run(runs_env, P1)

    assert _settled(runs_env, run_id)["state"] == "completed"
    [logged] = _wait_for_approvals(runs_env, run_id, 1)
    assert logged["result"] == DECLINE, logged
    assert logged["error_code"] is None, logged
    assert int(str(logged["wait_ms"])) < MAX_REPLY_MILLISECONDS, logged

    [record] = _approval_records(runs_env, run_id)
    assert _answered(record) == (COMMAND_APPROVAL, "command", "declined"), record
    assert record["turn_seq"] == 1, record
    assert "reason" not in record, record
    request = record["request"]
    assert isinstance(request, dict) and set(request) == {"length", "sha256"}, request
    assert int(str(request["length"])) > 0, request
    assert re.fullmatch(r"[0-9a-f]{64}", str(request["sha256"])), request

    assert SENTINEL not in json.dumps(_events(runs_env, run_id))
    assert SENTINEL not in json.dumps(_shown(runs_env, run_id))
    assert SENTINEL not in runs_env.audit_log.read_text("utf-8")
    _, records = _read_audit_records(runs_env.audit_log)
    assert SENTINEL not in json.dumps(records)


def test_file_change_and_legacy_approvals_are_declined(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A file-change approval and the two legacy approvals are declined too,
    each with the reply its own method defines."""
    _start(run_daemon, runs_env)
    _seed_approval(
        runs_env,
        when="in-turn",
        methods=(FILE_CHANGE_APPROVAL, LEGACY_COMMAND_APPROVAL, LEGACY_PATCH_APPROVAL),
    )
    run_id = _start_background_run(runs_env, P1)

    assert _settled(runs_env, run_id)["state"] == "completed"
    logged = _wait_for_approvals(runs_env, run_id, 3)
    assert [entry["result"] for entry in logged] == [DECLINE, DENIED, DENIED], logged
    assert [_answered(record) for record in _approval_records(runs_env, run_id)] == [
        (FILE_CHANGE_APPROVAL, "file_change", "declined"),
        (LEGACY_COMMAND_APPROVAL, "command", "declined"),
        (LEGACY_PATCH_APPROVAL, "file_change", "declined"),
    ]


def test_permissions_request_gets_an_empty_grant(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A permissions request is answered with a grant of nothing, and an MCP
    elicitation is declined. Both replies are pinned byte for byte, because
    the worker must read them as no grant at all."""
    _start(run_daemon, runs_env)
    _seed_approval(
        runs_env, when="in-turn", methods=(PERMISSIONS_APPROVAL, ELICITATION_REQUEST)
    )
    run_id = _start_background_run(runs_env, P1)

    assert _settled(runs_env, run_id)["state"] == "completed"
    logged = _wait_for_approvals(runs_env, run_id, 2)
    assert [entry["result"] for entry in logged] == [
        NO_PERMISSIONS,
        DECLINE_ELICITATION,
    ], logged
    assert [_answered(record) for record in _approval_records(runs_env, run_id)] == [
        (PERMISSIONS_APPROVAL, "permissions", "declined"),
        (ELICITATION_REQUEST, "elicitation", "declined"),
    ]


def test_request_without_refusal_reply_fails_the_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A request the protocol gives no way to refuse is recorded refused and
    answered with a JSON-RPC error, and the turn fails for it: the run keeps
    the checkout the worker left and the turn queued behind it is cancelled
    with the same code."""
    _seed_approval(runs_env, when="in-turn", methods=(USER_INPUT_REQUEST,))
    run_id = _queued_behind(runs_env, run_daemon, tmp_path)

    _failed_with(runs_env, run_id, "approval_refused")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "approval_refused"),
        (2, "stopped", "approval_refused"),
    ]
    [logged] = _wait_for_approvals(runs_env, run_id, 1)
    assert (logged["result"], logged["error_code"]) == (None, METHOD_NOT_FOUND), logged
    [record] = _approval_records(runs_env, run_id)
    assert _answered(record) == (USER_INPUT_REQUEST, "other", "refused"), record
    assert record["reason"] == "no_refusal_reply", record


def test_unknown_server_request_fails_the_turn(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A request no romper release has seen is recorded and refused the same
    way, so a worker cannot reach past the table."""
    _start(run_daemon, runs_env)
    _seed_approval(runs_env, when="in-turn", methods=(UNKNOWN_REQUEST,))
    run_id = _start_background_run(runs_env, P1)

    _failed_with(runs_env, run_id, "approval_refused")
    assert _turn_states(_shown(runs_env, run_id)) == [(1, "failed", "approval_refused")]
    [logged] = _wait_for_approvals(runs_env, run_id, 1)
    assert logged["error_code"] == METHOD_NOT_FOUND, logged
    [record] = _approval_records(runs_env, run_id)
    assert _answered(record) == (UNKNOWN_REQUEST, "other", "refused"), record


def test_server_request_before_the_turn_starts_is_answered(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A request that arrives before romper knows the turn id is answered from
    the same table: a declined approval leaves the turn to run, and a request
    with no refusal reply ends the launch instead of the turn."""
    _start(run_daemon, runs_env)
    _seed_approval(runs_env, when="before-turn", methods=(COMMAND_APPROVAL,))
    declined = _start_background_run(runs_env, P1)
    assert _settled(runs_env, declined)["state"] == "completed"
    [logged] = _wait_for_approvals(runs_env, declined, 1)
    assert logged["result"] == DECLINE, logged
    assert _turn_states(_shown(runs_env, declined)) == [(1, "completed", None)]
    [record] = _approval_records(runs_env, declined)
    assert _answered(record) == (COMMAND_APPROVAL, "command", "declined"), record

    _seed_approval(runs_env, when="before-turn", methods=(USER_INPUT_REQUEST,))
    refused = _start_background_run(runs_env, P2)
    _failed_with(runs_env, refused, "approval_refused")
    assert _turn_states(_shown(runs_env, refused)) == [
        (1, "failed", "approval_refused")
    ]
    [record] = _approval_records(runs_env, refused)
    assert _answered(record) == (USER_INPUT_REQUEST, "other", "refused"), record
    [turn] = _fixture_turns(runs_env, refused)
    assert _wait_worker_gone(int(str(turn["pid"]))) == [], turn


def test_requests_after_interrupt_get_cancel(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """Once romper has asked the worker to end its turn, an approval can no
    longer be granted at all: each request gets the cancelling reply its
    method defines, and one with no refusal reply fails the turn and cancels
    the queue. The interrupt itself is sent once."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_approval(
        runs_env,
        when="after-interrupt",
        methods=(COMMAND_APPROVAL, LEGACY_COMMAND_APPROVAL, USER_INPUT_REQUEST),
    )
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    code, payload = _interrupt(runs_env, run_id)
    assert (code, payload["error"]) == (1, "approval_refused"), payload
    logged = _wait_for_approvals(runs_env, run_id, 3)
    assert [entry["result"] for entry in logged] == [CANCEL, ABORT, None], logged
    assert [entry["error_code"] for entry in logged] == [
        None,
        None,
        METHOD_NOT_FOUND,
    ], logged
    assert len(_logged_interrupts(runs_env, run_id)) == 1

    _failed_with(runs_env, run_id, "approval_refused")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "approval_refused"),
        (2, "stopped", "approval_refused"),
    ]
    assert [_answered(record) for record in _approval_records(runs_env, run_id)] == [
        (COMMAND_APPROVAL, "command", "declined"),
        (LEGACY_COMMAND_APPROVAL, "command", "declined"),
        (USER_INPUT_REQUEST, "other", "refused"),
    ]


def _limited(records: list[dict[str, object]]) -> None:
    """The records of a turn that asked past the limit: every request answered
    and recorded, and the last one refused for the limit alone."""
    assert len(records) == APPROVAL_LIMIT, records
    assert [record["decision"] for record in records] == ["declined"] * (
        APPROVAL_LIMIT - 1
    ) + ["refused"], records
    assert records[-1]["reason"] == "approval_limit", records[-1]


def test_approval_loop_fails_the_turn_at_21(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A worker that keeps asking is answered 21 times and no more: the 21st
    request is recorded refused for the limit, the turn fails with it, and the
    turn queued behind it is cancelled."""
    _seed_approval(runs_env, when="in-turn", methods=(COMMAND_APPROVAL,), loop=True)
    run_id = _queued_behind(runs_env, run_daemon, tmp_path)

    _failed_with(runs_env, run_id, "approval_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "approval_limit"),
        (2, "stopped", "approval_limit"),
    ]
    _limited(_approval_records(runs_env, run_id))
    logged = _wait_for_approvals(runs_env, run_id, APPROVAL_LIMIT)
    assert [entry["error_code"] for entry in logged[:APPROVAL_LIMIT]] == [None] * (
        APPROVAL_LIMIT - 1
    ) + [METHOD_NOT_FOUND], logged


def test_approval_limit_after_an_operator_interrupt_cancels_the_queue(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that answers the interrupt with more requests still ends at
    the limit: the turn fails `approval_limit`, which outranks the operator's
    interrupt, so the queue is cancelled and `interrupt` exits with the code
    the turn ended on."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_approval(
        runs_env, when="after-interrupt", methods=(COMMAND_APPROVAL,), loop=True
    )
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    code, payload = _interrupt(runs_env, run_id)
    assert (code, payload["error"]) == (1, "approval_limit"), payload
    _failed_with(runs_env, run_id, "approval_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "approval_limit"),
        (2, "stopped", "approval_limit"),
    ]
    _limited(_approval_records(runs_env, run_id))


def test_approval_limit_before_the_turn_id_fails_the_launch(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """The same limit holds before romper knows the turn id: the launch ends
    with the code, and the run keeps what its checkout held."""
    _start(run_daemon, runs_env)
    _seed_approval(runs_env, when="before-turn", methods=(COMMAND_APPROVAL,), loop=True)
    run_id = _start_background_run(runs_env, P1)

    _failed_with(runs_env, run_id, "approval_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [(1, "failed", "approval_limit")]
    _limited(_approval_records(runs_env, run_id))


def test_stop_does_not_hide_an_approval_limit(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A failure romper found outranks a stop that arrived first: the run
    fails with the limit and `stop` exits 1 with that code.

    The queued turn's reason is what shows the stop arrived first. Only the
    stop's own transaction cancels a queued turn with `run_stopped`; a limit
    that landed before the stop would cancel it with `approval_limit`, as the
    operator-interrupt case above does, and refuse the stop instead.
    """
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    _seed_approval(
        runs_env, when="after-interrupt", methods=(COMMAND_APPROVAL,), loop=True
    )
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)
    stop = _stop_in_background(runs_env, run_id)
    try:
        stopped = _finish_cli(stop)
    finally:
        _end_cli_if_running(stop)
    assert stopped.returncode == 1, _cli_output(stopped)
    assert json.loads(stopped.stdout)["error"] == "approval_limit", stopped.stdout

    _failed_with(runs_env, run_id, "approval_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "approval_limit"),
        (2, "stopped", "run_stopped"),
    ]
    _limited(_approval_records(runs_env, run_id))


def test_approval_record_commits_before_the_reply(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The record goes first (D8). A daemon killed between the commit and the
    reply leaves the request recorded and unanswered, and the next daemon
    settles the run as any restart would: nothing was granted."""
    _seed_approval(runs_env, when="in-turn", methods=(COMMAND_APPROVAL,))
    observer = tmp_path / "kill-after-approval-record.jsonl"
    killed = _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("kill_after_approval_record", observer),
    )
    run_id = _start_background_run(runs_env, P1)
    _wait_for_observer_line(observer, {"fault": "kill_after_approval_record"})
    assert killed.proc.wait(timeout=WAIT_SECONDS) == -9, killed.output()

    [record] = _approval_records(runs_env, run_id)
    assert _answered(record) == (COMMAND_APPROVAL, "command", "declined"), record
    assert [
        entry
        for entry in _logged_approvals(_worktree(runs_env, run_id))
        if "result" in entry
    ] == []

    _start(run_daemon, runs_env)
    shown = _settled(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("interrupted", True), shown
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "interrupted", "daemon_restart")
    ]
