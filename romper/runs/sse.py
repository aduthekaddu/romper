"""The run service's event stream: one run's events as they are committed.

A stream is a cursor over the store and nothing more. Every pass clears its
wakeup, reads the events after its cursor, and writes them in seq order, so an
event is sent once, in order, and only after it is committed. `id` is the
event's `seq`, which is strictly monotonic per run and never reused, so a
client that reconnects with `Last-Event-ID` resumes exactly where it stopped.

Two things end a stream besides the run settling. The token is re-read on every
pass, so a revoked or narrowed token closes the stream within one tick instead
of living as long as the connection. And every write has a deadline, so a
client that stops draining its socket is dropped rather than held in the
server's memory.

A pass stops writing once it has spent a tick, even with the batch unfinished,
so neither a long batch nor a slow client can postpone that re-read: what is
left of the batch is sent by the next pass, after the token has been read
again.
"""

import hmac
import json
import time
from collections.abc import Mapping

import anyio

from romper.runs import RunError, Transport
from romper.runs.authz import RunAction, refusal, settled_state
from romper.runs.store import RunStore, StreamBatch
from romper.runs.tokens import Grant, RunsTokens
from romper.runs.wakeup import Ticket, close_all, release

# How long a stream waits for a wakeup before it looks anyway. The tick is the
# backstop for an event another process committed, which no in-process wakeup
# can reach.
SSE_TICK_SECONDS = 1.0
# How long a quiet stream goes without a frame before it sends a comment, so a
# proxy does not drop it.
SSE_KEEPALIVE_SECONDS = 15.0
# How long one frame may take to reach a client before that client is dropped.
SSE_WRITE_SECONDS = 5.0
# How long one pass writes frames before it goes back to the top and reads the
# token again. It is the tick, so the authorization re-check keeps the rate the
# tick sets however many frames a batch holds.
SSE_PASS_SECONDS = SSE_TICK_SECONDS
# How many streams the service serves at once, and how many events one pass
# sends before it looks again.
SSE_MAX_STREAMS = 32
SSE_BATCH = 256

END_EVENT = "end"
KEEPALIVE_LINE = ": keepalive"
# Why a stream ended. A client reads these, so they are fixed words: the run
# is over, the token no longer allows this stream, the client was too slow to
# read, or the service is stopping.
REASON_SETTLED = "run_settled"
REASON_REVOKED = "revoked"
REASON_TOO_SLOW = "too_slow"
REASON_SHUTTING_DOWN = "shutting_down"

STREAM_HEADERS = [
    (b"content-type", b"text/event-stream"),
    (b"cache-control", b"no-store"),
    # A tailnet proxy must forward each frame as it arrives, not fill a buffer.
    (b"x-accel-buffering", b"no"),
]


def too_many_streams() -> RunError:
    """What a stream past the cap is refused with. The cap lives here, so the
    refusal does too."""
    return RunError("too_many_streams", "too many event streams are open")


class _TooSlow(Exception):
    """A frame that did not reach the client inside its deadline."""


def event_frame(event: Mapping[str, object]) -> bytes:
    """One event as one frame. `data` is the page's own object as one line of
    compact JSON, and `id` is the seq a client resumes from."""
    data = json.dumps(event, separators=(",", ":"))
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {data}\n\n".encode()


def end_frame(payload: Mapping[str, object]) -> bytes:
    """The last frame a stream sends. It carries no `id`, so it cannot move a
    client's cursor."""
    return f"event: {END_EVENT}\ndata: {json.dumps(payload)}\n\n".encode()


def keepalive_frame() -> bytes:
    return f"{KEEPALIVE_LINE}\n\n".encode()


def close_open_streams() -> None:
    """End every open stream with the shutting-down reason.

    The daemon calls this before it stops serving, so a client sees the close
    rather than a stall, and the HTTP thread has no stream left to wait for.
    """
    close_all(REASON_SHUTTING_DOWN)


