from datetime import datetime
from pathlib import Path

from romper.usage.model import Coverage


def scan(home: Path, now: datetime):
    return (), Coverage(
        "cursor-agent", "unknown", "no-reliable-local-token-source", now
    )
