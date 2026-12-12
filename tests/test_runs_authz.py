"""The scope matrix as data, and the two moments a run token is judged.

A token's powers are one table, not a rule each route repeats: every action
names a row, and no route or tool names a scope. The last two tests are the
pair that matters for a queued turn. The first check reads the run the request
read, which is a cheap refusal. The second runs inside the write transaction,
on the row that transaction read, and it is the authority: a run that settles
in between needs the scope a resume needs, and gets no turn without it.
"""

import ast
import os
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _read_audit_records,
    _wait_for_run_state,
)
from test_runs_resume_e2e import _completed_run, _turn_rows

from romper.runs import (
    LOCAL_CLI,
    AgentConfig,
    Caller,
    GuiConfig,
    RunError,
    Transport,
    load_local_config,
    operations,
)
from romper.runs.authz import ACTIONS, RunAction, authorize, refusal, turn_action
from romper.runs.errors import error_status
from romper.runs.layout import AUDIT_FILE, RunsLayout, RunsMode
from romper.runs.manager import LocalRunManager
from romper.runs.tokens import (
    SCOPE_CREATE,
    SCOPE_PUBLISH,
    SCOPE_READ,
    SCOPE_STEER,
    SCOPE_STOP,
    SCOPES,
    Grant,
)
from romper.runs.transitions import Action

pytest_plugins = ["test_runs_core_e2e"]

PACKAGE = Path(__file__).resolve().parent.parent / "romper"
# The two files that may name a scope: the reader that validates a record's
# scopes, and the matrix that says which action needs which.
SCOPE_OWNERS = frozenset({"romper/runs/tokens.py", "romper/runs/authz.py"})
# The functions that read the matrix. Each site names a RunAction member, so a
# typo cannot read a row meant for another action, or no row at all.
JUDGES = ("authorize", "refusal")
# Where the action sits in a call to one of them: authorize(caller, action, repo).
ACTION_ARGUMENT = 1
CLIENT = "proof-client"


def _caller(
    scopes: frozenset[str] | set[str],
    repos: tuple[str, ...] = ("scratch",),
) -> Caller:
    grant = Grant(
        name=CLIENT,
        digest="a" * 64,
        scopes=frozenset(scopes),
        repos=frozenset(repos),
    )
    return grant.caller(Transport.REST)


def _sources() -> dict[Path, ast.Module]:
    return {
        path: ast.parse(path.read_text(encoding="utf-8"), str(path))
        for path in sorted(PACKAGE.rglob("*.py"))
    }


def _called_name(call: ast.Call) -> str | None:
    function = call.func
    if isinstance(function, ast.Attribute):
        return function.attr
    if isinstance(function, ast.Name):
        return function.id
    return None


def test_scope_matrix_is_total() -> None:
    assert set(ACTIONS) == set(RunAction), (
        "every action has one row and no row names an action that is gone"
    )
    for action, scope_sets in ACTIONS.items():
        assert scope_sets, f"{action} has no way to be authorized"
        for wanted in scope_sets:
            assert wanted, f"{action} has an empty scope set, which allows anyone"
            assert wanted <= SCOPES, f"{action} names a scope no token can hold"

    named_by_string = [
        f"{path.relative_to(PACKAGE.parent)}:{node.lineno}"
        for path, tree in _sources().items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _called_name(node) in JUDGES
        and any(
            isinstance(argument, ast.Constant) and isinstance(argument.value, str)
            for argument in [
                *node.args[ACTION_ARGUMENT : ACTION_ARGUMENT + 1],
                *(one.value for one in node.keywords if one.arg == "action"),
            ]
        )
    ]
    assert not named_by_string, (
        "an action is named by a RunAction member, never by a string: "
        f"{named_by_string}"
    )


def test_no_route_repeats_a_scope_name() -> None:
    found = {
        str(path.relative_to(PACKAGE.parent))
        for path, tree in _sources().items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in SCOPES
    }
    assert found <= SCOPE_OWNERS, (
        "a scope name belongs to the record reader and the matrix alone; these "
        f"files repeat one: {sorted(found - SCOPE_OWNERS)}"
    )


