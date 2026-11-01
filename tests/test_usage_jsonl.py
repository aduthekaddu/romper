import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from romper.usage import quota
from romper.usage.parsers.common import Source

NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)
LINE_LIMIT = 8 * 1024 * 1024


def guard_reads(monkeypatch, path):
    original_open = Path.open

    class BoundedReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __iter__(self):
            raise AssertionError("JSONL reads must have a size bound")

        def readline(self, size=-1):
            assert 0 < size <= LINE_LIMIT + 1, "JSONL reads must have a size bound"
            return self.handle.readline(size)

    def open_path(target, *args, **kwargs):
        handle = original_open(target, *args, **kwargs)
        return BoundedReader(handle) if target == path else handle

    monkeypatch.setattr(Path, "open", open_path)


def test_jsonl_bounds_reads_and_discards_oversized_record_tail(tmp_path, monkeypatch):
    path = tmp_path / "session.jsonl"
    path.write_text(
        "x" * (LINE_LIMIT + 1) + '{"fragment": true}\n' + '{"valid": true}\n'
    )
    guard_reads(monkeypatch, path)
    source = Source("claude", NOW)
    records = list(source.jsonl(path))
    assert records == [{"valid": True}]
    assert source.invalid == 1
    assert source.coverage(records).status == "partial"


def test_codex_quota_bounds_reads_and_discards_oversized_record_tail(
    tmp_path, monkeypatch
):
    path = tmp_path / ".codex/sessions/session.jsonl"
    path.parent.mkdir(parents=True)

    def event(at, percent):
        return {
            "timestamp": at.isoformat(),
            "payload": {
                "rate_limits": {
                    "primary": {
                        "used_percent": percent,
                        "resets_at": (NOW + timedelta(hours=2)).timestamp(),
                    }
                }
            },
        }

    path.write_text(
        "x" * (LINE_LIMIT + 1)
        + json.dumps(event(NOW, 99))
        + "\n"
        + json.dumps(event(NOW - timedelta(minutes=1), 35))
        + "\n"
    )
    guard_reads(monkeypatch, path)
    result = next(
        item for item in quota.collect(tmp_path, now=NOW) if item.agent == "codex"
    )
    assert result.status == "known"
    assert result.windows[0].used_percent == 35
    assert result.observed_at == NOW - timedelta(minutes=1)
