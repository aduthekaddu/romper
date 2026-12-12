"""What one turn cost, from the worker's own totals to the usage ledger.

Three pieces, in the order a turn goes through them.

`TurnUsage` reads `thread/tokenUsage/updated`. Codex counts a whole thread,
not one turn, so the first notification of a turn fixes a baseline of
`total - last`, and every later one is accepted only while the totals grow and
`last` is no larger than the advance. What the turn is charged is always
`total - baseline`, so the driver can overwrite the turn row on each accepted
advance and lose nothing if it dies. A value the ledger would refuse makes the
turn `invalid`; totals that break the accept rule make it `inconsistent`. Both
are durable and stop every later update of that turn.

`outbox_entry` decides, inside the settle transaction, what the turn leaves
behind: one `pending` row the ledger has yet to see, one `skipped` row with the
reason nobody may send it, or nothing at all.

`deliver` runs one bounded pass of that outbox: each due row goes to the
ledger as a one-record batch and is then marked delivered. A crash in between
resends identical bytes, which the ledger answers as unchanged, so a turn is
never counted twice.
"""

import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from romper.usage.model import (
    COUNT_FIELDS,
    Batch,
    Counts,
    Record,
    identity,
    parse_time,
    utc_now,
)
from romper.usage.parsers.codex import token_counts
from romper.usage.parsers.common import model_name
from romper.usage.store import Ledger

if TYPE_CHECKING:
    from romper.runs.store import RunStore

# The agent every run of a Codex-shaped worker is recorded under. Agents
# outside the ledger's catalog are 3E's.
AGENT = "codex"
# The machine a run of this host records under, as `romper usage refresh` does.
MACHINE = "host"
# How a row of the outbox stands.
PENDING = "pending"
DELIVERED = "delivered"
SKIPPED = "skipped"
# Why a row was skipped instead of sent.
SKIP_INVALID = "usage_invalid"
SKIP_INCONSISTENT = "usage_inconsistent"
SKIP_FIXTURE = "fixture_worker"
# How many rows one pass may send, and how long one pass may spend. The ledger
# waits for its own lock, so a pass stops at its first failure rather than
# waiting again for every row behind it.
MAX_PASS_ROWS = 64
PASS_SECONDS = 5.0
# How long a failed row waits, doubling to the ceiling.
BACKOFF_FIRST_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 300.0


class UsageState(StrEnum):
    """What the turn row says about its own counts."""

    NONE = "none"
    COUNTING = "counting"
    INVALID = "invalid"
    INCONSISTENT = "inconsistent"


SKIP_REASONS = {
    UsageState.INVALID: SKIP_INVALID,
    UsageState.INCONSISTENT: SKIP_INCONSISTENT,
}


@dataclass(frozen=True)
class Advance:
    """One accepted advance: what this turn has cost in all, so far."""

    model: str
    counts: Counts


@dataclass(frozen=True)
class Fault:
    """Why this turn's counts cannot be trusted. Nothing is accepted after it."""

    state: UsageState


@dataclass(frozen=True)
class OutboxEntry:
    """The row one settled turn leaves in the outbox."""

    state: str
    reason: str | None
    model: str
    counts: Counts


@dataclass(frozen=True)
class OutboxRow:
    """One row of the outbox, as a delivery pass reads it."""

    event_id: str
    agent: str
    model: str
    timestamp: str
    observed_at: str
    counts: Counts


def event_id(run_id: str, turn_seq: int) -> str:
    """The ledger identity of one turn. It comes from the run and the turn
    alone, so a resent record is the same record."""
    return identity("run", run_id, turn_seq)


def counts_payload(counts: Counts) -> dict[str, int]:
    """The counts as an event payload and a report name them."""
    return dict(zip(COUNT_FIELDS, counts.values(), strict=True))


