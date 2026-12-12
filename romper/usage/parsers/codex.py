from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from romper.usage import quota
from romper.usage.model import (
    Counts,
    Coverage,
    Quota,
    Record,
    identity,
    number,
    parse_time,
)
from romper.usage.parsers.common import Source, model_name


@dataclass(frozen=True)
class Event:
    fingerprint: str
    accounting_key: str
    context_at: datetime | None
    turn_id: str | None
    record: Record


def token_counts(
    *,
    input_tokens: object,
    output_tokens: object,
    cached_input_tokens: object = 0,
    cache_write_input_tokens: object = 0,
) -> Counts:
    """The four counts romper keeps, from one Codex token breakdown.

    Codex counts its cached and written input inside the input total, so both
    come back out of it. The session log and the app-server's own
    `thread/tokenUsage/updated` carry these numbers under different names and
    must map the same way, so `romper/runs/usage.py` reads a worker's live
    totals through this function too: one mapping, changed in one place.
    """
    cached = number(cached_input_tokens)
    written = number(cache_write_input_tokens)
    return Counts(
        number(number(input_tokens) - cached - written),
        number(output_tokens),
        cached,
        written,
    )


def _counts(value: dict) -> Counts:
    return token_counts(
        input_tokens=value["input_tokens"],
        output_tokens=value["output_tokens"],
        cached_input_tokens=value.get("cached_input_tokens", 0),
        cache_write_input_tokens=value.get("cache_write_input_tokens", 0),
    )


