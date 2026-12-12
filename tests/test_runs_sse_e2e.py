"""The run service's event stream, over a real socket.

The stream is the same route as the JSON page and the same event objects: one
reader builds both, so a client that follows a run live and a client that pages
it see the same history. What is new here is the wakeup. A write committed in
this process wakes every stream of that run at once, and a write another
process committed is found by the one second backstop tick, so a stream needs
no polling of its own and no broadcast queue that could reorder an event.

Every test drives a real uvicorn on the private Unix socket, as the read and
write tests do. The cursor tests are the ones that matter most: a reconnect
must neither repeat an event nor skip one, because `id` is the event's `seq`
and nothing else is a cursor.
"""

import json
import socket
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _wait_for_run_state,
)
from test_runs_queue_e2e import _gated_run, _release_turn, _seed_gate
from test_runs_rest_read_e2e import RestService
from test_runs_rest_write_e2e import WRITER
from test_runs_resume_e2e import _completed_run

from romper.runs import wakeup
from romper.runs.layout import RunsLayout
from romper.runs.sse import (
    END_EVENT,
    KEEPALIVE_LINE,
    REASON_REVOKED,
    REASON_SETTLED,
    REASON_SHUTTING_DOWN,
    REASON_TOO_SLOW,
    SSE_MAX_STREAMS,
    SSE_TICK_SECONDS,
    SSE_WRITE_SECONDS,
    close_open_streams,
)
from romper.runs.store import EVENTS_MAX_CURSOR, RunStore
from romper.runs.tokens import SCOPE_CREATE, SCOPE_READ, SCOPE_STEER, SCOPE_STOP

pytest_plugins = ["test_runs_core_e2e", "test_runs_rest_read_e2e"]

STREAM_ACCEPT = {"Accept": "text/event-stream"}
# How long a test waits for a frame the wakeup should deliver at once, and how
# long it waits for one the backstop tick has to find.
WAKEUP_SECONDS = 1.0
TICK_SECONDS = SSE_TICK_SECONDS * 3
# How long a settled run's whole transcript may take to arrive. It is under
# the keepalive, so a stream that never ends is a failure and not a hang.
TRANSCRIPT_SECONDS = 10.0
# A tick a test moves out of the way, to prove a frame came from the wakeup
# and not from the next poll.
SLOW_TICK_SECONDS = 30.0
# How late a test makes the service's loop give a ticket back, to show that a
# reader on another thread waits for it. Long enough that no scheduling can
# hide it, short enough to cost the suite nothing.
LATE_RELEASE_SECONDS = 0.2
# How long a test waits for the registry to empty. It is well past the delay
# above, so only a ticket that is never given back runs it out.
TICKET_SECONDS = 5.0
# One synthetic event's payload, and how many of them fill every buffer
# between the server and a client that reads nothing.
BIG_PAYLOAD_BYTES = 64 * 1024
BIG_EVENTS = 24
# What one of those events holds, counted in what a client managed to read.
BIG_MARKER = b'{"text":'
# The end frame's own line, for a test that reads bytes and not frames.
END_FRAME = f"event: {END_EVENT}".encode()
# How a test drains a socket slowly: enough per read that no single frame
# misses its own write deadline, slow enough that one batch of big frames
# takes several ticks to write.
SLOW_READ_BYTES = 8 * 1024
SLOW_READ_PAUSE = 0.05
# How long such a client waits for the close it is owed.
SLOW_CLOSE_SECONDS = 20.0
# What the wakeup test commits, and what its control commits after the wakeup
# has been taken away.
WOKEN_TEXT = "SYNTHETIC-SSE-WOKEN"
UNWOKEN_TEXT = "SYNTHETIC-SSE-NOT-WOKEN"


@dataclass(frozen=True)
class Frame:
    """One frame of the stream, as a client sees it."""

    id: str | None
    event: str | None
    data: object | None
    comment: str | None
    at: float

    @property
    def seq(self) -> int:
        assert isinstance(self.data, dict), self
        return int(self.data["seq"])


