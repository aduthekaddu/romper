from datetime import datetime
from importlib import import_module
from pathlib import Path

from romper.usage.model import AGENTS, Batch, Coverage, utc_now


def collect(home: Path, *, now: datetime | None = None) -> Batch:
    from romper.usage import quota

    now = now or utc_now()
    records = []
    coverage = []
    for agent in AGENTS:
        try:
            items, status = import_module(f"{__name__}.{agent}").scan(home, now)
            records.extend(items)
            coverage.append(status)
        except (OSError, ValueError):
            coverage.append(Coverage(agent, "partial", "source-unreadable", now))
    return Batch(tuple(records), tuple(coverage), quota.collect(home, now=now), now)
