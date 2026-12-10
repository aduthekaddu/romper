"""romper answers every approval request a worker sends, and grants nothing.

Each server request is recorded first, as `approval.requested` with the
request's digest alone, and only then answered: a denial the pinned protocol
defines, or a JSON-RPC error for a request that has no refusal reply. A
request with no refusal reply fails the turn, and the 21st request of a turn
or of a launch fails it too, so a worker cannot keep a run waiting.
"""

import json
from pathlib import Path

import pytest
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
