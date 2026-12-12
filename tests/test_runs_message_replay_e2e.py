"""`--idempotency-key` makes one message, steer or resume replayable.

A command that carries a key looks the key up before any state rule: the same
key with the same request returns the turn or steer the first call made, as it
stands now, and applies no second transition; the same key with another
request is refused. A key belongs to one actor and one run, and the raw prompt
stays out of every reply and every audit record.
"""

import sqlite3
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _assert_one_fixture_launch,
    _cli_output,
    _cli_payload,
    _fixture_observer_launcher,
    _read_audit_records,
    _wait_for_observer_line,
)
from test_runs_queue_e2e import (
    _gated,
    _gated_run,
    _release_turn,
    _seed_gate,
    _settled,
    _start,
)
from test_runs_resume_e2e import P1, P2, _completed_run, _shown, _turn_rows
from test_runs_steer_e2e import _logged_steers, _steer_rows

from romper.runs import RunError
from romper.runs.audit import digest_text
from romper.runs.layout import RunsLayout
from romper.runs.manager import _replay_key
from romper.runs.store import LOCAL_CLI_ACTOR, RunStore
from romper.runs.transitions import Action
from romper.usage.model import utc_now

pytest_plugins = ["test_runs_core_e2e"]

P3 = "SYNTHETIC-REPLAY-THIRD-PROMPT"
KEY = "synthetic-replay-key-1"
BAD_KEY = "synthetic replay key"


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemons."""
    return unserved_runs_env


def _args(
    runs_env: LocalRunsEnv, action: str, run_id: str, prompt: str, *extra: str
) -> list[str]:
    return [
        "run",
        action,
        run_id,
        "--prompt",
        prompt,
        *extra,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    ]


def _keyed(
    runs_env: LocalRunsEnv,
    action: str,
    run_id: str,
    prompt: str,
    *extra: str,
    key: str = KEY,
) -> tuple[object, dict[str, object]]:
    """One message, steer or resume request that carries an idempotency key."""
    return _cli_payload(
        runs_env,
        _args(runs_env, action, run_id, prompt, "--idempotency-key", key, *extra),
    )


def _key_rows(runs_env: LocalRunsEnv) -> list[dict[str, object]]:
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM message_keys ORDER BY run_id, actor, key"
            )
        ]
    finally:
        conn.close()


def _turn_seqs(runs_env: LocalRunsEnv, run_id: str) -> list[int]:
    return [int(row["seq"]) for row in _turn_rows(runs_env, run_id)]


def test_message_replay_returns_the_same_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A second message with the same key and the same prompt returns the turn
    the first one queued. One turn row, one key row and one worker launch: the
    replay applies no transition of its own."""
    observer = tmp_path / "launches.jsonl"
    _start(run_daemon, runs_env, launcher=_fixture_observer_launcher(observer))
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    first, queued = _keyed(runs_env, "message", run_id, P2)
    assert first.returncode == 0, _cli_output(first)
    assert queued["turn"] == {"seq": 2, "state": "queued", "delivery": "queue"}, queued

    replay, replayed = _keyed(runs_env, "message", run_id, P2)
    assert replay.returncode == 0, _cli_output(replay)
    assert replayed == queued, (queued, replayed)
    assert P2 not in replay.stdout and P2 not in replay.stderr

    assert _turn_seqs(runs_env, run_id) == [1, 2]
    [key_row] = _key_rows(runs_env)
    assert (
        key_row["actor"],
        key_row["run_id"],
        key_row["key"],
        key_row["action"],
        key_row["target_seq"],
    ) == ("local-cli", run_id, KEY, "message", 2), key_row
    _assert_one_fixture_launch(observer, run_dir=runs_env.state_dir / "runs" / run_id)

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert P2 not in raw_audit
    assert KEY not in raw_audit
    messages = [record for record in records if record.get("action") == "message"]
    assert [
        (
            record.get("outcome"),
            record.get("run_id"),
            record.get("idempotency_key"),
            record.get("prompt"),
        )
        for record in messages
    ] == [("requested", run_id, digest_text(KEY), digest_text(P2))] * 2, messages

    _release_turn(runs_env, run_id)
    assert _settled(runs_env, run_id)["state"] == "completed"


