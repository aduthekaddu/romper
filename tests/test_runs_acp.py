"""ACP turn timing with a scripted peer and a controlled clock."""

import math
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from romper.runs import RunError
from romper.runs.adapters import Interrupt, acp
from romper.runs.transitions import Control, TurnOutcome


def _one_turn(
    monkeypatch,
    *,
    reply_at: int,
    reason: object,
    on_started: Mock,
    before_the_session: tuple[dict[str, object], ...] = (),
    after_the_prompt: tuple[dict[str, object], ...] = (),
    refused: bool = False,
    on_event: Mock | None = None,
    prompt_taken: bool = True,
):
    """One turn with a 60 s timeout whose peer ends it at `reply_at`. Answers
    how the turn ended, and when."""
    clock = 0.0
    end = {"error": {"code": -32603}} if refused else {"result": {"stopReason": reason}}
    replies = deque(
        [
            (0, {"id": 1, "result": {"protocolVersion": 1}}),
            *((0, frame) for frame in before_the_session),
            (0, {"id": 2, "result": {"sessionId": "test-session"}}),
            *((0, frame) for frame in after_the_prompt),
            (reply_at, {"id": 3, **end}),
        ]
    )

    def read_frame(deadline, *, on_poll):
        nonlocal clock
        arrival, frame = replies[0] if replies else (math.inf, None)
        while clock < min(arrival, deadline):
            if on_poll():
                return None
            clock += 1
        if clock >= deadline:
            raise RunError("worker_timeout", "worker timed out")
        replies.popleft()
        return None if on_poll() else frame

    monkeypatch.setattr(acp, "time", SimpleNamespace(monotonic=lambda: clock))
    session = object.__new__(acp.AcpSession)
    session.thread_id = None
    session.writer = Mock()

    def send(data, on_written=None):
        if on_written is not None and prompt_taken:
            on_written()

    session.writer.send = send
    session.reader = SimpleNamespace(read_frame=read_frame)
    outcome = session.run_turn(
        prompt="Synthetic slow turn",
        on_event=on_event or Mock(),
        on_started=on_started,
        on_request=Mock(),
        on_usage=Mock(),
        read_control=lambda: (Control.RUN, None),
        check_egress=None,
        should_abandon=None,
        claim_steer=None,
        on_steer=Mock(),
        interrupt=Interrupt.PROTOCOL,
        idle_timeout=None,
        turn_timeout=60,
    )
    return outcome, clock


@pytest.mark.parametrize(
    ("reply_at", "reason", "expected", "taken", "ends_at"),
    [
        (51, "end_turn", TurnOutcome.COMPLETED, 1, 51),
        # No word of the peer's comes before the grace of its cancel ends.
        (71, "cancelled", TurnOutcome.TURN_TIMEOUT, 0, 70),
        # The peer's first word is the end of a turn the timeout has already
        # cancelled. It took the turn, so the turn timed out and its launch did
        # not fail (3E-W-3). A request has one answer, so nothing waits for a
        # second one until the grace ends (3E-AA-5).
        (61, "end_turn", TurnOutcome.TURN_TIMEOUT, 1, 61),
    ],
)
def test_acp_quiet_turn_obeys_the_configured_timeout(
    monkeypatch, reply_at, reason, expected, taken, ends_at
):
    on_started = Mock()

    outcome, ended = _one_turn(
        monkeypatch, reply_at=reply_at, reason=reason, on_started=on_started
    )

    assert outcome is expected
    assert ended == ends_at
    assert on_started.call_count == taken


@pytest.mark.parametrize("reply_at", [30, 61], ids=["running", "cancelled"])
def test_an_acp_stop_reason_the_protocol_does_not_name_fails_the_turn(
    monkeypatch, reply_at
):
    """A cancel does not hide an end the protocol has no name for. The peer's
    answer was skipped once a cancel was out, so the run settled by the stop or
    the timeout and never said its worker broke the protocol (3E-Z-2)."""
    with pytest.raises(RunError) as refused:
        _one_turn(monkeypatch, reply_at=reply_at, reason="done", on_started=Mock())

    assert refused.value.code == "worker_protocol_error"


def _update_of(session: object, **update: object) -> dict[str, object]:
    return {
        "method": "session/update",
        "params": {"sessionId": session, "update": update},
    }


def _commands_of(session: object) -> dict[str, object]:
    return _update_of(session, sessionUpdate="available_commands_update")


def _text_of(session: object, text: str) -> dict[str, object]:
    return _update_of(
        session,
        sessionUpdate="agent_message_chunk",
        content={"type": "text", "text": text},
    )


