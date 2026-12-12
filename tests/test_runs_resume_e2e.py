"""`romper run resume` and `romper run message` run another turn of a run.

A settled run that its last settle marked resumable goes back to queued with
one more turn. The daemon claims it, checks the checkout it left behind, and
starts a worker that resumes the same worker thread. Each turn gets its own
snapshot ref, and the prompt of a turn that has started is gone from the
store.
"""

import json
import sqlite3
import subprocess

from test_runs_core_e2e import (
    CLI_TIMEOUT_SECONDS,
    FIXTURE_TURNS_FILE,
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_args,
    _create_scratch_run,
    _git_store,
    _read_table_rows,
    _run_git,
    _run_id_args,
    _seed_hold_scratch_repo,
    _settle_for_cleanup,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_run_state,
)
from test_runs_daemon_e2e import _build_store, _held_daemon_lock

from romper.runs.audit import digest_text

pytest_plugins = ["test_runs_core_e2e"]

P1 = "SYNTHETIC-RESUME-FIRST-PROMPT"
P2 = "SYNTHETIC-RESUME-SECOND-PROMPT"


def _resume(
    runs_env: LocalRunsEnv,
    run_id: str,
    prompt: str,
    *extra: str,
    action: str = "resume",
) -> subprocess.CompletedProcess[str]:
    return runs_env.run_cli(
        "run",
        action,
        run_id,
        "--prompt",
        prompt,
        *extra,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )


def _completed_run(runs_env: LocalRunsEnv, prompt: str) -> dict[str, object]:
    created = _create_scratch_run(runs_env, prompt)
    assert created.returncode == 0, _cli_output(created)
    run = json.loads(created.stdout)
    assert run["state"] == "completed", run
    return run


