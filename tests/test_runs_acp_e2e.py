"""Run an ACP peer through the CLI, daemon and sandbox."""

import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    _git_store,
    _run_git,
    _wait_for_run_state,
)
from test_runs_egress_e2e import _add_egress_config
from test_runs_interrupt_e2e import _interrupt, _interrupted
from test_runs_ndjson_e2e import _create, _fixture_log
from test_runs_queue_e2e import _settled, _start
from test_runs_resume_e2e import _events, _resume, _run_row, _shown, _snapshot_ref
from test_runs_steer_e2e import _steer, _steer_rows

pytest_plugins = ["test_runs_core_e2e", "test_runs_egress_e2e"]

FIXTURE = Path(__file__).parent / "fixtures" / "runs" / "acp_fixture.py"
AGENT = "fixture-acp"


@pytest.fixture
def acp_env(unserved_runs_env, sandbox_binary, egress_binary):
    env = unserved_runs_env
    _add_egress_config(env, sandbox_binary, egress_binary)
    command = env.local_root / "acp-worker"
    content = FIXTURE.read_bytes()
    command.write_bytes(content)
    command.chmod(0o700)
    with env.config_path.open("a") as config:
        config.write(
            f"\n[runs.agents.{AGENT}]\n"
            'worker = "acp"\n'
            f"command = {json.dumps([str(command)])}\n"
            f'binary_sha256 = "{hashlib.sha256(content).hexdigest()}"\n'
        )
    return env


def _observe_replies(env):
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        str(env.state_dir / "runs.sqlite3"),
        str(env.local_root / "denial-count"),
    ]


def _create_acp(env, prompt, *options):
    return _create(env, prompt, *options, agent=AGENT)


def _snapshot(env, run_id, path):
    git_dir = env.state_dir / "runs" / run_id / "snapshots.git"
    revision = _snapshot_ref(env, run_id, "refs/romper/snapshots/1")
    assert _run_row(env, run_id)["revision_sha"] == revision
    return _git_store(env, git_dir, "show", f"{revision}:{path}")


def _approvals(env, run_id):
    return [
        event for event in _events(env, run_id) if event["type"] == "approval.requested"
    ]


def _permission_reply(env, run_id):
    [_, record] = _fixture_log(env, run_id, "acp-turns.jsonl")
    return record["permission_reply"]


def test_acp_adapter_completes_a_turn_with_a_verified_snapshot(acp_env, run_daemon):
    _start(run_daemon, acp_env)
    run_id = _create_acp(acp_env, "first", "--wait")
    assert _settled(acp_env, run_id)["state"] == "completed"
    assert _snapshot(acp_env, run_id, "answer.txt") == "ACP snapshot\n"
    kinds = {event["type"] for event in _events(acp_env, run_id)}
    assert {
        "message.assistant",
        "tool.started",
        "tool.finished",
        "command.output",
        "file.changed",
    } <= kinds


@pytest.mark.parametrize("resume_method", ["load", "resume"])
def test_acp_session_load_resumes_the_stored_session(
    acp_env, run_daemon, resume_method
):
    if resume_method == "resume":
        path = "acp-resume-capability"
        (acp_env.scratch_repo / path).touch()
        for args in (("add", path), ("commit", "-m", "Add resume capability")):
            _run_git(acp_env.scratch_repo, *args, ceiling=acp_env.local_root)
    _start(run_daemon, acp_env)
    run_id = _create_acp(acp_env, "first", "--wait")
    assert _run_row(acp_env, run_id)["adapter_thread_id"] == "acp-fixture-session"
    result = _resume(acp_env, run_id, "second", "--wait")
    assert result.returncode == 0, result.stdout
    assert _settled(acp_env, run_id)["state"] == "completed"
    assert _fixture_log(acp_env, run_id, "acp-turns.jsonl") == [
        {"opened_by": "session/new"},
        {"opened_by": f"session/{resume_method}"},
    ]
    assert ("replay" in json.dumps(_events(acp_env, run_id))) == (
        resume_method == "load"
    )


