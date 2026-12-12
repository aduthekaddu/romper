"""Run a configured NDJSON worker through the CLI and daemon."""

import hashlib
import json
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_payload,
    _create_args,
    _git_store,
    _read_table_rows,
    _wait_for_run_state,
)
from test_runs_queue_e2e import _queue, _release_turn, _settled, _start, _worktree
from test_runs_resume_e2e import _events, _resume, _run_row, _snapshot_ref
from test_runs_sandbox_e2e import _add_sandbox_config
from test_runs_steer_e2e import _steer, _steer_rows

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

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


def test_oneshot_resume_passes_the_stored_session_key(oneshot_env):
    run_id = _create(oneshot_env, "first", "--wait")
    assert _run_row(oneshot_env, run_id)["adapter_thread_id"] == SESSION
    resumed = _resume(oneshot_env, run_id, "second", "--wait")
    assert resumed.returncode == 0, resumed.stdout
    first, second = _fixture_log(oneshot_env, run_id)
    assert (first["session_arg"], second["session_arg"]) == ("", SESSION)
    assert second["prompt_sha256"] == hashlib.sha256(b"second").hexdigest()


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


@pytest.mark.parametrize("mode", [0o720, 0o702], ids=["group", "other"])
def test_generic_cli_refuses_a_group_writable_command(unserved_runs_env, mode):
    _configure(unserved_runs_env, mode=mode)
    _refused(unserved_runs_env, "agent_not_ready", "binary_mismatch")


def test_generic_cli_refuses_a_digest_mismatch(unserved_runs_env):
    _configure(unserved_runs_env, mismatch=True)
    _refused(unserved_runs_env, "agent_not_ready", "binary_mismatch")


def test_unparsable_frame_fails_the_turn_with_worker_protocol_error(oneshot_env):
    run_id = _create(oneshot_env, "malformed")
    settled = _settled(oneshot_env, run_id)
    assert settled["state"] == "failed"
    assert settled["turns"][0]["reason"] == "worker_protocol_error"