def _shown(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    shown = runs_env.run_cli(
        "run", "show", run_id, "--local-root", str(runs_env.local_root), "--json"
    )
    assert shown.returncode == 0, _cli_output(shown)
    payload: dict[str, object] = json.loads(shown.stdout)
    return payload


def _fixture_turns(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    """What the worker of each turn recorded about itself, in its checkout."""
    path = runs_env.state_dir / "runs" / run_id / "worktree" / FIXTURE_TURNS_FILE
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_row(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    [row] = [
        row
        for row in _read_table_rows(runs_env.state_dir / "runs.sqlite3", "runs")
        if row["run_id"] == run_id
    ]
    return row


def _turn_rows(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM turns WHERE run_id = ? ORDER BY seq", (run_id,)
            )
        ]
    finally:
        conn.close()


def _snapshot_ref(runs_env: LocalRunsEnv, run_id: str, ref: str) -> str:
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    return _git_store(runs_env, snapshots_git, "rev-parse", ref).strip()


def _missing_ref(runs_env: LocalRunsEnv, run_id: str, ref: str) -> bool:
    """True when the snapshot store holds no such ref."""
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    probe = subprocess.run(
        ["git", "--git-dir", str(snapshots_git), "rev-parse", "--verify", ref],
        check=False,
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
    )
    return probe.returncode != 0


def _events(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    page = runs_env.run_cli(
        "run",
        "events",
        run_id,
        "--limit",
        "1000",
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert page.returncode == 0, _cli_output(page)
    events: list[dict[str, object]] = json.loads(page.stdout)["events"]
    return events


def test_resume_runs_a_second_turn_on_the_same_thread(
    runs_env: LocalRunsEnv,
) -> None:
    """A second turn runs on the thread the first one opened, gets its own
    snapshot with the first turn's as parent, and leaves `latest` on it."""
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])
    first_revision = str(first["revision_sha"])

    resumed = _resume(runs_env, run_id, P2, "--wait")
    assert resumed.returncode == 0, _cli_output(resumed)
    payload = json.loads(resumed.stdout)
    assert payload["state"] == "completed", payload
    assert payload["resumable"] is True, payload

    shown = _shown(runs_env, run_id)
    assert [
        (turn["seq"], turn["state"], turn["delivery"]) for turn in shown["turns"]
    ] == [
        (1, "completed", "initial"),
        (2, "completed", "resume"),
    ], shown
    turn_two = shown["turns"][1]
    assert turn_two["prompt"] == digest_text(P2), turn_two
    assert turn_two["snapshot_status"] == "verified", turn_two
    assert shown["last_verified_revision"] == {
        "turn_seq": 2,
        "revision_sha": turn_two["revision_sha"],
        "tree_sha": turn_two["tree_sha"],
    }, shown
    assert shown["revision_sha"] == turn_two["revision_sha"], shown

    # One ref per turn, chained, with latest on the newest.
    assert _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/1") == first_revision
    second_revision = _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/2")
    assert second_revision == turn_two["revision_sha"]
    assert _snapshot_ref(runs_env, run_id, "refs/romper/latest") == second_revision
    assert _snapshot_ref(runs_env, run_id, "refs/romper/snapshots/2^") == first_revision

    # The worker of turn 2 resumed the thread the worker of turn 1 started.
    turns = _fixture_turns(runs_env, run_id)
    assert [turn["turn"] for turn in turns] == [1, 2], turns
    assert [turn["opened_by"] for turn in turns] == ["start", "resume"], turns
    assert turns[0]["thread_id"] == turns[1]["thread_id"], turns
    assert turns[0]["input_sha256"] == digest_text(P1)["sha256"], turns
    assert turns[1]["input_sha256"] == digest_text(P2)["sha256"], turns
    assert turns[0]["pid"] != turns[1]["pid"], turns
    assert _run_row(runs_env, run_id)["adapter_thread_id"] == turns[0]["thread_id"]

    # The run says it started twice, and each turn reports its own input.
    events = _events(runs_env, run_id)
    started = [event for event in events if event["type"] == "run.started"]
    assert [event["payload"]["turn_seq"] for event in started] == [1, 2], started
    assert [event["payload"]["resumed"] for event in started] == [False, True], started
    messages = [event for event in events if event["type"] == "message.user"]
    assert [
        (event["payload"]["turn_seq"], event["payload"]["delivery"])
        for event in messages
    ] == [(1, "initial"), (2, "resume")], messages
    assert messages[1]["payload"]["prompt"] == digest_text(P2), messages

    # The raw text of a turn that has started is not in the store.
    assert [row["prompt"] for row in _turn_rows(runs_env, run_id)] == [None, None]


def test_message_on_a_settled_run_resumes_it(runs_env: LocalRunsEnv) -> None:
    """`message` on a settled run is the resume path, under its own name."""
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])

    sent = _resume(runs_env, run_id, P2, "--wait", action="message")
    assert sent.returncode == 0, _cli_output(sent)
    payload = json.loads(sent.stdout)
    assert payload["state"] == "completed", payload

    shown = _shown(runs_env, run_id)
    assert [(turn["seq"], turn["delivery"]) for turn in shown["turns"]] == [
        (1, "initial"),
        (2, "resume"),
    ], shown
    turns = _fixture_turns(runs_env, run_id)
    assert [turn["opened_by"] for turn in turns] == ["start", "resume"], turns


def test_resume_refuses_active_unknown_and_invalid_runs(
    runs_env: LocalRunsEnv,
) -> None:
    """A run somebody else is driving, a run that does not exist and an id
    that is not one are each refused without a turn being queued."""
    unknown = _resume(runs_env, "0123456789abcdef", P2)
    assert unknown.returncode == 1, _cli_output(unknown)
    assert json.loads(unknown.stdout)["error"] == "run_not_found", unknown.stdout

    invalid = _resume(runs_env, "../escape", P2)
    assert invalid.returncode == 1, _cli_output(invalid)
    assert json.loads(invalid.stdout)["error"] == "invalid_run_id", invalid.stdout

    _seed_hold_scratch_repo(runs_env)
    run_id = _start_background_run(runs_env, "SYNTHETIC-RESUME-ACTIVE")
    try:
        _wait_for_hold_ready(runs_env, run_id)
        # A message would queue behind the running turn (C6); a resume of a
        # run that is still active is refused.
        refused = _resume(runs_env, run_id, P2)
        assert refused.returncode == 1, _cli_output(refused)
        assert json.loads(refused.stdout)["error"] == "run_active", refused.stdout
        assert [row["seq"] for row in _turn_rows(runs_env, run_id)] == [1]
    finally:
        _settle_for_cleanup(runs_env, run_id)