@pytest.mark.parametrize("action", sorted(RunAction))
def test_each_action_refuses_a_grant_without_its_scope(action: RunAction) -> None:
    wanted = {scope for one in ACTIONS[action] for scope in one}
    refused = refusal(_caller(SCOPES - wanted), action, "scratch")
    assert refused is not None and refused.code == "insufficient_scope"

    for one in ACTIONS[action]:
        assert refusal(_caller(one), action, "scratch") is None, one

    foreign = refusal(_caller(wanted, repos=("other",)), action, "scratch")
    assert foreign is not None and foreign.code == "repo_not_allowed"


def test_interrupt_accepts_steer_or_stop_and_refuses_read_only() -> None:
    for scopes in ({SCOPE_STEER}, {SCOPE_STOP}, {SCOPE_STEER, SCOPE_STOP}):
        assert refusal(_caller(scopes), RunAction.INTERRUPT, "scratch") is None, scopes
    refused = refusal(_caller({SCOPE_READ}), RunAction.INTERRUPT, "scratch")
    assert refused is not None and refused.code == "insufficient_scope"


def test_publish_scope_authorizes_no_action() -> None:
    caller = _caller({SCOPE_PUBLISH})
    for action in RunAction:
        refused = refusal(caller, action, "scratch")
        assert refused is not None, action
        assert refused.code == "insufficient_scope", action


def test_the_command_line_holds_no_grant_and_passes_every_action() -> None:
    """A local command is root, or it owns the local root it names, so there is
    no grant to judge it by and the matrix refuses it nothing."""
    for action in RunAction:
        assert refusal(LOCAL_CLI, action, "scratch") is None, action
        authorize(LOCAL_CLI, action, "scratch")


def test_a_message_is_judged_by_the_run_state() -> None:
    assert turn_action(Action.MESSAGE, settled=False) is RunAction.MESSAGE
    assert turn_action(Action.MESSAGE, settled=True) is RunAction.RESUME
    assert turn_action(Action.RESUME, settled=False) is RunAction.RESUME
    assert turn_action(Action.RESUME, settled=True) is RunAction.RESUME


