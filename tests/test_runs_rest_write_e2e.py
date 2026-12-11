"""The run service's write routes, over a real socket.

A mutation over REST is the same mutation the command line makes: one audit
record before anything happens, one operation function, one store transaction.
What is new here is that no route waits. A create answers with the queued run, a
steer with the steer it committed, and an interrupt or a stop with the state the
request left behind, so a client learns the rest from the events it reads.

The replay key is the token's own: `idempotency_keys` and `message_keys` are
keyed by the actor, so one client's key never reaches another client's run.
"""

import hashlib
import json

from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    _cli_output,
    _read_audit_records,
    _read_table_rows,
    _wait_for_run_state,
)
from test_runs_queue_e2e import _gated_run, _release_turn, _seed_gate
from test_runs_rest_read_e2e import RestService
from test_runs_resume_e2e import _completed_run

from romper.runs import MAX_IDEMPOTENCY_KEY_LENGTH
from romper.runs.server import MAX_REQUEST_BYTES
from romper.runs.tokens import (
    SCOPE_CREATE,
    SCOPE_READ,
    SCOPE_STEER,
    SCOPE_STOP,
)

pytest_plugins = ["test_runs_core_e2e", "test_runs_rest_read_e2e"]

WRITER = (SCOPE_READ, SCOPE_CREATE, SCOPE_STEER, SCOPE_STOP)
PROMPT = "SYNTHETIC-REST-WRITE-PROMPT"
# What one chunk of a body with no length holds, when a test sends one.
CHUNK_BYTES = 16 * 1024


# A run id of the right shape that no run of this root has, and one that is
# not a run id at all.
UNKNOWN_RUN_ID = "0123456789abcdef"
MALFORMED_RUN_ID = "not a run id"
# Every mutation of one named run, as a client sends it.
_MUTATIONS = (
    ("stop", lambda rest, bearer, run_id: rest.post(f"/v1/runs/{run_id}/stop", bearer)),
    (
        "interrupt",
        lambda rest, bearer, run_id: rest.post(f"/v1/runs/{run_id}/interrupt", bearer),
    ),
    (
        "message",
        lambda rest, bearer, run_id: rest.post(
            f"/v1/runs/{run_id}/messages", bearer, json={"prompt": PROMPT}
        ),
    ),
    (
        "steer",
        lambda rest, bearer, run_id: rest.post(
            f"/v1/runs/{run_id}/messages",
            bearer,
            json={"prompt": PROMPT, "delivery": "steer"},
        ),
    ),
    (
        "resume",
        lambda rest, bearer, run_id: rest.post(
            f"/v1/runs/{run_id}/resume", bearer, json={"prompt": PROMPT}
        ),
    ),
)


