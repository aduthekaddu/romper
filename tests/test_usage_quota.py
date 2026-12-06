import json
from datetime import UTC, datetime, timedelta
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path

import pytest

from romper.usage import quota
from romper.usage.model import AGENTS, Quota, QuotaWindow, iso

NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)


def test_claude_capture_keeps_only_allowlisted_fields_and_is_private(tmp_path):
    payload = {
        "rate_limits": {
            "five_hour": {
                "used_percentage": 25,
                "resets_at": (NOW + timedelta(hours=2)).timestamp(),
            }
        },
        "cwd": "private-location",
        "text": "private-prompt",
        "credential": "private-login",
    }
    quota.capture_claude(json.dumps(payload).encode(), tmp_path, now=NOW)
    path = tmp_path / quota.CLAUDE_CAPTURE
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    raw = path.read_text()
    assert all(
        value not in raw
        for value in ("private-location", "private-prompt", "private-login")
    )
    result = quota.collect(tmp_path, now=NOW)
    claude = next(item for item in result if item.agent == "claude")
    assert claude.status == "known"
    assert claude.windows[0].used_percent == 25
    assert claude.source == "claude-statusline"


def test_status_line_capture_refuses_symlink_without_changing_target(tmp_path):
    import pytest

    path = tmp_path / quota.CLAUDE_CAPTURE
    path.parent.mkdir(parents=True)
    target = tmp_path / "owner-file"
    target.write_text("keep")
    path.symlink_to(target)
    with pytest.raises(ValueError):
        quota.capture_claude(b'{"rate_limits":{}}', tmp_path, now=NOW)
    assert target.read_text() == "keep"


def test_codex_quota_uses_latest_record_time_not_file_time(tmp_path):
    directory = tmp_path / ".codex/sessions"
    directory.mkdir(parents=True)

    def event(at, percent):
        return {
            "type": "event_msg",
            "timestamp": iso(at),
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": percent,
                        "resets_at": (NOW + timedelta(hours=2)).timestamp(),
                    }
                },
            },
        }

    (directory / "first.jsonl").write_text(json.dumps(event(NOW, 35)) + "\n")
    (directory / "second.jsonl").write_text(
        json.dumps(event(NOW - timedelta(minutes=2), 10)) + "\n"
    )
    result = next(
        item for item in quota.collect(tmp_path, now=NOW) if item.agent == "codex"
    )
    assert result.windows[0].used_percent == 35
    assert result.observed_at == NOW


def test_quota_expiration_and_staleness_show_unknown():
    future = NOW + timedelta(hours=2)
    known = Quota(
        "claude",
        "known",
        "claude-statusline",
        NOW,
        (QuotaWindow("five_hour", 40, future),),
    )
    assert quota.current(known, NOW).status == "known"
    assert quota.current(known, NOW + timedelta(hours=1, seconds=1)).reason == "stale"
    expired = Quota(
        "codex", "known", "codex-session", NOW, (QuotaWindow("primary", 40, NOW),)
    )
    assert quota.current(expired, NOW).reason == "expired"


def test_unsupported_and_missing_quota_are_unknown(tmp_path):
    result = quota.collect(tmp_path, now=NOW)
    assert {item.agent for item in result} == set(AGENTS)
    assert all(item.status == "unknown" for item in result)
    assert {item.agent for item in result if item.reason == "unsupported"} == {
        "agy",
        "cursor",
        "cursor-agent",
        "hermes",
        "opencode",
    }


def test_grok_fixed_endpoint_current_login_and_no_credential_writes(
    tmp_path, monkeypatch
):
    path = tmp_path / ".grok/auth.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "account": {
                    "key": "fixture-login",
                    "expires_at": iso(NOW + timedelta(hours=1)),
                }
            }
        )
    )
    original = path.read_bytes()
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return json.dumps(
                {
                    "config": {
                        "creditUsagePercent": 12.5,
                        "currentPeriod": {
                            "type": "USAGE_PERIOD_TYPE_WEEK",
                            "end": iso(NOW + timedelta(days=1)),
                        },
                    }
                }
            ).encode()

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            return Response()

    handlers = []

    def opener(handler):
        handlers.append(handler)
        return Opener()

    monkeypatch.setattr(quota.urllib.request, "build_opener", opener)
    result = next(
        item for item in quota.collect(tmp_path, now=NOW) if item.agent == "grok"
    )
    assert result.status == "known"
    assert result.windows[0].used_percent == 12.5
    assert requests[0].full_url == quota.GROK_URL
    assert requests[0].get_header("Authorization") == "Bearer fixture-login"
    assert isinstance(handlers[0], quota.NoRedirect)
    assert (
        handlers[0].redirect_request(None, None, 302, "", {}, "https://example.com")
        is None
    )
    assert path.read_bytes() == original


def test_expired_grok_login_never_calls_api_or_refreshes(tmp_path, monkeypatch):
    path = tmp_path / ".grok/auth.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "account": {
                    "key": "fixture-login",
                    "expires_at": iso(NOW - timedelta(seconds=1)),
                }
            }
        )
    )
    original = path.read_bytes()

    def unexpected(*args):
        raise AssertionError("expired login must not cause network access")

    monkeypatch.setattr(quota.urllib.request, "build_opener", unexpected)
    result = next(
        item for item in quota.collect(tmp_path, now=NOW) if item.agent == "grok"
    )
    assert result.status == "unknown"
    assert result.reason == "login-expired"
    assert path.read_bytes() == original


