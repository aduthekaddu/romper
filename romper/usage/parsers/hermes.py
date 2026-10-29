import sqlite3
from datetime import datetime
from pathlib import Path

from romper.usage.model import Counts, Record, identity, number
from romper.usage.parsers.common import Source, model_name, read_database


def scan(home: Path, now: datetime):
    source = Source("hermes", now)
    database = home / ".hermes/state.db"
    records = []
    if database.is_file():
        source.found += 1
        try:
            with read_database(database) as connection:
                columns = {
                    row["name"]
                    for row in connection.execute(
                        "PRAGMA table_info(session_model_usage)"
                    )
                }
                required = {
                    "session_id",
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                }
                if not required <= columns:
                    raise ValueError("unsupported usage schema")
                for row in connection.execute("SELECT * FROM session_model_usage"):
                    try:
                        keys = [row[name] for name in ("session_id", "model")]
                        keys.extend(
                            row[name]
                            for name in (
                                "billing_provider",
                                "billing_base_url",
                                "billing_mode",
                                "task",
                            )
                            if name in columns
                        )
                        records.append(
                            Record(
                                "hermes",
                                identity("hermes", *keys),
                                model_name(row["model"]),
                                None,
                                Counts(
                                    number(row["input_tokens"]),
                                    number(row["output_tokens"]),
                                    number(row["cache_read_tokens"]),
                                    number(row["cache_write_tokens"]),
                                ),
                                now,
                            )
                        )
                    except (ValueError, TypeError):
                        source.invalid += 1
        except (sqlite3.Error, ValueError):
            source.invalid += 1
    return tuple(records), source.coverage(records, unallocated=True)