def _digest(text: str) -> dict[str, object]:
    """One string as an audit record holds it when it is a caller's own."""
    raw = text.encode("utf-8")
    return {"length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _create_body(prompt: str = PROMPT) -> dict[str, str]:
    return {"repo": "scratch", "agent": "codex", "prompt": prompt}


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


def test_create_over_rest_completes_one_run(rest: RestService) -> None:
    bearer = rest.bearer(scopes=WRITER)
    records_before = len(_audit(rest)[1])

    created = rest.post("/v1/runs", bearer, json=_create_body())

    assert created.status_code == 201, created.text
    run = created.json()
    run_id = str(run["run_id"])
    assert run["state"] == "queued", run
    assert run["repo"] == "scratch"
    # The reply is the run as the request committed it, not a later read.
    assert "turns" not in run and "events" not in run

    settled = _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert settled["state"] == "completed", settled
    assert settled["snapshot_status"] == "verified", settled

    raw, records = _audit(rest)
    assert PROMPT not in raw
    [record] = [
        one for one in records[records_before:] if one.get("action") == "create"
    ]
    assert record["outcome"] == "requested"
    assert record["actor"] == "token:proof-client"
    assert record["transport"] == "rest"
    assert record["repo"] == "scratch"
    assert set(record["prompt"]) == {"length", "sha256"}

    # The run is readable through the route that reads one.
    assert rest.get(f"/v1/runs/{run_id}", bearer).json()["run_id"] == run_id


def test_replayed_key_returns_the_same_run_and_starts_no_second_worker(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=WRITER)
    first = rest.post("/v1/runs", bearer, json=_create_body(), key="rest-replay-1")
    assert first.status_code == 201, first.text
    run_id = str(first.json()["run_id"])

    second = rest.post("/v1/runs", bearer, json=_create_body(), key="rest-replay-1")

    assert second.status_code == 200, second.text
    assert second.json()["run_id"] == run_id
    assert [row["run_id"] for row in _runs(rest)] == [run_id]
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert _worktrees(rest) == [run_id]


def test_key_with_a_different_payload_gets_409(rest: RestService) -> None:
    bearer = rest.bearer(scopes=WRITER)
    first = rest.post("/v1/runs", bearer, json=_create_body(), key="rest-conflict-1")
    assert first.status_code == 201, first.text
    run_id = str(first.json()["run_id"])

    conflict = rest.post(
        "/v1/runs",
        bearer,
        json=_create_body("SYNTHETIC-REST-OTHER-PROMPT"),
        key="rest-conflict-1",
    )

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "idempotency_conflict"
    assert [row["run_id"] for row in _runs(rest)] == [run_id]
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_a_token_key_is_its_own_and_the_cli_key_is_separate(
    rest: RestService,
) -> None:
    """Replay keys are keyed by the actor, so the same text from the command
    line and from a token names two runs, and neither replays the other's."""
    bearer = rest.bearer(scopes=WRITER)
    from_cli = rest.env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        PROMPT,
        "--idempotency-key",
        "shared-key",
        "--config",
        str(rest.env.config_path),
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )
    assert from_cli.returncode == 0, _cli_output(from_cli)
    cli_run = str(json.loads(from_cli.stdout)["run_id"])

    from_token = rest.post("/v1/runs", bearer, json=_create_body(), key="shared-key")
    assert from_token.status_code == 201, from_token.text
    token_run = str(from_token.json()["run_id"])
    assert token_run != cli_run

    again = rest.post("/v1/runs", bearer, json=_create_body(), key="shared-key")
    assert again.status_code == 200, again.text
    assert again.json()["run_id"] == token_run

    assert sorted(row["run_id"] for row in _runs(rest)) == sorted({cli_run, token_run})
    for run_id in (cli_run, token_run):
        _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_create_without_the_create_scope_gets_403_and_writes_no_row(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=(SCOPE_READ, SCOPE_STEER, SCOPE_STOP))
    runs_before = _runs(rest)
    worktrees_before = _worktrees(rest)

    refused = rest.post("/v1/runs", bearer, json=_create_body())

    assert refused.status_code == 403, refused.text
    assert refused.json()["error"] == "insufficient_scope"
    assert _runs(rest) == runs_before
    assert _worktrees(rest) == worktrees_before
    # The refusal is recorded, with the prompt as a digest and nothing else.
    raw, records = _audit(rest)
    assert PROMPT not in raw
    denied = records[-1]
    assert denied["outcome"] == "denied"
    assert denied["reason"] == "insufficient_scope"
    assert denied["actor"] == "token:proof-client"

    # A token whose repository is not this one is refused the same way.
    foreign = rest.bearer("other-client", scopes=WRITER, repos=("other",))
    elsewhere = rest.post("/v1/runs", foreign, json=_create_body())
    assert elsewhere.status_code == 403, elsewhere.text
    assert elsewhere.json()["error"] == "repo_not_allowed"
    assert _runs(rest) == runs_before