def _frame(lines: list[str], at: float) -> Frame:
    fields: dict[str, str] = {}
    comment = None
    for line in lines:
        if line.startswith(":"):
            comment = line
            continue
        name, _, value = line.partition(":")
        fields[name] = value.removeprefix(" ")
    raw = fields.get("data")
    return Frame(
        id=fields.get("id"),
        event=fields.get("event"),
        data=None if raw is None else json.loads(raw),
        comment=comment,
        at=at,
    )


def _frames(text: str) -> list[Frame]:
    """Every frame a finished transcript holds. A frame is the lines up to the
    blank line that ends it, so a half-written frame is not one."""
    at = time.monotonic()
    return [
        _frame(block.split("\n"), at)
        for block in text.split("\n\n")
        if block.strip() != ""
    ]


class Stream:
    """An open stream, read one frame at a time."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self._lines = response.iter_lines()

    def frame(self) -> Frame:
        """The next whole frame. A read that outlives the request's timeout
        raises, which is how a test says a frame never came."""
        lines: list[str] = []
        for line in self._lines:
            if line == "":
                if lines:
                    return _frame(lines, time.monotonic())
                continue
            lines.append(line)
        raise AssertionError(f"the stream ended with {lines} and no whole frame")

    def ended(self) -> bool:
        """Whether the server closed the stream after the last frame it
        sent."""
        return all(line == "" for line in self._lines)

    def until(self, wanted: Callable[[Frame], bool], limit: int = 400) -> list[Frame]:
        """Every frame up to and including the first one a test is waiting
        for. A run of its own writes events the whole time, so a test says
        which frame it means instead of counting them."""
        frames = []
        for _ in range(limit):
            frames.append(self.frame())
            if wanted(frames[-1]):
                return frames
        raise AssertionError(f"no frame matched in {limit} frames: {frames}")

    def until_end(self, limit: int = 400) -> list[Frame]:
        """Every frame up to and including the `end` frame."""
        return self.until(lambda frame: frame.event == END_EVENT, limit)


@contextmanager
def _stream(
    rest: RestService,
    run_id: str,
    bearer: str,
    *,
    cursor: int | str | None = None,
    query: str = "",
    timeout: float = 20.0,
) -> Iterator[Stream]:
    headers = {**STREAM_ACCEPT, "Authorization": f"Bearer {bearer}"}
    if cursor is not None:
        headers["Last-Event-ID"] = str(cursor)
    with rest.client.stream(
        "GET",
        f"/v1/runs/{run_id}/events{query}",
        headers=headers,
        timeout=timeout,
    ) as response:
        assert response.status_code == 200, response.read()
        yield Stream(response)


def _transcript(
    rest: RestService,
    run_id: str,
    bearer: str,
    *,
    cursor: int | str | None = None,
    query: str = "",
) -> httpx.Response:
    """The whole stream of a settled run, read to its close. A settled run's
    stream ends on its own, so one request reads all of it."""
    headers = dict(STREAM_ACCEPT)
    if cursor is not None:
        headers["Last-Event-ID"] = str(cursor)
    # The timeout is shorter than the keepalive, so a stream that does not end
    # fails this read instead of being held open by its own comments.
    return rest.get(
        f"/v1/runs/{run_id}/events{query}",
        bearer,
        headers=headers,
        timeout=TRANSCRIPT_SECONDS,
    )


def _page(rest: RestService, run_id: str, bearer: str) -> list[dict[str, object]]:
    """Every event of a run, as the JSON page prints them."""
    page = rest.get(f"/v1/runs/{run_id}/events?limit=1000", bearer)
    assert page.status_code == 200, page.text
    events: list[dict[str, object]] = page.json()["events"]
    assert page.json()["has_more"] is False, page.text
    return events


def _raw_stream(rest: RestService, run_id: str, bearer: str) -> socket.socket:
    """A stream opened with no client library at all, so a test can hold it
    open, or refuse to read it, without a reader of its own."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(rest.socket_path))
    sock.sendall(
        (
            f"GET /v1/runs/{run_id}/events HTTP/1.1\r\n"
            "Host: localhost\r\n"
            f"Authorization: Bearer {bearer}\r\n"
            "Accept: text/event-stream\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
    )
    return sock


def _started(sock: socket.socket, *, timeout: float = 20.0) -> bytes:
    """The response head, which the server sends once the stream has its
    slot."""
    sock.settimeout(timeout)
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        assert chunk, f"the stream closed with {head!r}"
        head += chunk
    return head


def _seed_big_events(env: LocalRunsEnv, run_id: str, last_seq: int) -> int:
    """Events too large for any buffer between the server and a client.

    They are written straight into the store, because what this proves is the
    write deadline and not how an event is made: a worker would have to print
    a megabyte of text to make the same frames.
    """
    database = env.state_dir / "runs.sqlite3"
    conn = sqlite3.connect(database, timeout=10)
    try:
        payload = json.dumps({"text": "x" * BIG_PAYLOAD_BYTES})
        conn.executemany(
            """
            INSERT INTO events (run_id, seq, turn_id, type, created_at,
                                payload_json)
            VALUES (?, ?, NULL, 'message.assistant', '2026-12-10T00:00:00+00:00', ?)
            """,
            [
                (run_id, last_seq + offset, payload)
                for offset in range(1, BIG_EVENTS + 1)
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return last_seq + BIG_EVENTS


def _append_event(env: LocalRunsEnv, run_id: str, text: str) -> int:
    """One event on an existing run, committed in this process through the
    call the daemon's driver makes for every event a worker reports."""
    layout = RunsLayout.local(env.local_root)
    try:
        return RunStore(layout).append_event(
            run_id=run_id,
            turn_id=None,
            event_type="message.assistant",
            created_at=datetime.now(UTC).isoformat(),
            payload={"text": text},
        )
    finally:
        layout.close()


def _token_record(rest: RestService, name: str = "proof-client") -> Path:
    return rest.tokens.directory / f"{name}.json"


def _rewrite_record(path: Path, **changes: object) -> None:
    """The same token record with one field changed, its digest kept. A new
    record would be a new bearer; this is the token the client still holds,
    with a scope or a repository taken away."""
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, **changes}) + "\n", encoding="utf-8")


