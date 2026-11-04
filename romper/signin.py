"""Checks for the catalog's coding CLI sessions."""

import base64
import json
import os
import pwd
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from romper import desktop
from romper.usage.model import parse_time

SIGNED_IN = "signed in"
NEEDS_SIGNIN = "needs sign-in"
UNKNOWN = "unknown"
MAX_AUTH = 1024 * 1024
MAX_OUTPUT = 64 * 1024
MAX_PROBE_FILE = 4 * 1024 * 1024
PROBE_SECONDS = 5


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _secret(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _expiry(token: object, expires: object, now: datetime) -> str:
    if not _secret(token):
        return NEEDS_SIGNIN
    try:
        return SIGNED_IN if parse_time(expires) > now else NEEDS_SIGNIN
    except (OSError, OverflowError, ValueError):
        return UNKNOWN


def _expiry_ms(token: object, expires: object, now: datetime) -> str:
    seconds = expires / 1000 if type(expires) is int and abs(expires) < 10**15 else None
    return _expiry(token, seconds, now)


def _any_login(states: Iterable[str]) -> str:
    found = set(states)
    if SIGNED_IN in found:
        return SIGNED_IN
    return UNKNOWN if UNKNOWN in found else NEEDS_SIGNIN


@dataclass(frozen=True)
class _Check:
    home: Path
    command: Path
    runner: Callable[..., subprocess.CompletedProcess]
    now: datetime

    def read(self, name: str) -> dict:
        *directories, filename = name.split("/")
        try:
            with ExitStack() as stack:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
                parent = os.open(self.home, flags)
                stack.callback(os.close, parent)
                for directory in directories:
                    parent = os.open(directory, flags, dir_fd=parent)
                    stack.callback(os.close, parent)
                fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=parent,
                )
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                uid = os.geteuid() or pwd.getpwnam(desktop.USER).pw_uid
                if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
                    raise OSError("credential source is not a user-owned file")
                with os.fdopen(fd, "rb", closefd=False) as source:
                    raw = source.read(MAX_AUTH + 1)
        except FileNotFoundError:
            return {}
        if len(raw) > MAX_AUTH:
            raise OSError("credential source is too large")
        try:
            return _object(json.loads(raw))
        except (UnicodeError, ValueError):
            return {}

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.command.parent}:/usr/bin:/bin",
            "USER": desktop.USER,
            "LOGNAME": desktop.USER,
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
        }
        try:
            session = desktop.current_env()
        except desktop.DesktopError:
            session = {}
        for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
            if key in session:
                env[key] = session[key]
        argv = desktop.as_desktop_user(
            [
                "/usr/bin/timeout",
                "--kill-after=1",
                str(PROBE_SECONDS),
                "/usr/bin/setpriv",
                "--no-new-privs",
                "/usr/bin/prlimit",
                f"--fsize={MAX_PROBE_FILE}:{MAX_PROBE_FILE}",
                str(self.command),
                *args,
            ],
            env,
        )
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            result = self.runner(
                argv,
                cwd=self.home,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                timeout=PROBE_SECONDS + 1,
            )
            stdout.seek(0)
            stderr.seek(0)
            output = stdout.read(MAX_OUTPUT + 1)
            error = stderr.read(MAX_OUTPUT + 1)
        if len(output) + len(error) > MAX_OUTPUT:
            raise OSError("sign-in status output is too large")
        return subprocess.CompletedProcess(
            argv,
            result.returncode,
            output.decode(errors="replace"),
            error.decode(errors="replace"),
        )


def _claude(check: _Check) -> str:
    oauth = _object(check.read(".claude/.credentials.json").get("claudeAiOauth"))
    if oauth:
        state = _expiry_ms(oauth.get("accessToken"), oauth.get("expiresAt"), check.now)
        if state != SIGNED_IN:
            return state
    result = check.run("auth", "status")
    logged_in = _object(json.loads(result.stdout)).get("loggedIn")
    if result.returncode == 0 and logged_in is True:
        return SIGNED_IN
    return NEEDS_SIGNIN if result.returncode == 1 and logged_in is False else UNKNOWN


def _codex(check: _Check) -> str:
    saved = check.read(".codex/auth.json")
    tokens = _object(saved.get("tokens"))
    has_chatgpt_file = "tokens" in saved or saved.get("auth_mode") in (
        "chatgpt",
        "chatgpt_auth_tokens",
    )
    if has_chatgpt_file:
        token = tokens.get("access_token")
        if not _secret(token):
            return NEEDS_SIGNIN
        try:
            _, encoded, _ = token.split(".")
            raw = base64.b64decode(
                encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
            )
            expires = _object(json.loads(raw)).get("exp")
        except (UnicodeError, ValueError):
            return NEEDS_SIGNIN
        if type(expires) is not int:
            return NEEDS_SIGNIN
        if datetime.fromtimestamp(expires, UTC) <= check.now:
            return NEEDS_SIGNIN
    result = check.run("login", "status")
    status = result.stderr.strip().splitlines()
    if result.returncode == 1 and "Not logged in" in status:
        return NEEDS_SIGNIN
    if result.returncode != 0:
        return UNKNOWN
    if "Logged in using ChatGPT" in status:
        return SIGNED_IN if has_chatgpt_file else UNKNOWN
    return (
        SIGNED_IN
        if any(line.startswith("Logged in using ") for line in status)
        else UNKNOWN
    )


