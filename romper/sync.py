import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.client import HTTPException

from romper.usage.model import (
    AGENTS,
    MAX_COUNT,
    Batch,
    Counts,
    Coverage,
    Quota,
    QuotaWindow,
    Record,
)

MAX_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 100_000
COUNT_FIELDS = {"input", "output", "cache_read", "cache_write"}
QUOTA_SOURCES = {"claude-statusline", "codex-session", "grok-cli", "unknown"}


class SyncError(ValueError):
    pass


def _object(value, fields: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != fields:
        raise SyncError("invalid sync fields")
    return value


def _text(value, *, limit: int = 200) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > limit
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise SyncError("invalid sync text")
    return value


def _time(value) -> datetime:
    if not isinstance(value, str) or len(value) > 35:
        raise SyncError("invalid sync timestamp")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise SyncError("invalid sync timestamp") from None
    if stamp.utcoffset() != timedelta(0):
        raise SyncError("sync timestamps must use UTC")
    return stamp.astimezone(UTC)


def _agent(value) -> str:
    if value not in AGENTS:
        raise SyncError("unsupported sync agent")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SyncError("duplicate sync fields")
        result[key] = value
    return result


def _reason(value) -> str:
    if value == "":
        return ""
    text = _text(value, limit=160)
    if not re.fullmatch(r"[a-zA-Z0-9 _.,()-]+", text):
        raise SyncError("invalid sync reason")
    return text


def decode_batch(payload: bytes) -> Batch:
    if len(payload) > MAX_BYTES:
        raise SyncError("usage report exceeds 16 MiB")
    try:
        data = json.loads(payload, object_pairs_hook=_unique)
    except (ValueError, UnicodeError, RecursionError):
        raise SyncError("invalid sync JSON") from None
    data = _object(data, {"schema", "collected_at", "records", "coverage", "quotas"})
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise SyncError("unsupported sync schema")
    collected_at = _time(data["collected_at"])
    for field, maximum in (
        ("records", MAX_RECORDS),
        ("coverage", len(AGENTS)),
        ("quotas", len(AGENTS)),
    ):
        if not isinstance(data[field], list) or len(data[field]) > maximum:
            raise SyncError("invalid sync collection")
    records = []
    for raw in data["records"]:
        raw = _object(
            raw, {"agent", "event_id", "model", "timestamp", "counts", "observed_at"}
        )
        event_id = _text(raw["event_id"], limit=64)
        if not re.fullmatch(r"[0-9a-f]{64}", event_id):
            raise SyncError("invalid usage identity")
        counts = _object(raw["counts"], COUNT_FIELDS)
        if any(type(n) is not int or not 0 <= n <= MAX_COUNT for n in counts.values()):
            raise SyncError("invalid token count")
        observed_at = _time(raw["observed_at"])
        if observed_at > collected_at:
            raise SyncError("usage observation exceeds collection time")
        timestamp = _time(raw["timestamp"]) if raw["timestamp"] is not None else None
        if timestamp is not None and timestamp > collected_at + timedelta(minutes=5):
            raise SyncError("usage timestamp exceeds collection time")
        records.append(
            Record(
                _agent(raw["agent"]),
                event_id,
                _text(raw["model"]),
                timestamp,
                Counts(**counts),
                observed_at,
            )
        )
    coverage = []
    for raw in data["coverage"]:
        raw = _object(raw, {"agent", "status", "reason", "observed_at"})
        if not isinstance(raw["status"], str) or raw["status"] not in {
            "complete",
            "partial",
            "unavailable",
            "unknown",
            "unallocated",
        }:
            raise SyncError("invalid coverage status")
        observed_at = _time(raw["observed_at"])
        if observed_at > collected_at:
            raise SyncError("coverage observation exceeds collection time")
        coverage.append(
            Coverage(
                _agent(raw["agent"]), raw["status"], _reason(raw["reason"]), observed_at
            )
        )
    quotas = []
    for raw in data["quotas"]:
        raw = _object(
            raw, {"agent", "status", "source", "observed_at", "windows", "reason"}
        )
        if not isinstance(raw["status"], str) or raw["status"] not in {
            "known",
            "unknown",
        }:
            raise SyncError("invalid quota status")
        if not isinstance(raw["source"], str) or raw["source"] not in QUOTA_SOURCES:
            raise SyncError("invalid quota source")
        observed_at = _time(raw["observed_at"])
        if observed_at > collected_at:
            raise SyncError("quota observation exceeds collection time")
        if not isinstance(raw["windows"], list) or len(raw["windows"]) > 8:
            raise SyncError("invalid quota windows")
        windows = []
        for window in raw["windows"]:
            window = _object(window, {"name", "used_percent", "resets_at"})
            percent = window["used_percent"]
            if (
                type(percent) not in (int, float)
                or not 0 <= percent <= 10000
                or not math.isfinite(percent)
            ):
                raise SyncError("invalid quota percentage")
            windows.append(
                QuotaWindow(
                    _text(window["name"], limit=32),
                    float(percent),
                    _time(window["resets_at"]),
                )
            )
        if (raw["status"] == "known") != bool(windows):
            raise SyncError("quota state conflicts with its windows")
        quotas.append(
            Quota(
                _agent(raw["agent"]),
                raw["status"],
                raw["source"],
                observed_at,
                tuple(windows),
                _reason(raw["reason"]),
            )
        )
    for entries in (coverage, quotas):
        if len({entry.agent for entry in entries}) != len(entries):
            raise SyncError("duplicate agent metadata")
    return Batch(tuple(records), tuple(coverage), tuple(quotas), collected_at)


def encode_batch(batch: Batch) -> bytes:
    def timestamp(value):
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        raise TypeError("unsupported usage value")

    payload = json.dumps(
        {"schema": 1, **asdict(batch)},
        default=timestamp,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    if len(payload) > MAX_BYTES:
        raise SyncError("usage report exceeds 16 MiB")
    return payload


def sync_url(endpoint: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise SyncError("use a Tailscale HTTPS endpoint") from None
    hostname = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.ts\.net", hostname)
        or ".." in hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or (port is not None and not 1 <= port <= 65535)
        or any(ord(c) < 33 or ord(c) == 127 for c in endpoint)
    ):
        raise SyncError("use a Tailscale HTTPS endpoint")
    return urllib.parse.urlunsplit(("https", parsed.netloc, "/usage-sync", "", ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def synchronize(endpoint: str, bearer: str, batch: Batch) -> dict:
    url = sync_url(endpoint)
    if not bearer or len(bearer) > 256 or any(c.isspace() for c in bearer):
        raise SyncError("invalid usage-sync token")
    payload = encode_batch(batch)
    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=60) as response:
            if response.status != 200:
                raise SyncError("usage sync was refused")
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise SyncError("usage response exceeds 16 MiB")
        report = json.loads(body)
        if not isinstance(report, dict) or not isinstance(report.get("totals"), dict):
            raise SyncError("invalid usage response")
        return report
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise SyncError("usage-sync token was refused") from None
        if error.code == 413:
            raise SyncError("usage report exceeds the server limit") from None
        raise SyncError("usage sync was refused") from None
    except (OSError, ValueError, HTTPException) as error:
        if isinstance(error, SyncError):
            raise
        raise SyncError("usage sync failed") from None