def test_acp_takes_an_update_of_a_session_its_reply_has_not_named_yet(monkeypatch):
    """Grok lists a new session's commands before it answers `session/new`.
    romper took that for another session's update, and every signed-in Grok run
    failed before its prompt was sent (3E-OO-1)."""
    outcome, _ = _one_turn(
        monkeypatch,
        reply_at=1,
        reason="end_turn",
        on_started=Mock(),
        before_the_session=(_commands_of("test-session"),) * 2,
    )

    assert outcome is TurnOutcome.COMPLETED


@pytest.mark.parametrize(
    "named",
    [("other-session",), ("test-session", "other-session"), (None,), (7,)],
    ids=["other", "two", "none", "number"],
)
def test_acp_refuses_an_early_update_of_another_session(monkeypatch, named):
    with pytest.raises(RunError) as refused:
        _one_turn(
            monkeypatch,
            reply_at=1,
            reason="end_turn",
            on_started=Mock(),
            before_the_session=tuple(_commands_of(session) for session in named),
        )

    assert refused.value.code == "worker_protocol_error"


@pytest.mark.parametrize("named", ["test-session", "other-session"])
def test_acp_records_nothing_a_new_session_says_before_its_prompt(monkeypatch, named):
    """Text of a session nobody had prompted was stored as the turn's output,
    before the reply could say whose session it was (3E-PP-1)."""
    on_event = Mock()
    try:
        _one_turn(
            monkeypatch,
            reply_at=1,
            reason="end_turn",
            on_started=Mock(),
            before_the_session=(_text_of(named, "early"),),
            after_the_prompt=(_text_of("test-session", "answer"),),
            on_event=on_event,
        )
    except RunError as error:
        assert (named, error.code) == ("other-session", "worker_protocol_error")
    told = [call.args[1]["text"] for call in on_event.call_args_list]
    assert told == (["answer"] if named == "test-session" else [])


@pytest.mark.parametrize(
    ("update", "taken"),
    [
        (_commands_of("test-session"), 0),
        (_text_of("test-session", "answer"), 1),
    ],
    ids=["commands", "answer"],
)
def test_acp_a_list_of_commands_is_no_sign_that_the_prompt_was_taken(
    monkeypatch, update, taken
):
    """A command list read after the prompt was sent marked the turn as
    started, also when the agent then refused the prompt (3E-PP-2)."""
    on_started = Mock()
    with pytest.raises(RunError) as failure:
        _one_turn(
            monkeypatch,
            reply_at=1,
            reason=None,
            refused=True,
            on_started=on_started,
            after_the_prompt=(update,),
        )

    assert (failure.value.code, on_started.call_count) == ("worker_failed", taken)


def test_acp_an_answer_to_a_prompt_that_was_never_taken_completes_nothing(monkeypatch):
    """An agent that ended its turn with part of the prompt still in romper's
    hands settled as completed (3E-QQ-1). What it said meanwhile started the
    turn and was stored as its output (3E-SS-1)."""
    on_started, on_event = Mock(), Mock()
    with pytest.raises(RunError) as failure:
        _one_turn(
            monkeypatch,
            reply_at=1,
            reason="end_turn",
            on_started=on_started,
            on_event=on_event,
            after_the_prompt=(_text_of("test-session", "too early"),),
            prompt_taken=False,
        )

    assert failure.value.code == "worker_failed"
    assert (on_started.call_count, on_event.call_count) == (0, 0)


def test_acp_passes_over_a_reply_to_no_request_of_its_own(monkeypatch):
    """Grok answers its own `skills-reload` on the wire, in the middle of a
    turn. romper numbers its requests, so an answer under a name is to none of
    them, and it failed a turn that was going well (F7)."""
    outcome, ended = _one_turn(
        monkeypatch,
        reply_at=5,
        reason="end_turn",
        on_started=Mock(),
        after_the_prompt=(
            _text_of("test-session", "working"),
            {"id": "skills-reload", "result": {"result": {"reloaded": 1}}},
        ),
    )

    assert (outcome, ended) == (TurnOutcome.COMPLETED, 5)


@pytest.mark.parametrize(
    "reply",
    [
        *({"id": answered, "result": {}} for answered in (1, 2, 4, None)),
        # A number stays a number of romper's between quotes.
        {"id": "5", "error": {"code": -32000, "message": "refused"}},
        {"id": "skills-reload"},
        {"id": "skills-reload", "result": {}, "error": {}},
        {"id": "skills-reload", "error": "refused"},
        {"id": "skills-reload", "result": {}, "error": "refused"},
    ],
)
def test_acp_a_reply_that_is_no_other_requests_fails_the_turn(monkeypatch, reply):
    """Only a whole reply to a request that is plainly not romper's is passed
    over. Any other may be the answer the turn waits for."""
    with pytest.raises(RunError) as refused:
        _one_turn(
            monkeypatch,
            reply_at=5,
            reason="end_turn",
            on_started=Mock(),
            after_the_prompt=(reply,),
        )

    assert refused.value.code == "worker_protocol_error"