def _breakdown(value: object) -> Counts:
    """One `TokenUsageBreakdown` a worker sent, parsed where it enters. Every
    count goes through the ledger's own check."""
    if not isinstance(value, Mapping):
        raise TypeError("token usage breakdown is missing")
    return token_counts(
        input_tokens=value["inputTokens"],
        output_tokens=value["outputTokens"],
        cached_input_tokens=value.get("cachedInputTokens", 0),
        cache_write_input_tokens=value.get("cacheWriteInputTokens", 0),
    )


def _difference(left: Counts, right: Counts) -> Counts | None:
    """`left - right`, or None when any count of it would be negative."""
    values = [
        first - second
        for first, second in zip(left.values(), right.values(), strict=True)
    ]
    return None if any(value < 0 for value in values) else Counts(*values)


def _exceeds(last: Counts, advance: Counts) -> bool:
    return any(
        reported > grown
        for reported, grown in zip(last.values(), advance.values(), strict=True)
    )


class TurnUsage:
    """What one turn's worker has reported, and what the next report may say.

    This lives for one turn only: the baseline and the last accepted total are
    in memory, and what the turn is charged goes to its row on every accepted
    advance. So a daemon that dies mid-turn leaves the turn's whole cost on the
    row, and the next advance of a turn nobody is driving cannot exist.
    """

    def __init__(self, model: object) -> None:
        # The model the worker's thread reported. It is checked on each
        # accepted advance, so a name romper will not record makes the counts
        # invalid instead of failing the launch that opened the thread.
        self._model = model
        self._baseline: Counts | None = None
        self._total: Counts | None = None
        self._faulted = False

    def thread_total(self, params: object) -> None:
        """Take a `thread/tokenUsage/updated` the worker sent before it started
        this turn as the thread's own total, which is this turn's baseline.

        A resumed thread reports what it has already counted as soon as it
        opens (measured against the pinned app-server). Every one of those
        tokens belongs to a turn that already recorded it, so the whole total
        is the baseline and this report advances nothing. The caller sends
        only reports that arrived before the turn, so the last of them is the
        baseline. One romper cannot read leaves the baseline as it was, and a
        turn whose first report is its own sets it from that report's `last`
        as before.
        """
        if self._faulted:
            return
        usage = params.get("tokenUsage") if isinstance(params, Mapping) else None
        if not isinstance(usage, Mapping):
            return
        try:
            total = _breakdown(usage.get("total"))
        except (ValueError, TypeError, KeyError, OverflowError):
            return
        self._baseline, self._total = total, total

    def report(self, params: object) -> Advance | Fault | None:
        """What one `thread/tokenUsage/updated` changes: an advance to record,
        the fault it broke, or nothing when it repeats totals already taken."""
        if self._faulted:
            return None
        usage = params.get("tokenUsage") if isinstance(params, Mapping) else None
        try:
            model = model_name(self._model)
            if not isinstance(usage, Mapping):
                raise TypeError("token usage is missing")
            total = _breakdown(usage.get("total"))
            last = _breakdown(usage.get("last"))
        except (ValueError, TypeError, KeyError, OverflowError):
            return self._fault(UsageState.INVALID)
        if self._baseline is None:
            # What the thread had already counted before this turn.
            baseline = _difference(total, last)
            if baseline is None:
                return self._fault(UsageState.INCONSISTENT)
            self._baseline, self._total = baseline, baseline
        assert self._total is not None
        advance = _difference(total, self._total)
        if advance is None:
            return self._fault(UsageState.INCONSISTENT)
        if not any(advance.values()):
            # The same totals again, which this turn has already taken. A
            # repeat carries the `last` of the notification it repeats, which
            # is no longer an advance of anything, so it is ignored whole, as
            # the session log's own repeated totals are.
            return None
        if _exceeds(last, advance):
            return self._fault(UsageState.INCONSISTENT)
        self._total = total
        counts = _difference(total, self._baseline)
        assert counts is not None
        return Advance(model, counts)

    def _fault(self, state: UsageState) -> Fault:
        self._faulted = True
        return Fault(state)


