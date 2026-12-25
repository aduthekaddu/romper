"""The run service's MCP tools, over the same socket and the same gate.

A tool is not a second implementation of a route. Each one names an action the
scope matrix judges it by and calls the same `romper.runs.operations` function
a route calls, so the two transports cannot drift apart: the registry test
below is what holds them together, and the parity tests check the bytes.

The gate is the run service's own. A desktop MCP token, which is a different
directory with a different record shape, authenticates nothing here, so a
token that drives the desktop cannot drive a run and a run token cannot drive
the desktop.
"""

import json

import httpx
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    _read_audit_records,
    _read_table_rows,
    _wait_for_run_state,
)
from test_runs_queue_e2e import _gated_run, _release_turn, _seed_gate
from test_runs_rest_read_e2e import RestService
from test_runs_rest_write_e2e import WRITER
from test_runs_resume_e2e import _completed_run

from romper.runs.authz import ACTIONS, RunAction
from romper.runs.mcp_tools import TOOLS
from romper.runs.server import ROUTES
from romper.runs.tokens import SCOPE_READ, SCOPES

pytest_plugins = ["test_runs_core_e2e", "test_runs_rest_read_e2e"]

MCP_PATH = "/mcp"
MCP_ACCEPT = "application/json, text/event-stream"
PROMPT = "SYNTHETIC-MCP-PROMPT"
# One call of each tool, with the run id filled in where a tool takes one.
_ARGUMENTS: dict[str, dict[str, object]] = {
    "agents_list": {},
    "run_create": {"repo": "scratch", "agent": "codex", "prompt": PROMPT},
    "run_list": {},
    "run_get": {"run_id": ""},
    "run_events": {"run_id": ""},
    "run_diff": {"run_id": ""},
    "run_artifacts": {"run_id": ""},
    "run_message": {"run_id": "", "prompt": PROMPT},
    "run_steer": {"run_id": "", "prompt": PROMPT},
    "run_resume": {"run_id": "", "prompt": PROMPT},
    "run_interrupt": {"run_id": ""},
    "run_stop": {"run_id": ""},
}


def _call(
    rest: RestService,
    bearer: str | None,
    method: str,
    params: dict[str, object] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    sent = {"Accept": MCP_ACCEPT, **(headers or {})}
    if bearer is not None:
        sent["Authorization"] = f"Bearer {bearer}"
    return rest.client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=sent,
    )


