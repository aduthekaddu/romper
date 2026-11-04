import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime

AGENTS = (
    "claude",
    "codex",
    "opencode",
    "grok",
    "hermes",
    "cursor",
    "agy",
    "cursor-agent",
)
COUNT_FIELDS = ("input", "output", "cache_read", "cache_write")
MAX_COUNT = 2**53 - 1


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def parse_time(value: object) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif type(value) in (int, float) and math.isfinite(value):
        result = datetime.fromtimestamp(value / 1000 if value > 1e12 else value, UTC)
    elif isinstance(value, str):
        result = datetime.fromisoformat(value)
    else:
        raise ValueError("invalid timestamp")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("timestamp needs a timezone")
    return result.astimezone(UTC)


def number(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError("invalid token count")
    return value


def identity(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Counts:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def values(self) -> tuple[int, int, int, int]:
        return self.input, self.output, self.cache_read, self.cache_write


@dataclass(frozen=True)
class Record:
    agent: str
    event_id: str
    model: str
    timestamp: datetime | None
    counts: Counts
    observed_at: datetime


@dataclass(frozen=True)
class Coverage:
    agent: str
    status: str
    reason: str
    observed_at: datetime


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    used_percent: float
    resets_at: datetime


@dataclass(frozen=True)
class Quota:
    agent: str
    status: str
    source: str
    observed_at: datetime
    windows: tuple[QuotaWindow, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class Batch:
    records: tuple[Record, ...]
    coverage: tuple[Coverage, ...]
    quotas: tuple[Quota, ...]
    collected_at: datetime
