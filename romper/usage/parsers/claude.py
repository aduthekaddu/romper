from datetime import datetime
from pathlib import Path

from romper.usage.model import Counts, Record, identity, number, parse_time
from romper.usage.parsers.common import Source, merge_growing, model_name


def scan(home: Path, now: datetime):
    source = Source("claude", now)
    records: dict[str, Record] = {}
    for path in sorted((home / ".claude/projects").glob("**/*.jsonl")):
        for item in source.jsonl(path):
            if item.get("type") != "assistant":
                continue
            message = item.get("message")
            if not isinstance(message, dict) or "usage" not in message:
                continue
            try:
                usage = message["usage"]
                if not isinstance(usage, dict):
                    raise TypeError("invalid usage")
                mid = message.get("id")
                request = item.get("requestId")
                if not isinstance(mid, str) or not mid:
                    raise ValueError("missing accounting identity")
                eid = identity(
                    "claude", mid, request if isinstance(request, str) else ""
                )
                record = Record(
                    "claude",
                    eid,
                    model_name(message.get("model")),
                    parse_time(item.get("timestamp")),
                    Counts(
                        number(usage["input_tokens"]),
                        number(usage["output_tokens"]),
                        number(usage.get("cache_read_input_tokens", 0)),
                        number(usage.get("cache_creation_input_tokens", 0)),
                    ),
                    now,
                )
                previous = records.get(eid)
                if previous is not None:
                    merged = merge_growing(previous, record)
                    if merged is None:
                        source.invalid += 1
                        continue
                    record = merged
                records[eid] = record
            except (ValueError, TypeError, KeyError, OverflowError):
                source.invalid += 1
    return tuple(records.values()), source.coverage(records)
