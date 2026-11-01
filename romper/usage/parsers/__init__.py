from datetime import datetime
from importlib import import_module
from pathlib import Path

from romper.usage.model import AGENTS, Batch, Coverage, utc_now


def collect(home: Path, *, now: datetime | None = None) -> Batch:
    from romper.usage import quota

    now = now or utc_now()
    records = []
    coverage = []
    codex_quota = quota._unknown("codex", now)
    for agent in AGENTS:
        try:
            parser = import_module(f"{__name__}.{agent}")
            if agent == "codex":
                items, status, codex_quota = parser.scan(home, now)
            else:
                items, status = parser.scan(home, now)
            records.extend(items)
            coverage.append(status)
        except (OSError, ValueError):
            coverage.append(Coverage(agent, "partial", "source-unreadable", now))
    return Batch(
        tuple(records),
        tuple(coverage),
        quota.collect(home, now=now, codex_quota=codex_quota),
        now,
    )