def test_create_without_the_create_scope_records_the_refusal(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    """A refused create is recorded before it is raised, and stores nothing. No
    daemon serves this root, so the store a create would build is absent unless
    the refusal built it."""
    runs_env = unserved_runs_env
    marker = "SYNTHETIC-CREATE-SCOPE-MARKER"
    layout = RunsLayout.local(runs_env.local_root)
    try:
        config = load_local_config(layout, runs_env.local_root, runs_env.config_path)
        with pytest.raises(RunError) as refused:
            operations.create(
                layout,
                config,
                repo="scratch",
                agent="codex",
                prompt=marker,
                idempotency_key=None,
                wait=False,
                caller=_caller({SCOPE_READ, SCOPE_STEER}),
            )
    finally:
        layout.close()
    assert refused.value.code == "insufficient_scope"
    assert not (runs_env.state_dir / "runs.sqlite3").exists()
    assert not list(runs_env.local_root.rglob("worktree"))

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert marker not in raw_audit
    [record] = records
    assert record.get("action") == "create"
    assert record.get("outcome") == "denied"
    assert record.get("reason") == "insufficient_scope"
    assert record.get("actor") == f"token:{CLIENT}"
    assert record.get("transport") == "rest"


@pytest.mark.parametrize("worker", ["acp", "cli"])
def test_create_with_a_headless_adapter_refuses_gui(
    unserved_runs_env, monkeypatch, worker
):
    env = unserved_runs_env
    with closing(RunsLayout.local(env.local_root)) as local:
        config = load_local_config(local, env.local_root, env.config_path)
        config = replace(
            config,
            agents={"codex": AgentConfig(agent="codex", worker=worker)},
            gui=GuiConfig(enabled=True),
        )
        layout = replace(local, mode=RunsMode.HOST, run_gid=os.getegid())
        logs = layout.root / "var" / "log" / "romper"
        logs.mkdir(parents=True, mode=0o700)
        # Treat the test adapter as ready and give the host no installed daemon.
        monkeypatch.setattr(
            operations.readiness, "check_ready_to_create", lambda *_: None
        )
        monkeypatch.setattr(RunsLayout, "verify_root", lambda _: None)
        with pytest.raises(RunError) as refused:
            operations.create(
                layout,
                config,
                repo="scratch",
                agent="codex",
                prompt="Synthetic GUI request",
                idempotency_key=None,
                wait=False,
                caller=LOCAL_CLI,
                gui=True,
            )
        assert refused.value.code == "gui_unavailable"
        assert error_status(refused.value.code) == 409
        assert not layout.database.exists()
        _, [record] = _read_audit_records(logs / AUDIT_FILE)
        assert (record["outcome"], record["reason"]) == ("denied", "gui_unavailable")


def test_requeue_of_a_settled_run_needs_create(runs_env: LocalRunsEnv) -> None:
    """A message onto a settled run starts the run again, so it needs the scope
    a create needs. The refusal is recorded and queues no turn; the same request
    with `runs:create` queues one."""
    run_id = str(_completed_run(runs_env, "SYNTHETIC-REQUEUE-SCOPE-FIRST")["run_id"])
    turns_before = _turn_rows(runs_env, run_id)
    records_before = len(_read_audit_records(runs_env.audit_log)[1])
    layout = RunsLayout.local(runs_env.local_root)
    try:
        with pytest.raises(RunError) as refused:
            operations.queue_turn(
                layout,
                action=Action.MESSAGE,
                run_id=run_id,
                prompt="SYNTHETIC-REQUEUE-SCOPE-REFUSED",
                idempotency_key=None,
                wait=False,
                caller=_caller({SCOPE_READ, SCOPE_STEER}),
            )
        assert refused.value.code == "insufficient_scope"
        assert _turn_rows(runs_env, run_id) == turns_before

        denied = _read_audit_records(runs_env.audit_log)[1][records_before:]
        [record] = denied
        assert record.get("action") == "message"
        assert record.get("outcome") == "denied"
        assert record.get("reason") == "insufficient_scope"
        assert record.get("actor") == f"token:{CLIENT}"

        queued = operations.queue_turn(
            layout,
            action=Action.MESSAGE,
            run_id=run_id,
            prompt="SYNTHETIC-REQUEUE-SCOPE-ALLOWED",
            idempotency_key=None,
            wait=False,
            caller=_caller({SCOPE_READ, SCOPE_CREATE}),
        )
    finally:
        layout.close()
    assert queued["run_id"] == run_id
    assert len(_turn_rows(runs_env, run_id)) == len(turns_before) + 1
    _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)


def test_queue_on_a_run_that_settles_mid_request_refuses_without_create(
    runs_env: LocalRunsEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row the write transaction read is the authority.

    The request reads an active run, so the first check lets a `runs:steer`
    token through. The run has settled by the time the transaction reads it, so
    the turn would be a resume, and the second check refuses it. Without that
    second check the turn is queued, which is the fault this gate holds.
    """
    run_id = str(_completed_run(runs_env, "SYNTHETIC-SETTLE-RACE-FIRST")["run_id"])
    turns_before = _turn_rows(runs_env, run_id)
    shown = LocalRunManager.show

    def stale(self: LocalRunManager, asked: str) -> dict[str, object]:
        """What the request read: the run while it was still running."""
        return {**shown(self, asked), "state": "running"}

    monkeypatch.setattr(LocalRunManager, "show", stale)
    layout = RunsLayout.local(runs_env.local_root)
    try:
        with pytest.raises(RunError) as refused:
            operations.queue_turn(
                layout,
                action=Action.MESSAGE,
                run_id=run_id,
                prompt="SYNTHETIC-SETTLE-RACE-REFUSED",
                idempotency_key=None,
                wait=False,
                caller=_caller({SCOPE_READ, SCOPE_STEER}),
            )
    finally:
        layout.close()
    assert refused.value.code == "insufficient_scope"
    assert _turn_rows(runs_env, run_id) == turns_before