def test_resume_replay_after_the_run_became_active_returns_the_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A resume replay returns its turn once the run is active again, where a
    fresh resume refuses `run_active`: the key lookup comes before the state
    rule, so a replay never refuses on the run's state."""
    first_daemon = _start(run_daemon, runs_env)
    run_id = str(_completed_run(runs_env, P1)["run_id"])
    assert first_daemon.stop() == 0, first_daemon.output()

    _, observer, release = _gated(run_daemon, runs_env, tmp_path, "hold_claims")
    resumed, queued = _keyed(runs_env, "resume", run_id, P2)
    assert resumed.returncode == 0, _cli_output(resumed)
    assert queued["turn"] == {"seq": 2, "state": "queued", "delivery": "resume"}, queued
    _wait_for_observer_line(observer, {"fault": "hold_claims", "run_id": run_id})
    assert _shown(runs_env, run_id)["state"] == "queued"

    fresh, refused = _cli_payload(runs_env, _args(runs_env, "resume", run_id, P2))
    assert (fresh.returncode, refused.get("error")) == (1, "run_active"), refused

    replay, replayed = _keyed(runs_env, "resume", run_id, P2)
    assert replay.returncode == 0, _cli_output(replay)
    assert replayed["turn"] == queued["turn"], (queued, replayed)
    assert _turn_seqs(runs_env, run_id) == [1, 2]
    assert len(_key_rows(runs_env)) == 1

    release.write_text("go\n", encoding="utf-8")
    assert _settled(runs_env, run_id)["state"] == "completed"


