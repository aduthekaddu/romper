import json
import math
import os
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from romper.usage.model import AGENTS, Quota, QuotaWindow, iso, parse_time, utc_now
from romper.usage.parsers.common import jsonl_lines

CLAUDE_CAPTURE = Path(".local/state/romper/claude-quota.json")
GROK_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _percentage(value: object) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not 0 <= value <= 10000
    ):
        raise ValueError("invalid percentage")
    return float(value)


def _unknown(agent: str, now: datetime, reason: str = "unavailable") -> Quota:
    return Quota(agent, "unknown", "unknown", now, reason=reason)


def _claude_windows(data: dict) -> tuple[QuotaWindow, ...]:
    windows = []
    for key in ("five_hour", "seven_day", "spend_limit"):
        item = data.get(key)
        if isinstance(item, dict) and "used_percentage" in item and "resets_at" in item:
            windows.append(
                QuotaWindow(
                    key,
                    _percentage(item["used_percentage"]),
                    parse_time(item["resets_at"]),
                )
            )
    return tuple(windows)


def capture_claude(payload: bytes, home: Path, *, now: datetime | None = None) -> None:
    if len(payload) > 1024 * 1024:
        raise ValueError("status line input is too large")
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise TypeError("status line input must be an object")
    limits = data.get("rate_limits")
    now = now or utc_now()
    windows = _claude_windows(limits) if isinstance(limits, dict) else ()
    normalized = {
        "observed_at": iso(now),
        "windows": [
            {
                "name": window.name,
                "used_percent": window.used_percent,
                "resets_at": iso(window.resets_at),
            }
            for window in windows
        ],
    }
    path = home / CLAUDE_CAPTURE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("status line state cannot be a symbolic link")
    path.parent.chmod(0o700)
    fd, temporary = tempfile.mkstemp(prefix=".claude-quota-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(normalized, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _claude(home: Path, now: datetime) -> Quota:
    try:
        path = home / CLAUDE_CAPTURE
        if path.stat().st_size > 64 * 1024:
            raise ValueError("capture is too large")
        data = json.loads(path.read_bytes())
        observed = parse_time(data["observed_at"])
        windows = tuple(
            QuotaWindow(
                item["name"],
                _percentage(item["used_percent"]),
                parse_time(item["resets_at"]),
            )
            for item in data["windows"]
            if item["name"] in ("five_hour", "seven_day", "spend_limit")
        )
        return Quota(
            "claude",
            "known" if windows else "unknown",
            "claude-statusline",
            observed,
            windows,
            "" if windows else "unavailable",
        )
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return _unknown("claude", now)


def _codex(home: Path, now: datetime) -> Quota:
    best = None
    for directory in ("sessions", "archived_sessions"):
        for path in (home / ".codex" / directory).glob("**/*.jsonl"):
            try:
                with path.open(encoding="utf-8") as handle:
                    for line in jsonl_lines(handle):
                        if line is None or '"rate_limits"' not in line:
                            continue
                        try:
                            item = json.loads(line)
                            if not isinstance(item, dict):
                                continue
                            payload = item.get("payload")
                            limits = (
                                payload.get("rate_limits")
                                if isinstance(payload, dict)
                                else None
                            )
                            if not isinstance(limits, dict):
                                continue
                            observed = parse_time(item["timestamp"])
                            windows = tuple(
                                QuotaWindow(
                                    key,
                                    _percentage(limits[key]["used_percent"]),
                                    parse_time(limits[key]["resets_at"]),
                                )
                                for key in ("primary", "secondary")
                                if isinstance(limits.get(key), dict)
                            )
                            if windows and (
                                best is None or observed > best.observed_at
                            ):
                                best = Quota(
                                    "codex", "known", "codex-session", observed, windows
                                )
                        except (ValueError, TypeError, KeyError, OverflowError):
                            continue
            except (OSError, UnicodeError):
                continue
    return best or _unknown("codex", now)


def _grok(home: Path, now: datetime) -> Quota:
    try:
        path = home / ".grok/auth.json"
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("credentials are too large")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            raise TypeError("invalid login map")
        accounts = [
            item
            for item in data.values()
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        ]
        if not accounts:
            raise ValueError("no login")
        account = max(accounts, key=lambda item: str(item.get("create_time", "")))
        if account.get("expires_at") and parse_time(account["expires_at"]) <= now:
            return _unknown("grok", now, "login-expired")
        bearer = account["key"]
        if not bearer or len(bearer) > 16384 or any(ord(c) < 32 for c in bearer):
            raise ValueError("invalid login")
        request = urllib.request.Request(
            GROK_URL,
            headers={"Authorization": "Bearer " + bearer, "Accept": "application/json"},
        )
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=10
        ) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("quota response is too large")
        billing = json.loads(raw)
        config = billing["config"]
        if not isinstance(config, dict):
            raise TypeError("invalid billing configuration")
        period = config.get("currentPeriod", config.get("current_period"))
        if not isinstance(period, dict):
            raise TypeError("missing period")
        reset = parse_time(period.get("end", period.get("resetTime")))
        kind = (
            str(period.get("type", "usage")).lower().removeprefix("usage_period_type_")
        )
        name = (
            kind
            if kind in ("day", "week", "month", "daily", "weekly", "monthly")
            else "usage"
        )
        return Quota(
            "grok",
            "known",
            "grok-cli",
            now,
            (QuotaWindow(name, _percentage(config["creditUsagePercent"]), reset),),
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        urllib.error.URLError,
    ):
        return _unknown("grok", now)


def current(quota: Quota, now: datetime) -> Quota:
    ttl = 300 if quota.source == "grok-cli" else 3600
    age = (now - quota.observed_at).total_seconds()
    if quota.status != "known" or not quota.windows:
        return quota
    if age < -300 or age > ttl:
        return Quota(
            quota.agent, "unknown", quota.source, quota.observed_at, reason="stale"
        )
    windows = tuple(window for window in quota.windows if window.resets_at > now)
    if not windows:
        return Quota(
            quota.agent, "unknown", quota.source, quota.observed_at, reason="expired"
        )
    return Quota(quota.agent, "known", quota.source, quota.observed_at, windows)


def collect(home: Path, *, now: datetime | None = None) -> tuple[Quota, ...]:
    now = now or utc_now()
    known = {
        "claude": _claude(home, now),
        "codex": _codex(home, now),
        "grok": _grok(home, now),
    }
    return tuple(
        current(known[agent], now)
        if agent in known
        else _unknown(agent, now, "unsupported")
        for agent in AGENTS
    )
