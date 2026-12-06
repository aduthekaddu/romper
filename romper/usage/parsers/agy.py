from datetime import datetime
from pathlib import Path

from romper.usage.model import (
    Counts,
    Coverage,
    Record,
    identity,
    iso,
    number,
    parse_time,
)
from romper.usage.parsers.common import Source


def scan(home: Path, now: datetime) -> tuple[tuple[Record, ...], Coverage]:
    source = Source("agy", now)
    records: dict[str, Record] = {}
    brain = home / ".gemini/antigravity-cli/brain"
    for path in sorted(brain.glob("*/.system_generated/logs/transcript.jsonl")):
        session = path.parents[2].name
        for row in source.jsonl(path):
            if row.get("type") != "PLANNER_RESPONSE":
                continue
            try:
                step = number(row["step_index"])
                timestamp = parse_time(row["created_at"])
                counts = Counts(
                    input=number(row["input_tokens"]),
                    output=number(row["output_tokens"]),
                    cache_read=number(row["cache_read_tokens"]),
                )
            except (KeyError, ValueError, OverflowError, OSError):
                source.invalid += 1
                continue
            event_id = identity("agy", session, step, iso(timestamp))
            record = Record("agy", event_id, "unknown", timestamp, counts, now)
            if records.setdefault(event_id, record) != record:
                source.invalid += 1
    coverage = (
        source.coverage(records)
        if records
        else Coverage("agy", "unknown", "no-verified-token-counts", now)
    )
    return tuple(records.values()), coverage