def _no_open_streams(timeout: float = TICKET_SECONDS) -> None:
    """Every stream gave its ticket back, read from the test's own thread.

    The release is the last thing a stream does, in its `finally`, on the
    service's loop thread; the client's read returns on this one. Reading the
    registry straight after a read is therefore reading across threads with
    nothing between them, so this waits. A ticket that is never given back
    still fails, which is the leak the count is there to catch.
    """
    deadline = time.monotonic() + timeout
    while (open_now := wakeup.open_streams()) > 0:
        assert time.monotonic() < deadline, f"{open_now} stream kept its ticket"
        time.sleep(0.01)


def test_sse_delivers_every_event_once_in_seq_order(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-SSE-ORDER")["run_id"])
    bearer = rest.bearer()
    events = _page(rest, run_id, bearer)

    response = _transcript(rest, run_id, bearer)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/event-stream"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    frames = _frames(response.text)
    sent, end = frames[:-1], frames[-1]
    # The stream carries the page's own event objects, in seq order, once
    # each, with the event's seq as its id and its type as its name.
    assert [frame.data for frame in sent] == events
    assert [frame.id for frame in sent] == [str(event["seq"]) for event in events]
    assert [frame.event for frame in sent] == [event["type"] for event in events]
    assert [frame.seq for frame in sent] == sorted(frame.seq for frame in sent)
    assert end.event == END_EVENT
    assert end.data == {"reason": REASON_SETTLED, "final_seq": events[-1]["seq"]}
    # The end frame carries no id, so it cannot move a client's cursor.
    assert end.id is None


def test_sse_resumes_from_last_event_id_with_no_gap_and_no_repeat(
    rest: RestService,
) -> None:
    """A client that loses its connection mid-run reconnects with the last id
    it saw. The two transcripts joined are the run's whole history."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer) as stream:
            first = [stream.frame(), stream.frame()]
        assert [frame.event for frame in first] == ["run.queued", "run.started"]
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)

    resumed = _frames(_transcript(rest, run_id, bearer, cursor=first[-1].seq).text)

    events = _page(rest, run_id, bearer)
    assert [frame.data for frame in first + resumed[:-1]] == events
    assert resumed[-1].event == END_EVENT
    assert resumed[-1].data == {
        "reason": REASON_SETTLED,
        "final_seq": events[-1]["seq"],
    }


def test_sse_sees_an_event_this_process_committed_before_the_tick(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wakeup, not the tick, is what delivers an event this process wrote.

    The event is appended through `RunStore.append_event`, which is what the
    daemon's driver calls for every event a worker reports, and the daemon is
    where this app runs (4.1). The tick is moved thirty seconds out, so a
    frame that arrives at all arrived because the commit woke the stream. With
    the wakeup taken away, the same commit delivers nothing.
    """
    _seed_gate(rest.env)
    monkeypatch.setattr("romper.runs.sse.SSE_TICK_SECONDS", SLOW_TICK_SECONDS)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer, timeout=WAKEUP_SECONDS) as stream:
            started = time.monotonic()
            seq = _append_event(rest.env, run_id, WOKEN_TEXT)

            woken = stream.until(lambda frame: frame.seq >= seq)

            assert woken[-1].data == {
                "seq": seq,
                "turn_id": None,
                "type": "message.assistant",
                "created_at": woken[-1].data["created_at"],
                "payload": {"text": WOKEN_TEXT},
            }, woken[-1]
            assert woken[-1].at - started < WAKEUP_SECONDS, woken

            # With the wakeup taken away, the same commit reaches nobody: the
            # tick that would have found it is thirty seconds out.
            monkeypatch.setattr(wakeup, "notify", lambda run_id: None)
            assert _append_event(rest.env, run_id, UNWOKEN_TEXT) > seq
            with pytest.raises(httpx.ReadTimeout):
                stream.frame()
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_sse_sees_an_event_another_process_committed(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backstop tick. The daemon's driver commits a turn's events in its
    own process, where this process's wakeup cannot reach, so the tick is the
    only thing that can find them."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    # Nothing this process commits can wake the stream, so every frame below
    # was found by the tick.
    monkeypatch.setattr(wakeup, "notify", lambda run_id: None)
    with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
        assert stream.frame().event == "run.queued"
        _release_turn(rest.env, run_id)

        frames = stream.until_end()

    settled = _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert settled["state"] == "completed", settled
    assert [frame.event for frame in frames[-2:]] == ["run.finished", END_EVENT], frames


def test_sse_closes_when_the_token_is_revoked(rest: RestService) -> None:
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
            assert stream.frame().event == "run.queued"

            assert rest.tokens.revoke("proof-client")

            closed = stream.until_end()[-1]
            assert closed.data == {"reason": REASON_REVOKED}, closed
            assert stream.ended()
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


@pytest.mark.parametrize(
    ("what", "changes"),
    [
        ("the repository", {"repos": ["other"]}),
        ("the read scope", {"scopes": ["runs:create"]}),
    ],
)
def test_sse_closes_when_the_token_loses_the_repo(
    rest: RestService, what: str, changes: dict[str, object]
) -> None:
    """The same bearer, with a repository or a scope taken away. An open
    stream is the one place where "the next request" is not enough, so the
    loop reads the record again on every pass."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
            assert stream.frame().event == "run.queued"

            _rewrite_record(_token_record(rest), **changes)

            closed = stream.until_end()[-1]
            assert closed.data == {"reason": REASON_REVOKED}, (what, closed)
            assert stream.ended()
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_sse_closes_a_slow_client_whose_token_is_revoked(rest: RestService) -> None:
    """A stream reads its token again within a tick, whatever it is in the
    middle of.

    The run has more frames than every buffer between the two can hold and the
    client drains them slowly, so the revocation lands while one batch is
    still being written. The stream has to end `revoked` rather than finish
    the batch first and end `run_settled`.
    """
    run = _completed_run(rest.env, "SYNTHETIC-SSE-REVOKE-SLOW")
    run_id = str(run["run_id"])
    bearer = rest.bearer()
    last_seq = int(_page(rest, run_id, bearer)[-1]["seq"])
    _seed_big_events(rest.env, run_id, last_seq)

    sock = _raw_stream(rest, run_id, bearer)
    try:
        read = _started(sock)
        sock.settimeout(SLOW_CLOSE_SECONDS)
        # Read until the batch of big frames is under way, so the pass has
        # already checked the token once and is now writing.
        while BIG_MARKER not in read:
            read += sock.recv(1 << 16)

        assert rest.tokens.revoke("proof-client")

        ends = time.monotonic() + SLOW_CLOSE_SECONDS
        while END_FRAME not in read and time.monotonic() < ends:
            chunk = sock.recv(SLOW_READ_BYTES)
            if not chunk:
                break
            read += chunk
            time.sleep(SLOW_READ_PAUSE)
    finally:
        sock.close()

    assert REASON_REVOKED.encode() in read, read[-512:]
    assert REASON_SETTLED.encode() not in read
    assert read.count(BIG_MARKER) < BIG_EVENTS


def test_sse_closes_a_client_that_stops_reading(rest: RestService) -> None:
    """A client that does not drain its socket is dropped, so one stream
    cannot hold the server's memory. The run has more frames than every
    buffer between the two can hold, and the client reads none of them."""
    run = _completed_run(rest.env, "SYNTHETIC-SSE-BACKPRESSURE")
    run_id = str(run["run_id"])
    bearer = rest.bearer()
    last_seq = int(_page(rest, run_id, bearer)[-1]["seq"])
    final_seq = _seed_big_events(rest.env, run_id, last_seq)

    sock = _raw_stream(rest, run_id, bearer)
    try:
        head = _started(sock)
        assert b"200 OK" in head, head
        # Read nothing until the deadline has passed twice over.
        time.sleep(SSE_WRITE_SECONDS * 2)
        sock.settimeout(TICK_SECONDS)
        read = head
        while True:
            chunk = sock.recv(1 << 16)
            if not chunk:
                break
            read += chunk
    finally:
        sock.close()

    # The server closed, and it said why. It closed before the run's own end
    # frame, so a dropped client never saw the whole history and will ask for
    # the rest with the cursor it has.
    assert REASON_TOO_SLOW.encode() in read
    assert REASON_SETTLED.encode() not in read
    assert read.count(BIG_MARKER) < BIG_EVENTS
    assert len(read) < BIG_EVENTS * BIG_PAYLOAD_BYTES

    # The slot that stream held is free again.
    frames = _frames(_transcript(rest, run_id, bearer, cursor=final_seq).text)
    assert [(frame.event, frame.data) for frame in frames] == [
        (END_EVENT, {"reason": REASON_SETTLED, "final_seq": final_seq})
    ]


def test_sse_ends_once_the_run_is_settled_and_a_reconnect_ends_at_once(
    rest: RestService,
) -> None:
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
        _release_turn(rest.env, run_id)
        frames = stream.until_end()
        assert stream.ended()
    settled = _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert settled["state"] == "completed", settled

    events = _page(rest, run_id, bearer)
    final_seq = events[-1]["seq"]
    assert [frame.data for frame in frames[:-1]] == events
    assert frames[-1].data == {"reason": REASON_SETTLED, "final_seq": final_seq}

    # A client that reconnects at the final seq is told the run is over
    # instead of waiting, so an EventSource stops rather than reconnecting
    # for ever.
    again = _frames(_transcript(rest, run_id, bearer, cursor=final_seq).text)
    assert [frame.data for frame in again] == [
        {"reason": REASON_SETTLED, "final_seq": final_seq}
    ]
    # And one that reconnects past it, which no event ever had, is told the
    # same.
    beyond = _frames(_transcript(rest, run_id, bearer, cursor=final_seq + 10).text)
    assert [frame.data for frame in beyond] == [
        {"reason": REASON_SETTLED, "final_seq": final_seq}
    ]


def test_sse_refuses_a_bad_last_event_id(rest: RestService) -> None:
    """A cursor that is not a whole number in range is refused, never read as
    0: a client that sent a broken cursor would otherwise silently re-read the
    whole run or skip the part it missed."""
    run = _completed_run(rest.env, "SYNTHETIC-SSE-CURSOR")
    run_id = str(run["run_id"])
    bearer = rest.bearer()

    for cursor in ("", "abc", "-1", "1e3", "+1", "1.0", "0x1"):
        refused = _transcript(rest, run_id, bearer, cursor=cursor)
        assert refused.status_code == 400, (cursor, refused.text)
        assert refused.json()["error"] == "invalid_cursor", (cursor, refused.text)
    for cursor in (EVENTS_MAX_CURSOR + 1, 2**64):
        refused = _transcript(rest, run_id, bearer, cursor=cursor)
        assert refused.status_code == 400, (cursor, refused.text)
        assert refused.json()["error"] == "invalid_cursor", (cursor, refused.text)

    # A query the stream does not read is refused too, rather than ignored.
    limited = _transcript(rest, run_id, bearer, query="?limit=5")
    assert limited.status_code == 400, limited.text
    assert limited.json()["error"] == "invalid_request", limited.text

    bad_query = _transcript(rest, run_id, bearer, query="?after_seq=abc")
    assert bad_query.status_code == 400, bad_query.text
    assert bad_query.json()["error"] == "invalid_cursor", bad_query.text

    events = _page(rest, run_id, bearer)
    final_seq = int(events[-1]["seq"])
    # The header is the cursor when both are sent (3.6), so this ends at once
    # although the query asks for the whole history.
    both = _frames(
        _transcript(rest, run_id, bearer, cursor=final_seq, query="?after_seq=0").text
    )
    assert [frame.data for frame in both] == [
        {"reason": REASON_SETTLED, "final_seq": final_seq}
    ]
    # The query is the cursor when no header is sent.
    queried = _frames(_transcript(rest, run_id, bearer, query="?after_seq=1").text)
    assert [frame.data for frame in queried[:-1]] == events[1:]


def test_sse_beyond_the_stream_cap_gets_503(rest: RestService) -> None:
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    open_streams = []
    try:
        for _ in range(SSE_MAX_STREAMS):
            sock = _raw_stream(rest, run_id, bearer)
            open_streams.append(sock)
            assert b"200 OK" in _started(sock)

        refused = rest.get(
            f"/v1/runs/{run_id}/events", bearer, headers=STREAM_ACCEPT, timeout=20.0
        )
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"] == "too_many_streams", refused.text

        # The JSON page is not a stream and is not capped.
        page = rest.get(f"/v1/runs/{run_id}/events", bearer)
        assert page.status_code == 200, page.text
    finally:
        for sock in open_streams:
            sock.close()
        _release_turn(rest.env, run_id)
    settled = _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)
    assert settled["state"] == "completed", settled

    # Every closed client gave its slot back.
    allowed = _transcript(rest, run_id, bearer)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.parametrize("rest_env", [2], indirect=True, ids=["two-codex-slots"])
def test_concurrent_writes_on_two_runs_never_cross_streams(
    rest: RestService,
) -> None:
    """Two runs, two streams, both drained from the store by seq. Each
    transcript is its own run's history and holds nothing of the other, which
    a broadcast queue could not promise."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    first = _gated_run(rest.env)
    second = _gated_run(rest.env)
    with (
        _stream(rest, first, bearer, timeout=TICK_SECONDS) as one,
        _stream(rest, second, bearer, timeout=TICK_SECONDS) as two,
    ):
        _release_turn(rest.env, first)
        _release_turn(rest.env, second)
        first_frames = one.until_end()
        second_frames = two.until_end()

    for run_id, frames in ((first, first_frames), (second, second_frames)):
        events = _page(rest, run_id, bearer)
        assert [frame.data for frame in frames[:-1]] == events, run_id
        assert frames[-1].data == {
            "reason": REASON_SETTLED,
            "final_seq": events[-1]["seq"],
        }, run_id
    assert first_frames != second_frames


def test_sse_keeps_a_quiet_stream_alive_without_moving_its_cursor(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with nothing to say still sends a comment, so a proxy does not
    drop the connection. The comment carries no id, so it cannot move a
    client's cursor."""
    _seed_gate(rest.env)
    monkeypatch.setattr("romper.runs.sse.SSE_KEEPALIVE_SECONDS", 0.5)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
            # The run says what it has to say, and then the gate holds it.
            quiet = stream.until(lambda frame: frame.comment is not None)[-1]
            assert quiet.comment == KEEPALIVE_LINE, quiet
            assert quiet.id is None and quiet.data is None, quiet
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_sse_closes_every_open_stream_when_the_service_stops(
    rest: RestService,
) -> None:
    """What the daemon's own shutdown calls. Streams close before runs settle,
    so a client sees the close rather than a stall."""
    _seed_gate(rest.env)
    bearer = rest.bearer(scopes=WRITER)
    run_id = _gated_run(rest.env)
    try:
        with _stream(rest, run_id, bearer, timeout=TICK_SECONDS) as stream:
            assert stream.frame().event == "run.queued"

            close_open_streams()

            closed = stream.until_end()[-1]
            assert closed.data == {"reason": REASON_SHUTTING_DOWN}, closed
            assert stream.ended()
    finally:
        _release_turn(rest.env, run_id)
    _wait_for_run_state(rest.env, run_id, TERMINAL_RUN_STATES)


def test_a_stream_opened_while_the_service_stops_ends_at_once(
    rest: RestService,
) -> None:
    """The shutdown reason outlives the snapshot that closed the open
    streams.

    A request that arrives between that snapshot and the stop is registered
    after it, so without a reason to read it would stream until its run
    settled and hold the stopping service's thread. It ends on its first pass
    instead, with the reason every other stream was given.
    """
    run_id = str(_completed_run(rest.env, "SYNTHETIC-SSE-SHUTDOWN-RACE")["run_id"])
    bearer = rest.bearer()

    close_open_streams()

    frames = _frames(_transcript(rest, run_id, bearer).text)

    assert [(frame.event, frame.data) for frame in frames] == [
        (END_EVENT, {"reason": REASON_SHUTTING_DOWN})
    ]
    _no_open_streams()


def test_a_stream_gives_its_ticket_back_when_its_loop_releases_it_late(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ticket is given back by the service's own loop, after the client has
    its last byte.

    The release runs in the stream's `finally`, on the loop's thread, while the
    client's read returns on another. Measured on an idle host the release wins
    by one to three milliseconds, which is no order at all: a loaded host can
    hand the reader the count first. A test that reads the registry straight
    after a read is therefore reading a number the loop has not finished with.
    Here the loop is late on purpose, so the read that follows has to wait for
    it, and a ticket that never comes back still fails.
    """
    run_id = str(_completed_run(rest.env, "SYNTHETIC-SSE-LATE-RELEASE")["run_id"])
    bearer = rest.bearer()
    released = wakeup.release

    def late(ticket: wakeup.Ticket) -> None:
        time.sleep(LATE_RELEASE_SECONDS)
        released(ticket)

    monkeypatch.setattr("romper.runs.sse.release", late)

    close_open_streams()

    frames = _frames(_transcript(rest, run_id, bearer).text)

    assert [(frame.event, frame.data) for frame in frames] == [
        (END_EVENT, {"reason": REASON_SHUTTING_DOWN})
    ]
    _no_open_streams()


def test_a_stream_needs_the_read_scope_and_the_run_repo(rest: RestService) -> None:
    """The stream is a read of the run, judged by the same matrix row the page
    is: a token without `runs:read`, and one without the run's repository,
    reach neither."""
    run_id = str(_completed_run(rest.env, "SYNTHETIC-SSE-SCOPE")["run_id"])
    writer = rest.bearer(
        "writer-only",
        scopes=(SCOPE_CREATE, SCOPE_STEER, SCOPE_STOP),
        repos=("scratch",),
    )
    foreign = rest.bearer("foreign-reader", scopes=(SCOPE_READ,), repos=("other",))

    for bearer, code in ((writer, "insufficient_scope"), (foreign, "repo_not_allowed")):
        refused = _transcript(rest, run_id, bearer)
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"] == code, refused.text

    missing = _transcript(rest, "r-00000000000000000000000000", rest.bearer())
    assert missing.status_code == 404, missing.text