def test_truncated_grok_http_response_keeps_other_usage_and_marks_quota_unknown(
    tmp_path, monkeypatch
):
    from romper.usage.parsers import collect

    login = tmp_path / ".grok/auth.json"
    login.parent.mkdir()
    login.write_text(json.dumps({"account": {"key": "fixture-login"}}))
    session = tmp_path / ".codex/sessions/usage.jsonl"
    session.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures/usage/codex.jsonl"
    session.write_text(fixture.read_text())
    capture = {
        "rate_limits": {
            "five_hour": {
                "used_percentage": 25,
                "resets_at": (NOW + timedelta(hours=2)).timestamp(),
            }
        }
    }
    quota.capture_claude(json.dumps(capture).encode(), tmp_path, now=NOW)

    class Socket:
        def makefile(self, *args):
            return BytesIO(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n{}"
            )

    class Opener:
        def open(self, request, timeout):
            response = HTTPResponse(Socket())
            response.begin()
            return response

    monkeypatch.setattr(quota.urllib.request, "build_opener", lambda *args: Opener())
    batch = collect(tmp_path, now=NOW)
    quotas = {item.agent: item for item in batch.quotas}
    assert quotas.keys() == set(AGENTS)
    assert quotas["grok"].status == "unknown"
    assert quotas["claude"].status == "known"
    assert quotas["claude"].windows[0].used_percent == 25
    assert len(batch.records) == 2


def test_collection_reads_codex_session_once_for_usage_and_latest_quota(
    tmp_path, monkeypatch
):
    from romper.usage.parsers import collect

    path = tmp_path / ".codex/sessions/usage.jsonl"
    path.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures/usage/codex.jsonl"
    items = [
        {
            "timestamp": iso(at),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": percent,
                        "resets_at": (NOW + timedelta(hours=2)).timestamp(),
                    }
                },
            },
        }
        for at, percent in ((NOW, 35), (NOW - timedelta(minutes=2), 10))
    ]
    path.write_text(fixture.read_text() + json.dumps(items[0]) + "\n")
    archive = tmp_path / ".codex/archived_sessions/older-quota.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text(json.dumps(items[1]) + "\n")
    original_open = Path.open
    opens = []

    def track_open(source, *args, **kwargs):
        if source in (path, archive):
            opens.append(source)
        return original_open(source, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    batch = collect(tmp_path, now=NOW)
    result = next(item for item in batch.quotas if item.agent == "codex")
    assert result.observed_at == NOW
    assert result.windows[0].used_percent == 35
    assert len(batch.records) == 2
    assert sorted(opens) == sorted((path, archive))


@pytest.mark.parametrize("source_seconds", [1, 3])
def test_collection_completion_bounds_quota_updates_during_scan(
    tmp_path, monkeypatch, source_seconds
):
    from romper.sync import SyncError, decode_batch, encode_batch
    from romper.usage import parsers
    from romper.usage.parsers import codex

    session = tmp_path / ".codex/sessions/usage.jsonl"
    session.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures/usage/codex.jsonl"
    session.write_text(fixture.read_text())
    source_time = NOW + timedelta(seconds=source_seconds)
    completed = NOW + timedelta(seconds=2)
    clock = iter((NOW, completed))
    monkeypatch.setattr(parsers, "utc_now", lambda: next(clock))
    original_scan = codex.scan

    def updated_source(home, now):
        quota.capture_claude(
            json.dumps(
                {
                    "rate_limits": {
                        "five_hour": {
                            "used_percentage": 25,
                            "resets_at": iso(NOW + timedelta(hours=2)),
                        }
                    }
                }
            ).encode(),
            home,
            now=source_time,
        )
        with session.open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "timestamp": iso(source_time),
                        "payload": {
                            "rate_limits": {
                                "primary": {
                                    "used_percent": 35,
                                    "resets_at": iso(NOW + timedelta(hours=2)),
                                }
                            }
                        },
                    }
                )
                + "\n"
            )
        return original_scan(home, now)

    monkeypatch.setattr(codex, "scan", updated_source)
    batch = parsers.collect(tmp_path)
    if source_time > completed:
        with pytest.raises(SyncError, match="quota observation"):
            decode_batch(encode_batch(batch))
        return
    received = decode_batch(encode_batch(batch))
    assert received.collected_at == completed
    assert len(received.records) == 2
    assert sum(item.counts.input for item in received.records) == 150
    quotas = {item.agent: item for item in received.quotas}
    assert quotas["claude"].observed_at == source_time
    assert quotas["codex"].observed_at == source_time
    assert quotas["claude"].windows[0].used_percent == 25
    assert quotas["codex"].windows[0].used_percent == 35


def test_collection_explicit_time_remains_a_fixed_clock(tmp_path, monkeypatch):
    from romper.sync import decode_batch, encode_batch
    from romper.usage import parsers

    def unexpected_clock():
        raise AssertionError("explicit collection time must remain deterministic")

    monkeypatch.setattr(parsers, "utc_now", unexpected_clock)
    assert (
        decode_batch(encode_batch(parsers.collect(tmp_path, now=NOW))).collected_at
        == NOW
    )