def test_rest_create_audits_before_it_writes(rest: RestService) -> None:
    """With the audit log unwritable the create is refused and nothing at all
    happens: no run row, no worktree, and no byte appended anywhere."""
    bearer = rest.bearer(scopes=WRITER)
    runs_before = _runs(rest)
    worktrees_before = _worktrees(rest)
    audit = rest.env.audit_log
    saved = audit.read_bytes() if audit.exists() else None
    sentinel = rest.env.local_root.parent / "audit-sentinel.txt"
    sentinel.write_text("SYNTHETIC-AUDIT-SENTINEL-UNCHANGED\n", encoding="utf-8")
    sentinel.chmod(0o600)
    before = sentinel.read_bytes()

    audit.parent.mkdir(mode=0o700, exist_ok=True)
    audit.unlink(missing_ok=True)
    audit.symlink_to(sentinel)
    try:
        refused = rest.post("/v1/runs", bearer, json=_create_body())
    finally:
        audit.unlink()
        if saved is not None:
            audit.write_bytes(saved)
            audit.chmod(0o600)

    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "error": "audit_unavailable",
        "message": "audit log could not be written safely",
    }
    assert sentinel.read_bytes() == before
    assert _runs(rest) == runs_before
    assert _worktrees(rest) == worktrees_before


def test_a_mutation_of_a_run_the_host_has_not_got_is_recorded(
    rest: RestService,
) -> None:
    """Every mutating request leaves a record, the ones with no run too.

    An unknown id and a malformed one are both refusals of the request, so
    each writes a denied record before it is answered. The record names no
    repository, because a run the host has not got belongs to none, and a
    malformed id is a caller's own string, so it is recorded as a digest.
    """
    bearer = rest.bearer(scopes=WRITER)
    records_before = len(_audit(rest)[1])

    for run_id, expected in ((UNKNOWN_RUN_ID, 404), (MALFORMED_RUN_ID, 400)):
        for action, send in _MUTATIONS:
            refused = send(rest, bearer, run_id)
            assert refused.status_code == expected, (action, run_id, refused.text)

    written = _audit(rest)[1][records_before:]
    assert [record["action"] for record in written] == [
        action for _ in range(2) for action, _send in _MUTATIONS
    ]
    unknown = written[: len(_MUTATIONS)]
    malformed = written[len(_MUTATIONS) :]
    for record in written:
        assert record["outcome"] == "denied", record
        assert record["actor"] == "token:proof-client", record
        assert record["transport"] == "rest", record
        assert "repo" not in record, record
    for record in unknown:
        assert record["reason"] == "run_not_found", record
        assert record["run_id"] == UNKNOWN_RUN_ID, record
    for record in malformed:
        assert record["reason"] == "invalid_run_id", record
        assert record["run_id"] == _digest(MALFORMED_RUN_ID), record
    assert MALFORMED_RUN_ID not in _audit(rest)[0]


def test_message_queues_a_turn_and_resume_restarts_a_settled_run(
    rest: RestService,
) -> None:
    bearer = rest.bearer(scopes=WRITER)
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-MESSAGE-FIRST")["run_id"])

    queued = rest.post(
        f"/v1/runs/{run_id}/messages",
        bearer,
        json={"prompt": "SYNTHETIC-REST-MESSAGE-SECOND"},
    )

    assert queued.status_code == 200, queued.text
    body = queued.json()
    assert body["run_id"] == run_id
    assert body["turn"] == {"seq": 2, "state": "queued", "delivery": "resume"}
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)

    resumed = rest.post(
        f"/v1/runs/{run_id}/resume",
        bearer,
        json={"prompt": "SYNTHETIC-REST-MESSAGE-THIRD"},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["turn"]["seq"] == 3
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)

    # A prompt is required, and a field the route does not take is refused.
    for body, code in (
        ({}, "invalid_request"),
        ({"prompt": "x", "wait": "true"}, "invalid_request"),
        ({"prompt": "x", "delivery": "later"}, "invalid_delivery"),
    ):
        refused = rest.post(f"/v1/runs/{run_id}/messages", bearer, json=body)
        assert refused.status_code == 400, (body, refused.text)
        assert refused.json()["error"] == code, body