def outbox_entry(
    *,
    usage_state: str,
    model: str | None,
    counts: Counts,
    fixture_worker: bool,
) -> OutboxEntry | None:
    """What a settling turn leaves in the outbox, or None for no row at all.

    `fixture_worker` is true when a synthetic worker ran this turn on a host:
    its counts are made up, so the row is written skipped and no pass can send
    it to the host's own ledger. A turn that reported nothing, and one whose
    counts are all zero, leave no row.
    """
    state = UsageState(usage_state)
    if state is UsageState.NONE:
        return None
    # A skipped row keeps what was accepted before the fault, which may be
    # nothing at all: the model is then empty, and no record is ever built
    # from it.
    if state in SKIP_REASONS:
        return OutboxEntry(SKIPPED, SKIP_REASONS[state], model or "", counts)
    if not any(counts.values()):
        return None
    if fixture_worker:
        return OutboxEntry(SKIPPED, SKIP_FIXTURE, model or "", counts)
    return OutboxEntry(PENDING, None, model or "", counts)


def at(value: datetime) -> str:
    """One time of the outbox, always the same width, so SQLite compares two
    of them as the text it holds."""
    return value.isoformat(timespec="microseconds")


def next_attempt(failed_at: str, attempts: int) -> str:
    """When a row that failed this many times may be tried again."""
    delay = min(BACKOFF_FIRST_SECONDS * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SECONDS)
    return at(datetime.fromisoformat(failed_at) + timedelta(seconds=delay))


def _record(row: OutboxRow, now: datetime) -> Batch:
    """One row as the one-record batch the ledger takes. The times are the
    row's own, so a resend is the same bytes."""
    return Batch(
        records=(
            Record(
                row.agent,
                row.event_id,
                model_name(row.model),
                parse_time(row.timestamp),
                row.counts,
                parse_time(row.observed_at),
            ),
        ),
        coverage=(),
        quotas=(),
        collected_at=now,
    )


def _ledger_is_busy(path: Path) -> bool:
    """Whether another writer holds the ledger right now, asked without
    waiting.

    The ledger's own connection waits ten seconds for the lock, and a pass
    before `READY=1` must not spend that, so a busy ledger is left for a later
    pass. No file is created here: a ledger that does not exist cannot be
    busy, and only its own writer may create it, with the owner and mode a
    host requires.
    """
    if not path.exists():
        return False
    try:
        conn = sqlite3.connect(path, timeout=0)
    except sqlite3.Error:
        return True
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        return False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def deliver(
    runs: "RunStore",
    *,
    ledger: Path,
    now: datetime | None = None,
    deadline: float | None = None,
    limit: int = MAX_PASS_ROWS,
) -> int:
    """Send what the outbox owes the ledger, in one bounded pass. Returns how
    many rows it delivered.

    Each row has its attempt counted, is ingested, and only then marked
    delivered, so a crash between the ingest and the mark leaves a row the next
    pass sends again; the ledger keys a record by its event id and answers an
    identical resend as unchanged. A ledger that is busy or that refuses the
    write ends the pass and leaves every row it did not reach pending, with the
    backoff that says when to come back.
    """
    moment = now or utc_now()
    ends = time.monotonic() + PASS_SECONDS if deadline is None else deadline
    due = runs.read_due_usage(at=at(moment), limit=limit)
    if not due:
        return 0
    if _ledger_is_busy(ledger):
        for row in due:
            runs.start_usage_attempt(event_id=row.event_id, at=at(moment))
        return 0
    writer = Ledger(ledger)
    delivered = 0
    for row in due:
        if time.monotonic() >= ends:
            break
        # The attempt is counted and its backoff set before the send, so what
        # the send does to this process changes nothing about when the row
        # comes back.
        runs.start_usage_attempt(event_id=row.event_id, at=at(utc_now()))
        try:
            writer.ingest(MACHINE, _record(row, moment))
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
            break
        runs.mark_usage_delivered(event_id=row.event_id, at=at(utc_now()))
        delivered += 1
    return delivered