class EventStream:
    """One client's stream, as an ASGI response.

    It is handed a ticket the route already registered, so no event committed
    between the first read and the registration can be missed, and the ticket
    is both this stream's wakeup and its claim on one of the service's
    slots. The grant is kept by name and digest, never as the bearer.
    """

    def __init__(
        self,
        store: RunStore,
        tokens: RunsTokens,
        *,
        ticket: Ticket,
        grant: Grant,
        repo: str,
        after_seq: int,
    ) -> None:
        self.store = store
        self.tokens = tokens
        self.ticket = ticket
        self.grant = grant
        self.repo = repo
        self.after_seq = after_seq

    async def __call__(self, scope, receive, send) -> None:
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": STREAM_HEADERS,
                }
            )
            async with anyio.create_task_group() as group:
                group.start_soon(self._watch_client, receive, group.cancel_scope)
                try:
                    await self._serve(send)
                finally:
                    group.cancel_scope.cancel()
        finally:
            release(self.ticket)

    async def _watch_client(self, receive, scope: anyio.CancelScope) -> None:
        """Stop the stream when the client goes away. Without this, an
        abandoned connection would hold its slot until the run settled."""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                scope.cancel()
                return

    async def _serve(self, send) -> None:
        cursor = self.after_seq
        quiet = time.monotonic()
        try:
            while True:
                # Clear first: a write committed during the read below sets
                # the ticket again, so its events are never waited for.
                self.ticket.clear()
                ending = await self._ending()
                if ending is not None:
                    return await self._end(send, {"reason": ending})
                batch = await self._batch(cursor)
                ends = time.monotonic() + SSE_PASS_SECONDS
                unsent = len(batch.events)
                for event in batch.events:
                    await self._write(send, event_frame(event))
                    cursor = int(event["seq"])
                    quiet = time.monotonic()
                    unsent -= 1
                    # A pass that has spent its tick goes back to the top, so
                    # the token is read again before the rest of the batch.
                    if unsent and time.monotonic() >= ends:
                        break
                if unsent or len(batch.events) == SSE_BATCH:
                    continue
                if settled_state(batch.state):
                    return await self._end(
                        send,
                        {"reason": REASON_SETTLED, "final_seq": batch.last_seq},
                    )
                if time.monotonic() - quiet >= SSE_KEEPALIVE_SECONDS:
                    await self._write(send, keepalive_frame())
                    quiet = time.monotonic()
                await self.ticket.wait(SSE_TICK_SECONDS)
        except _TooSlow:
            # Best effort: a client that could not take the last frame may not
            # take this one either, and it learns the same thing from the
            # close.
            await self._end(send, {"reason": REASON_TOO_SLOW}, best_effort=True)
        except (RunError, OSError):
            # The store this stream reads failed, or the host's own work did.
            # The close is all this client is told; its next request gets the
            # refusal with its code.
            await self._close(send, best_effort=True)

    async def _batch(self, after_seq: int) -> StreamBatch:
        """The next events this stream owes its client, read in a thread so a
        slow store cannot stall the other requests."""
        return await anyio.to_thread.run_sync(
            lambda: self.store.stream_batch(
                self.ticket.run_id, after_seq=after_seq, limit=SSE_BATCH
            )
        )

    async def _ending(self) -> str | None:
        """Why this stream must end now, or None to carry on.

        The token record is read again on every pass and held to the digest
        this stream started with, so a revoked token, a token rotated to a new
        bearer of the same name, a dropped scope and a dropped repository each
        close the stream within one tick.
        """
        if self.ticket.closing is not None:
            return self.ticket.closing
        grant = await anyio.to_thread.run_sync(
            lambda: self.tokens.read(self.grant.name)
        )
        if grant is None or not hmac.compare_digest(grant.digest, self.grant.digest):
            return REASON_REVOKED
        if refusal(grant.caller(Transport.REST), RunAction.EVENTS, self.repo):
            return REASON_REVOKED
        return None

    async def _write(self, send, body: bytes) -> None:
        """One frame, with the deadline that drops a client which is not
        reading. A frame that misses it ends the stream."""
        try:
            with anyio.fail_after(SSE_WRITE_SECONDS):
                await send(
                    {"type": "http.response.body", "body": body, "more_body": True}
                )
        except TimeoutError:
            raise _TooSlow from None

    async def _end(
        self, send, payload: Mapping[str, object], *, best_effort: bool = False
    ) -> None:
        try:
            await self._write(send, end_frame(payload))
        except _TooSlow:
            if not best_effort:
                raise
        await self._close(send, best_effort=best_effort)

    async def _close(self, send, *, best_effort: bool = False) -> None:
        try:
            with anyio.fail_after(SSE_WRITE_SECONDS):
                await send(
                    {"type": "http.response.body", "body": b"", "more_body": False}
                )
        except TimeoutError:
            if not best_effort:
                raise _TooSlow from None