def test_steer_returns_at_once_with_a_pending_steer(rest: RestService) -> None:
    """The route answers with the steer its own transaction committed, so it
    never waits for the worker the way `romper run steer` does."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        steered = rest.post(
            f"/v1/runs/{run_id}/messages",
            bearer,
            json={"prompt": "SYNTHETIC-REST-STEER", "delivery": "steer"},
        )
        assert steered.status_code == 200, steered.text
        assert steered.json() == {
            "run_id": run_id,
            "steer": {"seq": 1, "state": "pending", "reason": None},
        }
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_interrupt_and_stop_answer_with_the_state_they_left(
    rest: RestService,
) -> None:
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    first = _gated_run(rest.env)
    try:
        interrupted = rest.post(f"/v1/runs/{first}/interrupt", bearer)
        assert interrupted.status_code == 200, interrupted.text
        # The state this request left, not the one the worker reaches: the
        # route answers from its own transaction, while the turn is still
        # being interrupted, and never waits for the settle the way
        # `romper run interrupt` does.
        assert interrupted.json()["turn"] == {
            "seq": 1,
            "state": "interrupting",
            "reason": None,
        }, interrupted.text
    finally:
        _release_turn(rest.env, first)
    _wait_for_run_state(rest.env, first, TERMINAL_RUN_STATES)

    second = _gated_run(rest.env)
    try:
        stopped = rest.post(f"/v1/runs/{second}/stop", bearer)
        assert stopped.status_code == 200, stopped.text
        left = stopped.json()
        assert (left["state"], left["finished_at"]) == ("stopping", None), left
    finally:
        _release_turn(rest.env, second)
    _wait_for_run_state(rest.env, second, TERMINAL_RUN_STATES)


def test_a_write_route_refuses_a_token_without_its_scope(rest: RestService) -> None:
    reader = rest.bearer(scopes=(SCOPE_READ,))
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-WRITE-SCOPE")["run_id"])
    turns_before = _read_table_rows(rest.env.state_dir / "runs.sqlite3", "turns")

    for path, body in (
        (f"/v1/runs/{run_id}/messages", {"prompt": PROMPT}),
        (f"/v1/runs/{run_id}/resume", {"prompt": PROMPT}),
        (f"/v1/runs/{run_id}/interrupt", None),
        (f"/v1/runs/{run_id}/stop", None),
    ):
        refused = rest.post(path, reader, json=body)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["error"] == "insufficient_scope", path

    assert (
        _read_table_rows(rest.env.state_dir / "runs.sqlite3", "turns") == turns_before
    )


def test_body_over_the_limit_gets_413(rest: RestService) -> None:
    bearer = rest.bearer(scopes=WRITER)
    runs_before = _runs(rest)
    body = json.dumps(_create_body("x" * MAX_REQUEST_BYTES)).encode("utf-8")
    assert len(body) > MAX_REQUEST_BYTES

    refused = rest.post(
        "/v1/runs",
        bearer,
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert refused.status_code == 413, refused.text
    assert refused.content == b""
    assert _runs(rest) == runs_before

    # A prompt inside the body limit but past the prompt bound is the
    # operation's own refusal, with a code.
    long_prompt = rest.post(
        "/v1/runs", bearer, json=_create_body("y" * (64 * 1024 + 1))
    )
    assert long_prompt.status_code == 400, long_prompt.text
    assert long_prompt.json()["error"] == "prompt_too_long"
    assert _runs(rest) == runs_before


def test_wrong_content_type_gets_415(rest: RestService) -> None:
    bearer = rest.bearer(scopes=WRITER)
    runs_before = _runs(rest)

    for content_type in ("text/plain", "application/x-www-form-urlencoded", ""):
        refused = rest.post(
            "/v1/runs",
            bearer,
            content=json.dumps(_create_body()).encode("utf-8"),
            headers={"Content-Type": content_type},
        )
        assert refused.status_code == 415, (content_type, refused.text)
        assert refused.content == b"", content_type

    assert _runs(rest) == runs_before
    # The control: the same bytes with the one type the route takes are read.
    accepted = rest.post(
        "/v1/runs",
        bearer,
        content=json.dumps(_create_body()).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert accepted.status_code == 201, accepted.text
    _wait_for_run_state(rest.env, str(accepted.json()["run_id"]), TERMINAL_RUN_STATES)


def test_body_idempotency_key_field_gets_400(rest: RestService) -> None:
    """The header is the only place a replay key comes from, so a body that
    names one is refused instead of being quietly ignored."""
    bearer = rest.bearer(scopes=WRITER)
    runs_before = _runs(rest)

    refused = rest.post(
        "/v1/runs", bearer, json={**_create_body(), "idempotency_key": "body-key"}
    )

    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == "invalid_request"
    assert _runs(rest) == runs_before

    # A key the store would not take is the key's own refusal, and two headers
    # are the request's.
    too_long = rest.post(
        "/v1/runs",
        bearer,
        json=_create_body(),
        key="k" * (MAX_IDEMPOTENCY_KEY_LENGTH + 1),
    )
    assert too_long.status_code == 400, too_long.text
    assert too_long.json()["error"] == "invalid_idempotency_key"

    twice = rest.client.post(
        "/v1/runs",
        json=_create_body(),
        headers=[
            ("authorization", f"Bearer {bearer}"),
            ("idempotency-key", "one"),
            ("idempotency-key", "two"),
        ],
    )
    assert twice.status_code == 400, twice.text
    assert twice.json()["error"] == "invalid_request"
    assert _runs(rest) == runs_before


def test_a_bodiless_route_refuses_a_body(rest: RestService) -> None:
    """`interrupt` and `stop` read nothing from the request, so a body is the
    caller's mistake and not a field the route quietly dropped."""
    bearer = rest.bearer(scopes=WRITER)
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-BODILESS")["run_id"])

    for route in ("interrupt", "stop"):
        refused = rest.post(f"/v1/runs/{run_id}/{route}", bearer, json={"prompt": "x"})
        assert refused.status_code == 400, (route, refused.text)
        assert refused.json()["error"] == "invalid_request", route
        # The control: the same route with no body reaches the run's own state.
        control = rest.post(f"/v1/runs/{run_id}/{route}", bearer)
        assert control.json().get("error") != "invalid_request", (
            route,
            control.text,
        )