def test_acp_missing_session_fails_start_and_clears_the_stored_id(acp_env, run_daemon):
    _start(run_daemon, acp_env)
    run_id = _create_acp(acp_env, "first", "--wait")
    (acp_env.state_dir / "runs" / run_id / "home" / ".fixture-acp-session").unlink()
    refused = _resume(acp_env, run_id, "second", "--wait")
    assert (
        refused.returncode == 1
        and json.loads(refused.stdout)["error"] == "thread_missing"
    )
    assert _settled(acp_env, run_id)["state"] == "failed"
    assert _run_row(acp_env, run_id)["adapter_thread_id"] is None
    assert (
        len(
            [
                event
                for event in _events(acp_env, run_id)
                if event["type"] == "message.user"
            ]
        )
        == 1
    )
    result = _resume(acp_env, run_id, "third", "--wait")
    assert result.returncode == 0, result.stdout
    assert _settled(acp_env, run_id)["state"] == "completed"


def test_acp_permission_request_is_denied_and_recorded_before_the_reply(
    acp_env, run_daemon
):
    _start(run_daemon, acp_env, launcher=_observe_replies(acp_env))
    run_id = _create_acp(acp_env, "permission", "--wait")
    assert _settled(acp_env, run_id)["state"] == "completed"
    assert (acp_env.local_root / "denial-count").read_text() == "1"
    assert _permission_reply(acp_env, run_id) == {
        "jsonrpc": "2.0",
        "id": "fixture-request",
        "result": {"outcome": {"outcome": "selected", "optionId": "reject"}},
    }
    [approval] = _approvals(acp_env, run_id)
    assert approval["payload"]["decision"] == "declined"
    assert "private request" not in json.dumps(approval)


def test_acp_permission_pending_at_cancel_gets_the_cancelled_outcome(
    acp_env, run_daemon
):
    _start(run_daemon, acp_env, launcher=_observe_replies(acp_env))
    run_id = _create_acp(acp_env, "cancel-permission")
    _wait_for_run_state(acp_env, run_id, frozenset({"running"}))
    _interrupted(*_interrupt(acp_env, run_id), "operator")
    assert (acp_env.local_root / "denial-count").read_text() == "1"
    assert _permission_reply(acp_env, run_id)["result"] == {
        "outcome": {"outcome": "cancelled"}
    }


@pytest.mark.parametrize("peer_answers", [True, False])
def test_acp_cancel_waits_for_the_cancelled_stop_reason_before_the_scope_stop(
    acp_env,
    run_daemon,
    peer_answers,
):
    _start(run_daemon, acp_env)
    run_id = _create_acp(acp_env, "hold" if peer_answers else "ignore-cancel")
    _wait_for_run_state(acp_env, run_id, frozenset({"running"}))
    started = time.monotonic()
    _interrupted(*_interrupt(acp_env, run_id), "operator")
    assert _snapshot(acp_env, run_id, "cancel-received.txt") == ""
    if peer_answers:
        assert _snapshot(acp_env, run_id, "cancel-acknowledged.txt") == ""
    else:
        assert time.monotonic() - started >= 2


def test_acp_request_with_no_refusal_reply_fails_the_turn(acp_env, run_daemon):
    _start(run_daemon, acp_env, launcher=_observe_replies(acp_env))
    run_id = _create_acp(acp_env, "unknown-request")
    assert _settled(acp_env, run_id)["state"] == "failed"
    [turn] = _shown(acp_env, run_id)["turns"]
    assert turn["reason"] == "approval_refused"
    [approval] = _approvals(acp_env, run_id)
    assert approval["payload"]["reason"] == "no_refusal_reply"
    assert (acp_env.local_root / "denial-count").read_text() == "1"


def test_acp_steer_refuses_unsupported(acp_env, run_daemon):
    _start(run_daemon, acp_env)
    run_id = _create_acp(acp_env, "hold")
    _wait_for_run_state(acp_env, run_id, frozenset({"running"}))
    code, refused = _steer(acp_env, run_id, "steer unsupported")
    assert (code, refused["error"]) == (1, "steer_unsupported")
    assert _steer_rows(acp_env, run_id) == []
    _interrupted(*_interrupt(acp_env, run_id), "operator")


def _observe_cli(db, count, argv):
    from romper.cli import main
    from romper.runs.adapters.stdio import FrameWriter

    original = FrameWriter.send

    def observe(writer, data, *args, **kwargs):
        if json.loads(data).get("id") == "fixture-request":
            with sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True) as conn:
                [total] = conn.execute(
                    "SELECT count(*) FROM events WHERE type = 'approval.requested'"
                ).fetchone()
            Path(count).write_text(str(total))
        return original(writer, data, *args, **kwargs)

    FrameWriter.send = observe
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(_observe_cli(sys.argv[1], sys.argv[2], sys.argv[3:]))