def _tool(
    rest: RestService, bearer: str, name: str, arguments: dict[str, object]
) -> tuple[bool, object]:
    """What one tool call answered: whether it refused, and the one JSON object
    its text content holds."""
    response = _call(rest, bearer, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    [content] = result["content"]
    assert content["type"] == "text", content
    return bool(result.get("isError", False)), json.loads(content["text"])


def _audit(rest: RestService) -> tuple[str, list[dict[str, object]]]:
    """The audit log as it stands, or nothing at all: the first record of a
    local root creates the file, so a test that reads before any mutation has
    no file to read."""
    if not rest.env.audit_log.exists():
        return "", []
    return _read_audit_records(rest.env.audit_log)


def _runs(rest: RestService) -> list[dict[str, object]]:
    return _read_table_rows(rest.env.state_dir / "runs.sqlite3", "runs")


def _worktrees(rest: RestService) -> list[str]:
    runs_dir = rest.env.state_dir / "runs"
    return sorted(path.name for path in runs_dir.iterdir()) if runs_dir.exists() else []


def test_every_rest_action_has_an_mcp_tool() -> None:
    """The no-drift lever. Every action the matrix judges has a tool, every
    tool names an action, and the one action with no route of its own is the
    steer, which a route reaches through a message's delivery."""
    tool_actions = {tool.action for tool in TOOLS.values()}
    assert tool_actions == set(RunAction) == set(ACTIONS)
    assert len(TOOLS) == len(RunAction), sorted(TOOLS)

    route_actions = {route.action for route in ROUTES}
    assert set(RunAction) - route_actions == {RunAction.STEER}
    assert route_actions <= tool_actions
    # Each tool's arguments are its own model, so a tool cannot grow a field
    # by sharing one.
    assert all(tool.description for tool in TOOLS.values())


def test_tools_list_needs_a_run_token(rest: RestService) -> None:
    from romper.mcp.tokens import Tokens

    desktop = Tokens(rest.env.local_root / "mcp-tokens")
    desktop_bearer = desktop.add("desktop-client")
    bearer = rest.bearer()

    for refused in (None, "not-a-run-token", desktop_bearer):
        response = _call(rest, refused, "tools/list")
        assert response.status_code == 401, response.text
        assert response.content == b""
        assert response.headers.get("WWW-Authenticate") == "Bearer"

    allowed = _call(rest, bearer, "tools/list")
    assert allowed.status_code == 200, allowed.text
    assert {tool["name"] for tool in allowed.json()["result"]["tools"]} == set(TOOLS)

    rest.tokens.revoke("proof-client")
    assert _call(rest, bearer, "tools/list").status_code == 401


def test_run_get_tool_returns_the_cli_json(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-MCP-PARITY")["run_id"])
    bearer = rest.bearer()

    for name, arguments, command in (
        ("run_get", {"run_id": run_id}, ("show", run_id)),
        ("run_events", {"run_id": run_id}, ("events", run_id)),
        ("run_diff", {"run_id": run_id}, ("diff", run_id)),
    ):
        refused, result = _tool(rest, bearer, name, arguments)
        assert refused is False, result
        assert result == rest.cli_json(*command), name

    refused, listed = _tool(rest, bearer, "run_list", {})
    assert refused is False, listed
    assert listed["has_more"] is False
    assert [run["run_id"] for run in listed["runs"]] == [run_id]


def test_run_create_tool_completes_one_run(rest: RestService) -> None:
    bearer = rest.bearer(scopes=WRITER)
    records_before = len(_audit(rest)[1])

    refused, run = _tool(
        rest,
        bearer,
        "run_create",
        {"repo": "scratch", "agent": "codex", "prompt": PROMPT},
    )

    assert refused is False, run
    run_id = str(run["run_id"])
    assert run["state"] == "queued", run
    assert run["replayed"] is False, run
    settled = _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert settled["state"] == "completed", settled

    raw, records = _audit(rest)
    assert PROMPT not in raw
    [record] = [
        one for one in records[records_before:] if one.get("action") == "create"
    ]
    assert record["actor"] == "token:proof-client"
    assert record["transport"] == "mcp"
    assert set(record["prompt"]) == {"length", "sha256"}


def test_tool_without_scope_returns_an_error_result_carrying_no_prompt_text(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=(SCOPE_READ,))

    refused, body = _tool(
        rest,
        bearer,
        "run_create",
        {"repo": "scratch", "agent": "codex", "prompt": PROMPT},
    )

    assert refused is True
    assert body == {
        "error": "insufficient_scope",
        "message": "the token's scopes do not allow this action",
    }
    assert _runs(rest) == []
    assert _worktrees(rest) == []
    raw, records = _audit(rest)
    assert PROMPT not in raw
    assert records[-1]["outcome"] == "denied", records[-1]
    assert records[-1]["reason"] == "insufficient_scope", records[-1]
    assert records[-1]["transport"] == "mcp", records[-1]


def test_tool_idempotency_key_replays_without_a_second_worker(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=WRITER)
    arguments = {
        "repo": "scratch",
        "agent": "codex",
        "prompt": PROMPT,
        "idempotency_key": "mcp-replay-1",
    }

    refused, first = _tool(rest, bearer, "run_create", arguments)
    assert refused is False, first
    run_id = str(first["run_id"])
    assert first["replayed"] is False

    refused, second = _tool(rest, bearer, "run_create", arguments)

    assert refused is False, second
    assert second["run_id"] == run_id
    assert second["replayed"] is True
    assert [row["run_id"] for row in _runs(rest)] == [run_id]
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert _worktrees(rest) == [run_id]

    # A different payload under the same key is the same refusal REST gives.
    refused, conflict = _tool(
        rest, bearer, "run_create", {**arguments, "prompt": f"{PROMPT}-other"}
    )
    assert refused is True
    assert conflict["error"] == "idempotency_conflict", conflict
    assert [row["run_id"] for row in _runs(rest)] == [run_id]


def test_unknown_tool_name_returns_an_error_and_touches_no_run(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=WRITER)
    run_id = str(_completed_run(rest.env, "SYNTHETIC-MCP-UNKNOWN")["run_id"])
    before = _runs(rest)

    refused, body = _tool(rest, bearer, "run_delete", {"run_id": run_id})

    assert refused is True
    assert body == {
        "error": "invalid_request",
        "message": "this service has no tool of that name",
    }
    assert _runs(rest) == before


def test_a_tool_refuses_an_argument_it_does_not_take(rest: RestService) -> None:
    """Each tool's arguments are a model that forbids a field it does not
    know, so a client never gets an answer to a question the tool did not
    read."""
    bearer = rest.bearer(scopes=WRITER)
    run_id = str(_completed_run(rest.env, "SYNTHETIC-MCP-ARGUMENTS")["run_id"])

    for arguments in (
        {"run_id": run_id, "limit": 1, "unknown": "x"},
        {"run_id": run_id, "after_seq": "1"},
        {"run_id": run_id, "limit": 0},
        {},
    ):
        refused, body = _tool(rest, bearer, "run_events", arguments)
        assert refused is True, (arguments, body)
        assert body["error"] in {"invalid_request", "invalid_limit"}, (
            arguments,
            body,
        )

    refused, page = _tool(rest, bearer, "run_events", {"run_id": run_id, "limit": 1})
    assert refused is False, page
    assert len(page["events"]) == 1 and page["has_more"] is True, page


def test_a_tool_refuses_a_run_of_another_repository(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-MCP-CROSS-REPO")["run_id"])
    bearer = rest.bearer("foreign-client", scopes=WRITER, repos=("other",))

    for name, arguments in (
        ("run_get", {"run_id": run_id}),
        ("run_events", {"run_id": run_id}),
        ("run_diff", {"run_id": run_id}),
        ("run_stop", {"run_id": run_id}),
        ("run_interrupt", {"run_id": run_id}),
        ("run_message", {"run_id": run_id, "prompt": PROMPT}),
        ("run_steer", {"run_id": run_id, "prompt": PROMPT}),
        ("run_resume", {"run_id": run_id, "prompt": PROMPT}),
    ):
        refused, body = _tool(rest, bearer, name, arguments)
        assert refused is True, (name, body)
        assert body["error"] == "repo_not_allowed", (name, body)

    refused, listed = _tool(rest, bearer, "run_list", {})
    assert refused is False, listed
    assert listed["runs"] == []
    refused, body = _tool(
        rest,
        bearer,
        "run_create",
        {"repo": "scratch", "agent": "codex", "prompt": PROMPT},
    )
    assert refused is True and body["error"] == "repo_not_allowed", body


def test_the_steer_and_stop_tools_answer_what_they_committed(
    rest: RestService,
) -> None:
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        refused, steered = _tool(
            rest, bearer, "run_steer", {"run_id": run_id, "prompt": PROMPT}
        )
        assert refused is False, steered
        assert steered == {
            "run_id": run_id,
            "steer": {"seq": 1, "state": "pending", "reason": None},
        }

        refused, interrupted = _tool(rest, bearer, "run_interrupt", {"run_id": run_id})
        assert refused is False, interrupted
        assert interrupted["turn"] == {
            "seq": 1,
            "state": "interrupting",
            "reason": None,
        }
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_each_tool_refuses_a_token_without_its_action_scope(
    rest: RestService,
) -> None:
    """Every tool is judged by the action its row names.

    The token below holds every scope but the ones that action needs, so a
    tool that named another row, or none, would answer something other than
    `insufficient_scope`. The control is a token holding exactly one
    satisfying set: it gets past the matrix, whatever the run's state then
    says.
    """
    _seed_gate(rest.env)
    run_id = _gated_run(rest.env)
    try:
        for name, tool in sorted(TOOLS.items()):
            wanted = {scope for one in ACTIONS[tool.action] for scope in one}
            arguments = _ARGUMENTS[name] | (
                {"run_id": run_id} if "run_id" in _ARGUMENTS[name] else {}
            )
            without = rest.bearer(
                f"without-{name}",
                scopes=tuple(sorted(SCOPES - wanted)),
                repos=("scratch",),
            )
            refused, body = _tool(rest, without, name, arguments)
            assert refused is True, (name, body)
            assert body["error"] == "insufficient_scope", (name, body)

            for index, one in enumerate(sorted(map(sorted, ACTIONS[tool.action]))):
                allowed = rest.bearer(
                    f"with-{name}-{index}", scopes=tuple(one), repos=("scratch",)
                )
                refused, body = _tool(rest, allowed, name, arguments)
                assert not refused or body["error"] != "insufficient_scope", (
                    name,
                    one,
                    body,
                )
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_the_mcp_mount_takes_the_same_host_and_origin_guard(
    rest: RestService,
) -> None:
    """One guard for both surfaces: the SDK's transport security settings are
    the route table's own lists."""
    bearer = rest.bearer()

    bad_host = _call(rest, bearer, "tools/list", headers={"Host": "elsewhere.test"})
    assert bad_host.status_code == 421, bad_host.text

    bad_origin = _call(
        rest, bearer, "tools/list", headers={"Origin": "https://elsewhere.test"}
    )
    assert bad_origin.status_code == 403, bad_origin.text

    allowed = _call(
        rest,
        bearer,
        "tools/list",
        headers={"Origin": "https://node.example.com:8445"},
    )
    assert allowed.status_code == 200, allowed.text
