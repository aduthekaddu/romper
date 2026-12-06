from datetime import datetime
from importlib import import_module
from pathlib import Path

from romper.usage.model import AGENTS, Batch, Coverage, utc_now


def collect(home: Path, *, now: datetime | None = None) -> Batch:
    from romper.usage import quota

    observed_at = now or utc_now()
    records = []
    coverage = []
    codex_quota = quota._unknown("codex", observed_at)
    for agent in AGENTS:
        try:
            parser = import_module(f"{__name__}.{agent.replace('-', '_')}")
            if agent == "codex":
                items, status, codex_quota = parser.scan(home, observed_at)
            else:
                items, status = parser.scan(home, observed_at)
            records.extend(items)
            coverage.append(status)
        except (OSError, ValueError):
            coverage.append(
                Coverage(agent, "partial", "source-unreadable", observed_at)
            )
    return Batch(
        tuple(records),
        tuple(coverage),
        quota.collect(home, now=observed_at, codex_quota=codex_quota),
        now or utc_now(),
    )