def _grok(check: _Check) -> str:
    accounts = [
        account
        for account in check.read(".grok/auth.json").values()
        if isinstance(account, dict) and _secret(account.get("key"))
    ]
    if not accounts:
        return NEEDS_SIGNIN
    account = max(accounts, key=lambda item: str(item.get("create_time", "")))
    return _expiry(account["key"], account.get("expires_at"), check.now)


def _opencode(check: _Check) -> str:
    states = []
    for value in check.read(".local/share/opencode/auth.json").values():
        item = _object(value)
        if item.get("type") == "oauth":
            states.append(
                _expiry_ms(item.get("access"), item.get("expires"), check.now)
            )
        elif item.get("type") in ("api", "wellknown") and _secret(item.get("key")):
            states.append(UNKNOWN)
    return _any_login(states)


_HERMES_LOGINS = (
    ".hermes/auth.json",
    ".hermes/nous_auth.json",
    ".hermes/shared/nous_auth.json",
)


def _hermes_logins(store: dict, now: datetime) -> list[str] | None:
    """Login states in one store, or None when the store holds no known shape."""
    if not any(key in store for key in ("providers", "credential_pool")):
        return None
    states = []
    for value in _object(store.get("providers")).values():
        entry = _object(value)
        states.append(_expiry(entry.get("access_token"), entry.get("expires_at"), now))
    for entries in _object(store.get("credential_pool")).values():
        if not isinstance(entries, list):
            continue
        for value in entries:
            entry = _object(value)
            states.append(
                _expiry(entry.get("access_token"), entry.get("expires_at"), now)
            )
    return states


def _hermes(check: _Check) -> str:
    states = []
    refused = False
    for name in _HERMES_LOGINS:
        try:
            store = check.read(name)
        except OSError:
            # A refused file says nothing about the others.
            refused = True
            continue
        if store:
            known = _hermes_logins(store, check.now)
            states += [UNKNOWN] if known is None else known
    if refused:
        states.append(UNKNOWN)
    return _any_login(states)


def _cursor(check: _Check) -> str:
    result = check.run("status", "--format", "json")
    if result.returncode != 0:
        return UNKNOWN
    report = _object(json.loads(result.stdout))
    status = report.get("status")
    if status in ("unauthenticated", "partially-authenticated"):
        return NEEDS_SIGNIN
    if status == "authenticated" and (
        isinstance(report.get("userInfo"), dict)
        or report.get("message") == "Logged in (user details not available)"
    ):
        return SIGNED_IN
    return UNKNOWN


def _agy(check: _Check) -> str:
    result = check.run(
        "-p", "/usage", "--output-format", "json", "--log-file", "/dev/null"
    )
    if result.returncode != 0:
        for line in result.stderr.splitlines():
            if line.strip().casefold().partition(".")[0] in (
                "authentication required",
                "error: authentication required",
            ):
                return NEEDS_SIGNIN
            if line.startswith("AGY_ERROR: "):
                error = _object(json.loads(line.removeprefix("AGY_ERROR: ")))
                if error.get("status") == "UNAUTHENTICATED":
                    return NEEDS_SIGNIN
        return UNKNOWN
    report = _object(json.loads(result.stdout))
    command = _object(report.get("command"))
    groups = _object(command.get("data")).get("groups")
    if (
        report.get("status") != "SUCCESS"
        or command.get("name") != "usage"
        or not isinstance(groups, list)
    ):
        return UNKNOWN
    for group in groups:
        buckets = _object(group).get("buckets")
        if isinstance(buckets, list) and any(
            type(fraction) in (int, float) and 0 <= fraction <= 1
            for bucket in buckets
            if (fraction := _object(bucket).get("remaining_fraction")) is not None
        ):
            return SIGNED_IN
    return UNKNOWN


_CHECKS = {
    "agy": _agy,
    "claude-code": _claude,
    "codex": _codex,
    "cursor-agent": _cursor,
    "grok": _grok,
    "hermes": _hermes,
    "opencode": _opencode,
}


def cli_state(
    app_id: str,
    home: Path,
    command: Path,
    runner: Callable[..., subprocess.CompletedProcess],
) -> str | None:
    probe = _CHECKS.get(app_id)
    if probe is None:
        return None
    try:
        return probe(_Check(home, command, runner, datetime.now(UTC)))
    except (
        OSError,
        OverflowError,
        ValueError,
        KeyError,
        RecursionError,
        subprocess.TimeoutExpired,
    ):
        return UNKNOWN