def test_resume_refuses_a_run_that_cannot_be_resumed(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    """A run that settled without a revision to resume from is refused: the
    stored flag decides, and no turn is queued."""
    runs_env = unserved_runs_env
    _build_store(runs_env)
    with _held_daemon_lock(runs_env):
        created, run = _cli_payload(runs_env, _create_args(runs_env, P1))
        assert created.returncode == 0, _cli_output(created)
        run_id = str(run["run_id"])
        stopped, payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stopped.returncode == 0, _cli_output(stopped)
        assert (payload["state"], payload["resumable"]) == ("stopped", False), payload

        refused = _resume(runs_env, run_id, P2)
        assert refused.returncode == 1, _cli_output(refused)
        assert json.loads(refused.stdout)["error"] == "run_not_resumable", (
            refused.stdout
        )
        assert [row["seq"] for row in _turn_rows(runs_env, run_id)] == [1]


def test_resume_and_message_refuse_without_a_daemon(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    """With no daemon to claim it, a resumed turn would sit in the store
    forever, so both commands refuse and write nothing."""
    runs_env = unserved_runs_env
    daemon = run_daemon(runs_env.local_root, runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])
    assert daemon.stop() == 0, daemon.output()

    before = _run_row(runs_env, run_id)
    for action in ("resume", "message"):
        refused = _resume(runs_env, run_id, P2, action=action)
        assert refused.returncode == 1, (action, _cli_output(refused))
        assert json.loads(refused.stdout)["error"] == "daemon_unavailable", (
            refused.stdout
        )
    assert [row["seq"] for row in _turn_rows(runs_env, run_id)] == [1]
    assert _run_row(runs_env, run_id) == before
    assert _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)["state"] == (
        "completed"
    )


def test_resume_fails_closed_when_the_settled_worktree_changed(
    runs_env: LocalRunsEnv,
) -> None:
    """A checkout that changed after the run settled is never resumed: the
    launch fails closed, the revision the first turn verified stays, and no
    worker runs. The rule lives in the code this slice adds, so mutation M5
    is its first-failing evidence."""
    first = _completed_run(runs_env, P1)
    run_id = str(first["run_id"])
    worktree = runs_env.state_dir / "runs" / run_id / "worktree"
    (worktree / "tamper.txt").write_text("edited after the run settled\n", "utf-8")

    refused = _resume(runs_env, run_id, P2, "--wait")
    assert refused.returncode == 1, _cli_output(refused)
    assert json.loads(refused.stdout)["error"] == "worktree_changed", refused.stdout

    shown = _shown(runs_env, run_id)
    assert (shown["state"], shown["resumable"]) == ("failed", False), shown
    assert shown["revision_sha"] == first["revision_sha"], shown
    assert [
        (turn["seq"], turn["state"], turn["reason"]) for turn in shown["turns"]
    ] == [
        (1, "completed", None),
        (2, "failed", "worktree_changed"),
    ], shown
    # Nothing was published for the turn that never started.
    assert (
        _snapshot_ref(runs_env, run_id, "refs/romper/latest") == (first["revision_sha"])
    )
    assert _missing_ref(runs_env, run_id, "refs/romper/snapshots/2")
    assert [turn["turn"] for turn in _fixture_turns(runs_env, run_id)] == [1]


def test_turn_start_can_reply_in_progress(runs_env: LocalRunsEnv) -> None:
    marker = "fixture-early-turn-reply.txt"
    (runs_env.scratch_repo / marker).touch()
    _run_git(runs_env.scratch_repo, "add", marker, ceiling=runs_env.local_root)
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "-qm",
        "Seed an early reply",
        ceiling=runs_env.local_root,
    )

    completed = _completed_run(runs_env, P1)

    assert completed["state"] == "completed"
    assert [
        event["type"] for event in _events(runs_env, str(completed["run_id"]))
    ].count("message.assistant") == 1
