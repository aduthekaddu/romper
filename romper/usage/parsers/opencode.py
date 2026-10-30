import sqlite3
from datetime import datetime
from pathlib import Path

from romper.usage.model import Counts, Record, identity, number, parse_time
from romper.usage.parsers.common import Source, model_name, read_database


def _record(item: dict, now: datetime) -> Record | None:
    if item.get("role") != "assistant" or "tokens" not in item:
        return None
    tokens = item["tokens"]
    if not isinstance(tokens, dict):
        raise TypeError("invalid counters")
    cache = tokens.get("cache", {})
    if not isinstance(cache, dict):
        raise TypeError("invalid cache counters")
    mid = item.get("id")
    if not isinstance(mid, str) or not mid:
        raise ValueError("missing message identity")
    return Record(
        "opencode",
        identity("opencode", mid),
        model_name(item.get("modelID")),
        parse_time(item["time"]["created"]),
        Counts(
            number(tokens.get("input", 0)),
            number(
                number(tokens.get("output", 0)) + number(tokens.get("reasoning", 0))
            ),
            number(cache.get("read", 0)),
            number(cache.get("write", 0)),
        ),
        now,
    )


def scan(home: Path, now: datetime):
    import json

    source = Source("opencode", now)
    directory = home / ".local/share/opencode"
    database = directory / "opencode.db"
    records: dict[str, Record] = {}
    if database.is_file():
        source.found += 1
        try:
            with read_database(database) as connection:
                for row in connection.execute("SELECT id, data FROM message"):
                    try:
                        item = json.loads(row["data"])
                        if not isinstance(item, dict):
                            raise TypeError("invalid message")
                        item["id"] = row["id"]
                        record = _record(item, now)
                        if record is not None:
                            records[record.event_id] = record
                    except (ValueError, TypeError, KeyError, OverflowError):
                        source.invalid += 1
        except sqlite3.Error:
            source.invalid += 1
    else:
        for path in sorted((directory / "storage/message").glob("*/*.json")):
            item = source.json(path)
            try:
                record = _record(item, now)
                if record is not None:
                    old = records.get(record.event_id)
                    if old is not None and old != record:
                        raise ValueError("conflicting identity")
                    records[record.event_id] = record
            except (ValueError, TypeError, KeyError, OverflowError):
                source.invalid += 1
    return tuple(records.values()), source.coverage(records)