def test_a_chunked_body_over_the_limit_gets_413(rest: RestService) -> None:
    """A client may send a body with no `Content-Length`, so the read itself is
    bounded. The header and the read are two rungs: a length a client sent is a
    claim, and the bytes it then sends are the fact."""
    bearer = rest.bearer(scopes=WRITER)
    runs_before = _runs(rest)

    def chunks():
        for _ in range(MAX_REQUEST_BYTES // CHUNK_BYTES + 2):
            yield b"x" * CHUNK_BYTES

    refused = rest.client.post(
        "/v1/runs",
        content=chunks(),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
    )

    assert refused.status_code == 413, refused.text
    assert refused.content == b""
    assert _runs(rest) == runs_before


def test_a_turn_key_belongs_to_the_caller_that_sent_it(rest: RestService) -> None:
    """`message_keys` is keyed by the actor as well, so one key from the
    command line and from a token queues two turns of the same run, and each
    replays only its own."""
    bearer = rest.bearer(scopes=WRITER)
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-TURN-KEY")["run_id"])
    prompt = "SYNTHETIC-REST-TURN-KEY-TOKEN"

    from_cli = rest.env.run_cli(
        "run",
        "message",
        run_id,
        "--prompt",
        "SYNTHETIC-REST-TURN-KEY-CLI",
        "--idempotency-key",
        "shared-turn-key",
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )
    assert from_cli.returncode == 0, _cli_output(from_cli)
    cli_seq = json.loads(from_cli.stdout)["turn"]["seq"]
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)

    queued = rest.post(
        f"/v1/runs/{run_id}/messages",
        bearer,
        json={"prompt": prompt},
        key="shared-turn-key",
    )
    assert queued.status_code == 200, queued.text
    token_seq = queued.json()["turn"]["seq"]
    assert token_seq != cli_seq
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)

    # The token's own key replays the turn it queued, settled run and all.
    again = rest.post(
        f"/v1/runs/{run_id}/messages",
        bearer,
        json={"prompt": prompt},
        key="shared-turn-key",
    )
    assert again.status_code == 200, again.text
    assert again.json()["turn"]["seq"] == token_seq
