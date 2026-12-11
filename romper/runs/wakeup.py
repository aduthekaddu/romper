"""How a committed write reaches an open event stream, in one process.

A stream reads its events from the store and nothing else. This registry only
says "look again", so it can never reorder an event, hide one or hand a client
an event the store has not committed. Losing a wakeup costs latency and not
correctness: every stream also polls on a slow tick, which is what finds the
events another process wrote.

`notify` is called from the thread that committed the write, so it hands the
work to the loop that owns each ticket. Nothing is kept per run when no stream
is open, and a ticket is released when its stream ends.
"""

import asyncio
import threading
from dataclasses import dataclass, field


@dataclass(eq=False)
class Ticket:
    """One open stream's place in the registry.

    `closing` is the reason the service wants this stream closed, set from
    another thread and read by the stream on its next pass. The ticket holds
    no bearer and no grant: a stream re-reads the token record itself.
    """

    run_id: str
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event = field(default_factory=asyncio.Event)
    closing: str | None = None

    def clear(self) -> None:
        """Forget wakeups up to now, before reading the store. Clearing first
        means a write committed during the read sets the event again, so the
        read that follows it is never skipped."""
        self.event.clear()

    async def wait(self, timeout: float) -> None:
        """Wait for a wakeup, or for the tick, whichever comes first."""
        try:
            await asyncio.wait_for(self.event.wait(), timeout)
        except TimeoutError:
            return

    def wake(self) -> None:
        """Wake this stream from any thread. A loop that has already closed
        has no stream left to wake."""
        try:
            self.loop.call_soon_threadsafe(self.event.set)
        except RuntimeError:
            pass


_LOCK = threading.Lock()
_TICKETS: dict[str, set[Ticket]] = {}


def register(run_id: str, *, limit: int) -> Ticket | None:
    """A ticket for one stream of this run, or None when the service already
    holds `limit` of them.

    The cap is the registry's own size, so a ticket is both the stream's place
    in it and its claim on the service: there is one thing to release and so
    one thing to leak. Call this from the loop that will serve the stream,
    before its first read.
    """
    ticket = Ticket(run_id=run_id, loop=asyncio.get_running_loop())
    with _LOCK:
        if sum(len(tickets) for tickets in _TICKETS.values()) >= limit:
            return None
        _TICKETS.setdefault(run_id, set()).add(ticket)
    return ticket


def release(ticket: Ticket) -> None:
    with _LOCK:
        tickets = _TICKETS.get(ticket.run_id)
        if tickets is None:
            return
        tickets.discard(ticket)
        if not tickets:
            del _TICKETS[ticket.run_id]


def notify(run_id: str) -> None:
    """Tell every stream of this run that the store has changed. Safe from any
    thread, and a no-op in a process with no stream open, which is every
    command-line process."""
    with _LOCK:
        tickets = list(_TICKETS.get(run_id, ()))
    for ticket in tickets:
        ticket.wake()


def close_all(reason: str) -> None:
    """Ask every open stream to end with this reason, and wake it so it does.

    The reason is set on the ticket rather than sent here, because only the
    stream's own loop may write to its connection.
    """
    with _LOCK:
        tickets = [one for tickets in _TICKETS.values() for one in tickets]
    for ticket in tickets:
        ticket.closing = reason
        ticket.wake()


def open_streams() -> int:
    """How many streams the registry holds. A test reads it to check that a
    stream that ended gave its ticket back."""
    with _LOCK:
        return sum(len(tickets) for tickets in _TICKETS.values())