def scan(home: Path, now: datetime) -> tuple[tuple[Record, ...], Coverage, Quota]:
    source = Source("codex", now)
    latest_quota = None
    sessions: dict[str, tuple[str | None, datetime | None, list[Event]]] = {}
    paths = set((home / ".codex/sessions").glob("**/*.jsonl"))
    paths.update((home / ".codex/archived_sessions").glob("**/*.jsonl"))
    for directory in ("sessions", "archived_sessions"):
        source.invalid += sum(
            1 for _ in (home / ".codex" / directory).glob("**/*.jsonl.zst")
        )
    for path in sorted(paths):
        session = None
        parent = None
        started = None
        model = None
        context_at = None
        turn_id = None
        ambiguous_source = False
        previous_totals = Counts()
        events: list[Event] = []
        seen: set[str] = set()
        for item in source.jsonl(path):
            value = quota.codex_record(item)
            if value is not None and (
                latest_quota is None or value.observed_at > latest_quota.observed_at
            ):
                latest_quota = value
            payload = item.get("payload")
            if not isinstance(payload, dict):
                continue
            try:
                if item.get("type") in ("token_usage_record", "compacted"):
                    source.invalid += 1
                elif item.get("type") == "session_meta":
                    session = payload.get("id")
                    parent = payload.get("forked_from_id")
                    if isinstance(payload.get("source"), dict):
                        ambiguous_source = True
                        source.invalid += 1
                    if parent is not None and not isinstance(parent, str):
                        raise ValueError("invalid parent identity")
                    if item.get("timestamp") is not None:
                        started = parse_time(item["timestamp"])
                    if payload.get("model"):
                        model = model_name(payload["model"])
                elif item.get("type") == "turn_context":
                    previous_model = model
                    model = None
                    context_at = None
                    turn_id = None
                    if item.get("timestamp") is not None:
                        context_at = parse_time(item["timestamp"])
                    if payload.get("turn_id") is not None:
                        value = payload["turn_id"]
                        if not isinstance(value, str) or not value or len(value) > 200:
                            raise ValueError("invalid turn identity")
                        turn_id = value
                    if payload.get("model"):
                        model = model_name(payload["model"])
                    else:
                        model = previous_model
                elif (
                    item.get("type") == "event_msg"
                    and payload.get("type") == "token_usage_record"
                ):
                    source.invalid += 1
                elif (
                    item.get("type") == "event_msg"
                    and payload.get("type") == "token_count"
                ):
                    info = payload.get("info")
                    if info is None:
                        continue
                    if not isinstance(info, dict):
                        raise TypeError("invalid accounting counters")
                    total, last = (
                        info.get("total_token_usage"),
                        info.get("last_token_usage"),
                    )
                    if total is None and last is None:
                        continue
                    if not isinstance(total, dict):
                        raise TypeError("missing cumulative counters")
                    totals = _counts(total)
                    total_key = identity(*totals.values())
                    if total_key in seen:
                        continue
                    seen.add(total_key)
                    delta = tuple(
                        current - prior
                        for current, prior in zip(
                            totals.values(), previous_totals.values(), strict=True
                        )
                    )
                    previous_totals = totals
                    if any(value < 0 for value in delta):
                        raise ValueError("cumulative counters moved backwards")
                    if not isinstance(last, dict):
                        source.invalid += 1
                        continue
                    counts = _counts(last)
                    if any(
                        current > change
                        for current, change in zip(counts.values(), delta, strict=True)
                    ):
                        raise ValueError("last usage exceeds cumulative advance")
                    if counts.values() != delta:
                        source.invalid += 1
                    if not any(counts.values()):
                        continue
                    if not isinstance(session, str) or not session:
                        raise ValueError("missing session identity")
                    at = parse_time(item.get("timestamp"))
                    accounting_key = identity(
                        model_name(model), total_key, counts.values()
                    )
                    events.append(
                        Event(
                            identity(at.isoformat(), accounting_key),
                            accounting_key,
                            context_at,
                            turn_id,
                            Record(
                                "codex",
                                identity("codex", session, total_key),
                                model_name(model),
                                at,
                                counts,
                                now,
                            ),
                        )
                    )
            except (ValueError, TypeError, KeyError, OverflowError):
                source.invalid += 1
        if ambiguous_source:
            continue
        if not isinstance(session, str) or not session:
            if events:
                source.invalid += 1
            continue
        if session in sessions:
            old_parent, old_started, old_events = sessions[session]
            if old_parent != parent:
                source.invalid += 1
                continue
            by_id = {event.record.event_id: event for event in old_events}
            for event in events:
                previous = by_id.get(event.record.event_id)
                if previous is not None and previous != event:
                    source.invalid += 1
                    continue
                by_id[event.record.event_id] = event
            events = list(by_id.values())
            started = old_started or started
        sessions[session] = (parent, started, events)

    resolved: dict[str, dict[str, Event]] = {}

    def lineage(session: str, visiting: set[str]) -> dict[str, Event]:
        if session in resolved:
            return resolved[session]
        if session in visiting:
            source.invalid += 1
            return {}
        parent, started, events = sessions[session]
        if parent is not None and parent not in sessions:
            source.invalid += 1
            resolved[session] = {}
            return {}
        inherited = lineage(parent, visiting | {session}) if parent is not None else {}
        result = dict(inherited)
        inherited_turns = {
            event.turn_id for event in inherited.values() if event.turn_id is not None
        }
        inherited_turn_accounting = {
            (event.turn_id, event.accounting_key) for event in inherited.values()
        }
        inherited_contexts = {
            (event.context_at, event.turn_id, event.accounting_key)
            for event in inherited.values()
        }
        for event in events:
            if parent is None:
                result[event.fingerprint] = event
            elif started is None:
                source.invalid += 1
            elif event.turn_id in inherited_turns:
                if (
                    event.turn_id,
                    event.accounting_key,
                ) not in inherited_turn_accounting:
                    source.invalid += 1
            elif (
                event.context_at is not None
                and event.context_at > started
                and event.record.timestamp >= event.context_at
            ):
                result[event.fingerprint] = event
            elif event.fingerprint in inherited or (
                event.context_at is not None
                and event.context_at < started
                and (event.context_at, event.turn_id, event.accounting_key)
                in inherited_contexts
            ):
                continue
            else:
                source.invalid += 1
        resolved[session] = result
        return result

    records = {}
    for session in sessions:
        for event in lineage(session, set()).values():
            records[event.record.event_id] = event.record
    return (
        tuple(records.values()),
        source.coverage(records),
        latest_quota or quota._unknown("codex", now),
    )
