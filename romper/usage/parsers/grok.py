from datetime import datetime
from pathlib import Path

from romper.usage.model import Counts, Record, identity, number, parse_time
from romper.usage.parsers.common import Source, model_name


def scan(home: Path, now: datetime):
    source = Source("grok", now)
    records: dict[str, Record] = {}
    for path in sorted((home / ".grok/sessions").glob("*/*/usage.json")):
        data = source.json(path)
        turns = data.get("turns", [])
        if not isinstance(turns, list):
            source.invalid += 1
            continue
        for turn in turns:
            try:
                turn_id = number(turn["turnNumber"])
                read = number(turn.get("cachedReadTokens", 0))
                write = number(turn.get("cacheCreationTokens", 0))
                uncached = number(number(turn["inputTokens"]) - read - write)
                record = Record(
                    "grok",
                    identity("grok", path.parent.name, turn_id),
                    model_name(turn.get("primaryModelId")),
                    parse_time(turn.get("endedAt")),
                    Counts(uncached, number(turn["outputTokens"]), read, write),
                    now,
                )
                previous = records.get(record.event_id)
                if previous is not None and previous != record:
                    source.invalid += 1
                    continue
                records[record.event_id] = record
            except (KeyError, ValueError, TypeError, OverflowError):
                source.invalid += 1
    return tuple(records.values()), source.coverage(records)
