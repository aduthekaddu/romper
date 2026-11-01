import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, TextIO

from romper.usage.model import Coverage, Record

MAX_LINE_CHARS = 8 * 1024 * 1024


def jsonl_lines(handle: TextIO) -> Iterator[str | None]:
    while line := handle.readline(MAX_LINE_CHARS + 1):
        if len(line) > MAX_LINE_CHARS:
            while line and not line.endswith("\n"):
                line = handle.readline(MAX_LINE_CHARS + 1)
            yield None
        else:
            yield line


class Source:
    def __init__(self, agent: str, now: datetime):
        self.agent = agent
        self.now = now
        self.found = 0
        self.invalid = 0

    def jsonl(self, path: Path) -> Iterator[dict]:
        self.found += 1
        try:
            with path.open(encoding="utf-8") as handle:
                for line in jsonl_lines(handle):
                    if line is None:
                        self.invalid += 1
                        continue
                    try:
                        item = json.loads(line)
                        if not isinstance(item, dict):
                            raise TypeError("record must be an object")
                        yield item
                    except (ValueError, TypeError):
                        self.invalid += 1
        except (OSError, UnicodeError):
            self.invalid += 1

    def json(self, path: Path) -> dict:
        self.found += 1
        try:
            if path.stat().st_size > 32 * 1024 * 1024:
                raise ValueError("source is too large")
            item = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(item, dict):
                raise TypeError("record must be an object")
            return item
        except (OSError, UnicodeError, ValueError, TypeError):
            self.invalid += 1
            return {}

    def coverage(self, records: object, *, unallocated: bool = False) -> Coverage:
        if self.invalid:
            status, reason = "partial", "invalid-or-unreadable-records"
        elif not self.found or not records:
            status, reason = "unavailable", "no-usage-records"
        elif unallocated:
            status, reason = "unallocated", "historical-time-unknown"
        else:
            status, reason = "complete", ""
        return Coverage(self.agent, status, reason, self.now)


class FileState(NamedTuple):
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


def _state(info: os.stat_result) -> FileState:
    if not stat.S_ISREG(info.st_mode):
        raise OSError("database source must be a regular file")
    return FileState(
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    )


def _file_state(path: Path) -> FileState | None:
    try:
        return _state(path.stat())
    except FileNotFoundError:
        return None


@contextmanager
def read_database(path: Path):
    """Read committed vendor data without creating SQLite sidecars at its source."""
    path = path.resolve()
    sources = {suffix: Path(str(path) + suffix) for suffix in ("", "-wal", "-journal")}
    for _ in range(3):
        with tempfile.TemporaryDirectory(prefix="romper-usage-") as temporary:
            snapshot = Path(temporary) / "usage.sqlite3"
            try:
                before = {
                    suffix: _file_state(source) for suffix, source in sources.items()
                }
                if before[""] is None or (
                    before["-journal"] is not None and before["-journal"].size
                ):
                    continue
                for suffix in ("", "-wal"):
                    expected = before[suffix]
                    if expected is None:
                        continue
                    target = Path(str(snapshot) + suffix)
                    fd = os.open(
                        sources[suffix], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    )
                    with (
                        os.fdopen(fd, "rb") as source,
                        target.open("xb") as copy,
                    ):
                        os.fchmod(copy.fileno(), 0o600)
                        if _state(os.fstat(source.fileno())) != expected:
                            raise OSError("database changed during snapshot")
                        shutil.copyfileobj(source, copy)
                        if _state(os.fstat(source.fileno())) != expected:
                            raise OSError("database changed during snapshot")
                after = {
                    suffix: _file_state(source) for suffix, source in sources.items()
                }
                if after != before:
                    continue
            except OSError:
                continue
            connection = sqlite3.connect(snapshot)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA query_only=ON")
                yield connection
            finally:
                connection.close()
            return
    raise sqlite3.OperationalError(
        "source database snapshot could not be read consistently"
    )


def model_name(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 200:
        raise ValueError("model name is missing")
    if any(ord(char) < 32 for char in value):
        raise ValueError("model name contains controls")
    return value


def merge_growing(previous: Record, current: Record) -> Record | None:
    if previous.model != current.model or (previous.timestamp is None) != (
        current.timestamp is None
    ):
        return None
    old, new = previous.counts.values(), current.counts.values()
    if all(right >= left for left, right in zip(old, new, strict=True)):
        chosen = current
    elif all(left >= right for left, right in zip(old, new, strict=True)):
        chosen = previous
    else:
        return None
    at = (
        min(previous.timestamp, current.timestamp)
        if previous.timestamp is not None
        else None
    )
    return Record(
        chosen.agent,
        chosen.event_id,
        chosen.model,
        at,
        chosen.counts,
        max(previous.observed_at, current.observed_at),
    )