def test_steer_replay_after_the_turn_ended_returns_the_steer_state(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A steer replay waits like the first call and exits by its steer's
    state, even once the turn that took it has ended, where a fresh steer
    refuses `run_not_active`. The worker sees the steer once."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    first, steered = _keyed(runs_env, "steer", run_id, P2)
    assert first.returncode == 0, _cli_output(first)
    assert steered["steer"] == {"seq": 1, "state": "delivered", "reason": None}, steered

    _release_turn(runs_env, run_id)
    assert _settled(runs_env, run_id)["state"] == "completed"

    fresh, refused = _cli_payload(runs_env, _args(runs_env, "steer", run_id, P2))
    assert (fresh.returncode, refused.get("error")) == (1, "run_not_active"), refused

    replay, replayed = _keyed(runs_env, "steer", run_id, P2)
    assert replay.returncode == 0, _cli_output(replay)
    assert replayed == steered, (steered, replayed)
    assert P2 not in replay.stdout and P2 not in replay.stderr
    assert len(_steer_rows(runs_env, run_id)) == 1
    assert len(_logged_steers(runs_env, run_id)) == 1
    [key_row] = _key_rows(runs_env)
    assert (key_row["action"], key_row["target_seq"]) == ("steer", 1), key_row


def test_message_key_conflict_is_refused(runs_env: LocalRunsEnv, run_daemon) -> None:
    """The same key with another prompt is a different request, so it is
    refused and changes nothing."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    first, queued = _keyed(runs_env, "message", run_id, P2)
    assert first.returncode == 0, _cli_output(first)
    assert queued["turn"]["seq"] == 2, queued

    conflict, refused = _keyed(runs_env, "message", run_id, P3)
    assert (conflict.returncode, refused.get("error")) == (
        1,
        "idempotency_conflict",
    ), refused
    assert refused.get("run_id") == run_id, refused
    for text in (P2, P3):
        assert text not in conflict.stdout and text not in conflict.stderr

    assert _turn_seqs(runs_env, run_id) == [1, 2]
    assert len(_key_rows(runs_env)) == 1


def test_one_key_cannot_name_two_actions(runs_env: LocalRunsEnv, run_daemon) -> None:
    """A key bound to a message names no other action, not even with the same
    prompt: steer, `message --delivery steer` and resume are each refused
    `idempotency_conflict`, and resume is refused on the key before the run's
    state could refuse it."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    first, _ = _keyed(runs_env, "message", run_id, P2)
    assert first.returncode == 0, _cli_output(first)

    for action, extra in (
        ("steer", ()),
        ("message", ("--delivery", "steer")),
        ("resume", ()),
    ):
        result, refused = _keyed(runs_env, action, run_id, P2, *extra)
        assert (result.returncode, refused.get("error")) == (
            1,
            "idempotency_conflict",
        ), (action, extra, refused)

    assert _steer_rows(runs_env, run_id) == []
    assert _turn_seqs(runs_env, run_id) == [1, 2]
    assert len(_key_rows(runs_env)) == 1


def test_message_keys_are_scoped_per_run(runs_env: LocalRunsEnv, run_daemon) -> None:
    """The same key on another run is a new request: each run keeps its own
    key row and gets its own turn."""
    _start(run_daemon, runs_env)
    other_run = str(_completed_run(runs_env, P1)["run_id"])
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    first, queued = _keyed(runs_env, "message", run_id, P2)
    assert first.returncode == 0, _cli_output(first)
    assert queued["turn"] == {"seq": 2, "state": "queued", "delivery": "queue"}, queued

    second, other_queued = _keyed(runs_env, "message", other_run, P2)
    assert second.returncode == 0, _cli_output(second)
    assert other_queued["run_id"] == other_run, other_queued
    assert other_queued["turn"] == {
        "seq": 2,
        "state": "queued",
        "delivery": "resume",
    }, other_queued

    assert [
        (row["run_id"], row["key"], row["action"], row["target_seq"])
        for row in _key_rows(runs_env)
    ] == sorted(
        [(run_id, KEY, "message", 2), (other_run, KEY, "message", 2)],
        key=lambda row: row[0],
    )


def test_an_invalid_idempotency_key_is_refused_and_recorded(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A key that is not printable non-whitespace ASCII is refused for every
    action, nothing is stored, and the audit holds the refusal with the key as
    a digest."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    for action in ("message", "steer", "resume"):
        result, refused = _keyed(runs_env, action, run_id, P2, key=BAD_KEY)
        assert (result.returncode, refused.get("error")) == (
            1,
            "invalid_idempotency_key",
        ), (action, refused)

    assert _key_rows(runs_env) == []
    assert _turn_seqs(runs_env, run_id) == [1]
    assert _steer_rows(runs_env, run_id) == []

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert BAD_KEY not in raw_audit
    assert P2 not in raw_audit
    denied = [record for record in records if record.get("outcome") == "denied"]
    assert [
        (record.get("action"), record.get("reason"), record.get("idempotency_key"))
        for record in denied
    ] == [
        (action, "invalid_idempotency_key", digest_text(BAD_KEY))
        for action in ("message", "steer", "resume")
    ], denied


def test_a_message_without_a_key_stores_no_key_row(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """The key is optional: without one a message queues its turn and the
    replay table stays empty, so every later request is a new one."""
    _start(run_daemon, runs_env)
    _seed_gate(runs_env)
    run_id = _gated_run(runs_env)

    for seq in (2, 3):
        result, payload = _cli_payload(runs_env, _args(runs_env, "message", run_id, P2))
        assert result.returncode == 0, _cli_output(result)
        assert payload["turn"]["seq"] == seq, payload
    assert _key_rows(runs_env) == []
    assert _turn_seqs(runs_env, run_id) == [1, 2, 3]


def test_a_replay_is_judged_on_the_state_its_own_transaction_read(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A replay is answered only once its caller may still ask for it.

    The key is looked up inside the write transaction, and `check_state` is
    what a remote caller is judged by there, because the scope a turn needs
    depends on the run's state and a run settles while a request is in
    flight. So the check comes first: a token that has lost the scope the run
    now needs is refused, where before it was handed the turn its key named.
    """
    _start(run_daemon, runs_env)
    run_id = str(_completed_run(runs_env, P1)["run_id"])
    first, queued = _keyed(runs_env, "resume", run_id, P2)
    assert first.returncode == 0, _cli_output(first)
    assert _settled(runs_env, run_id)["state"] == "completed"

    layout = RunsLayout.local(runs_env.local_root)
    asked: list[str] = []

    def check_state(state: str) -> None:
        asked.append(str(state))
        raise RunError("insufficient_scope", "this token may not ask for that")

    try:
        with pytest.raises(RunError) as refusal:
            RunStore(layout).queue_turn(
                run_id=run_id,
                action=Action.RESUME,
                prompt=P2,
                prompt_digest=digest_text(P2),
                created_at=utc_now().isoformat(),
                replay=_replay_key(
                    action=Action.RESUME.value,
                    run_id=run_id,
                    prompt=P2,
                    idempotency_key=KEY,
                    actor=LOCAL_CLI_ACTOR,
                ),
                check_state=check_state,
            )
    finally:
        layout.close()

    assert refusal.value.code == "insufficient_scope"
    assert asked == ["completed"], asked
    # The refusal changed nothing: the key still names the one turn it did.
    assert _turn_seqs(runs_env, run_id) == [1, 2]
    assert len(_key_rows(runs_env)) == 1
    assert _shown(runs_env, run_id)["turns"][-1]["seq"] == queued["turn"]["seq"]
