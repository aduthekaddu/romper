"""Read and check romper.toml, the owner's settings for one host."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from romper import runs

DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
APP_ID = re.compile(r"[a-z][a-z0-9-]{0,30}")

# The run service's two reserved ports. Nothing listens on either one: the
# service's only door is the root-private Unix socket the daemon binds, and
# `runs_https` is the port Tailscale Serve answers on. The numbers are
# reserved here, in `romper/display.py`'s allocator and in the firewall's
# `@ports` set, so no display stream and no later service can take them.
RUNS_PORT = 8786
RUNS_HTTPS_PORT = 8445

BACKUP_INCLUDES = (
    ".claude",
    ".codex",
    ".grok",
    ".hermes",
    ".cursor",
    ".local/share/opencode",
    "projects",
    ".config",
    ".local/share/keyrings",
)
BACKUP_EXCLUDES = (
    "**/.cache",
    "**/Cache",
    "**/Code Cache",
    "**/GPUCache",
    "**/node_modules",
    "**/build",
    "**/dist",
    "**/__pycache__",
)
BACKUP_CREDENTIALS = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "B2_ACCOUNT_ID",
        "B2_ACCOUNT_KEY",
        "AZURE_ACCOUNT_NAME",
        "AZURE_ACCOUNT_KEY",
        "RESTIC_REST_USERNAME",
        "RESTIC_REST_PASSWORD",
        "OS_AUTH_URL",
        "OS_USERNAME",
        "OS_PASSWORD",
        "OS_PROJECT_NAME",
        "OS_REGION_NAME",
    }
)


@dataclass(frozen=True)
class Retention:
    hourly: int = 24
    daily: int = 7
    weekly: int = 4
    monthly: int = 6


@dataclass(frozen=True)
class BackupConfig:
    repository: str
    includes: tuple[str, ...] = BACKUP_INCLUDES
    excludes: tuple[str, ...] = BACKUP_EXCLUDES
    schedule: str = "hourly"
    paused: bool = False
    retention: Retention = Retention()
    credentials: tuple[str, ...] = ()


def backup_section(data: dict) -> BackupConfig | None:
    if "backup" not in data:
        return None
    section = _section(data, "backup")
    known = {
        "repository",
        "includes",
        "excludes",
        "schedule",
        "paused",
        "retention",
        "credentials",
    }
    if section.keys() - known:
        raise ConfigError("backup has unknown settings")
    repository = section.get("repository")
    if (
        not isinstance(repository, str)
        or not repository.strip()
        or repository != repository.strip()
        or repository.startswith("-")
        or any(ord(c) < 32 for c in repository)
        or re.search(r"://[^/]*@", repository)
        or re.match(r"sftp:[^/@]*:[^/@]*@", repository)
        or "?" in repository
        or "#" in repository
    ):
        raise ConfigError(
            "backup.repository must be a restic destination without embedded credentials"
        )
    if repository.startswith("local:"):
        repository = repository.removeprefix("local:")
    if not re.match(r"[a-z][a-z0-9+.-]*:", repository):
        if not repository.startswith("/"):
            raise ConfigError("a local backup repository must use an absolute path")
        repository = str(Path(repository))
    paths = {}
    for key, default in (("includes", BACKUP_INCLUDES), ("excludes", BACKUP_EXCLUDES)):
        value = section.get(key, list(default))
        if (
            not isinstance(value, list)
            or not all(
                isinstance(p, str)
                and p
                and not p.startswith(("/", "-", "~"))
                and ".." not in p.split("/")
                and not any(ord(c) < 32 for c in p)
                for p in value
            )
            or (key == "includes" and not value)
        ):
            raise ConfigError(
                f"backup.{key} must be relative paths or patterns inside the romper home"
            )
        if key == "includes" and any(any(c in p for c in "*?[") for p in value):
            raise ConfigError("backup.includes must be literal relative paths")
        paths[key] = tuple(value)
    schedule = section.get("schedule", "hourly")
    if (
        not isinstance(schedule, str)
        or not schedule
        or len(schedule) > 200
        or any(ord(c) < 32 or c == "%" for c in schedule)
    ):
        raise ConfigError(
            "backup.schedule must be a systemd calendar expression without control characters or specifiers"
        )
    paused = section.get("paused", False)
    if type(paused) is not bool:
        raise ConfigError("backup.paused must be true or false")
    retention = _section(section, "retention")
    if retention.keys() - {"hourly", "daily", "weekly", "monthly"}:
        raise ConfigError("backup.retention has unknown settings")
    policy = Retention(
        **{
            key: _integer(retention, "backup.retention", key, default, 0, 10000)
            for key, default in (
                ("hourly", 24),
                ("daily", 7),
                ("weekly", 4),
                ("monthly", 6),
            )
        }
    )
    if not any((policy.hourly, policy.daily, policy.weekly, policy.monthly)):
        raise ConfigError("backup.retention must retain at least one snapshot")
    credentials = section.get(
        "credentials",
        ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]
        if repository.startswith("s3:")
        else [],
    )
    if not isinstance(credentials, list) or not all(
        isinstance(c, str) and c in BACKUP_CREDENTIALS for c in credentials
    ):
        raise ConfigError("backup.credentials contains unsupported environment names")
    return BackupConfig(
        repository=repository,
        schedule=schedule,
        paused=paused,
        retention=policy,
        credentials=tuple(dict.fromkeys(credentials)),
        **paths,
    )


@dataclass(frozen=True)
class NotifyConfig:
    server: str = "https://ntfy.sh"
    token: bool = False
    details: bool = False


def notify_section(data: dict) -> NotifyConfig | None:
    if "notify" not in data:
        return None
    section = _section(data, "notify")
    if section.keys() - {"server", "token", "details"}:
        raise ConfigError("notify has unknown settings")
    server = section.get("server", NotifyConfig.server)
    parts = urlsplit(server) if isinstance(server, str) else None
    if (
        parts is None
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not DNS_NAME.fullmatch(parts.hostname)
    ):
        raise ConfigError("notify.server must be an https:// address with no path")
    token = section.get("token", False)
    details = section.get("details", False)
    if type(token) is not bool or type(details) is not bool:
        raise ConfigError("notify.token and notify.details must be true or false")
    return NotifyConfig(server=server.rstrip("/"), token=token, details=details)


def check_runs_section(data: dict) -> None:
    """Check the shape of an optional [runs] section, and nothing else.

    The owner's Mac reads this file to install a host, so this reads no path
    from disk: every [runs.repos.SLUG] path belongs to the host. The host's own
    run commands apply the owner, mode and ancestry rules when they use it.
    """
    if "runs" not in data:
        return
    try:
        runs.parse_runs_table(data["runs"])
    except runs.RunError as error:
        raise ConfigError(error.message) from None


def load_backup(path: Path) -> BackupConfig | None:
    try:
        return backup_section(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, tomllib.TOMLDecodeError):
        raise ConfigError("backup settings could not be read as TOML") from None


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    hostname: str
    zone: str
    email: str
    agent_root: bool
    max_width: int
    max_height: int
    stream_port: int
    tunnel_metrics_port: int
    # The catalog apps setup installs; None means all of them.
    apps: tuple[str, ...] | None = None
    backup: BackupConfig | None = None
    mcp_port: int = 8782
    mcp_https_port: int = 8443
    web_port: int = 8783
    runs_port: int = RUNS_PORT
    runs_https_port: int = RUNS_HTTPS_PORT
    notify: NotifyConfig | None = None
    fast_enabled: bool = False
    fast_clipboard: bool = True
    fast_stream_port: int = 8784
    fast_https_port: int = 8444
    fast_media_port: int = 8785
    record_max_duration: int = 3600
    record_max_bytes: int = 5 * 1024**3
    record_max_age: int = 7 * 86400

    def env(self) -> dict[str, str]:
        """The settings the host's scripts and units read, as shell variables."""
        return {
            "ROMPER_HOSTNAME": self.hostname,
            "ROMPER_AGENT_ROOT": "true" if self.agent_root else "false",
            "ROMPER_MAX_WIDTH": str(self.max_width),
            "ROMPER_MAX_HEIGHT": str(self.max_height),
            "ROMPER_STREAM_PORT": str(self.stream_port),
            "ROMPER_TUNNEL_METRICS_PORT": str(self.tunnel_metrics_port),
            "ROMPER_MCP_PORT": str(self.mcp_port),
            "ROMPER_MCP_HTTPS_PORT": str(self.mcp_https_port),
            "ROMPER_WEB_PORT": str(self.web_port),
            "ROMPER_RUNS_PORT": str(self.runs_port),
            "ROMPER_RUNS_HTTPS_PORT": str(self.runs_https_port),
            "ROMPER_FAST_ENABLED": "true" if self.fast_enabled else "false",
            "ROMPER_FAST_CLIPBOARD": "true" if self.fast_clipboard else "false",
            "ROMPER_FAST_STREAM_PORT": str(self.fast_stream_port),
            "ROMPER_FAST_HTTPS_PORT": str(self.fast_https_port),
            "ROMPER_FAST_MEDIA_PORT": str(self.fast_media_port),
            "ROMPER_RECORD_MAX_DURATION": str(self.record_max_duration),
            "ROMPER_RECORD_MAX_BYTES": str(self.record_max_bytes),
            "ROMPER_RECORD_MAX_AGE": str(self.record_max_age),
            "ROMPER_APPS": "all" if self.apps is None else " ".join(self.apps),
            "ROMPER_BACKUP_CONFIGURED": "true" if self.backup else "false",
            "ROMPER_NOTIFY_CONFIGURED": "true" if self.notify else "false",
        }


def _section(data: dict, name: str) -> dict:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] must be a table")
    return section


def _string(section: dict, where: str, key: str, pattern: re.Pattern) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ConfigError(f"{where}.{key} is missing or invalid")
    return value


def _integer(section: dict, where: str, key: str, default: int, low: int, high: int):
    value = section.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{where}.{key} must be a whole number from {low} to {high}")
    return value


def parse(data: dict) -> Config:
    access = _section(data, "access")
    desktop = _section(data, "desktop")
    ports = _section(data, "ports")
    hostname = _string(access, "access", "hostname", DNS_NAME)
    zone = _string(access, "access", "zone", DNS_NAME)
    if not hostname.endswith("." + zone):
        raise ConfigError("access.hostname must be a name inside access.zone")
    email = _string(access, "access", "email", EMAIL).lower()
    agent_root = desktop.get("agent_root", False)
    if not isinstance(agent_root, bool):
        raise ConfigError("desktop.agent_root must be true or false")
    max_width = _integer(desktop, "desktop", "max_width", 3840, 1024, 7680)
    max_height = _integer(desktop, "desktop", "max_height", 2160, 768, 4320)
    if max_width % 2 or max_height % 2:
        raise ConfigError("desktop.max_width and desktop.max_height must be even")
    stream_port = _integer(ports, "ports", "stream", 8780, 1024, 65535)
    metrics_port = _integer(ports, "ports", "tunnel_metrics", 8781, 1024, 65535)
    mcp_port = _integer(ports, "ports", "mcp", 8782, 1024, 65535)
    mcp_https_port = _integer(ports, "ports", "mcp_https", 8443, 1024, 65535)
    web_port = _integer(ports, "ports", "web", 8783, 1024, 65535)
    runs_port = _integer(ports, "ports", "runs", RUNS_PORT, 1024, 65535)
    runs_https_port = _integer(
        ports, "ports", "runs_https", RUNS_HTTPS_PORT, 1024, 65535
    )
    tcp_ports = {
        stream_port,
        metrics_port,
        mcp_port,
        mcp_https_port,
        web_port,
        runs_port,
        runs_https_port,
    }
    if len(tcp_ports) != 7:
        raise ConfigError("romper TCP ports must differ")
    fast_lane = _section(data, "fast_lane")
    if fast_lane.keys() - {"enabled", "clipboard"}:
        raise ConfigError("fast_lane has unknown settings")
    fast_enabled = fast_lane.get("enabled", False)
    if type(fast_enabled) is not bool:
        raise ConfigError("fast_lane.enabled must be true or false")
    fast_clipboard = fast_lane.get("clipboard", True)
    if type(fast_clipboard) is not bool:
        raise ConfigError("fast_lane.clipboard must be true or false")
    fast_stream_port = _integer(ports, "ports", "fast_stream", 8784, 1024, 65535)
    fast_https_port = _integer(ports, "ports", "fast_https", 8444, 1024, 65535)
    fast_media_port = _integer(ports, "ports", "fast_media", 8785, 1024, 65535)
    if fast_enabled and len(tcp_ports | {fast_stream_port, fast_https_port}) != 9:
        raise ConfigError("romper TCP ports must differ when the fast lane is enabled")
    install = _section(data, "apps").get("install", "all")
    if install == "all":
        apps = None
    elif isinstance(install, list) and all(
        isinstance(app, str) and APP_ID.fullmatch(app) for app in install
    ):
        apps = tuple(install)
    else:
        raise ConfigError('apps.install must be "all" or a list of app ids')
    recording = _section(data, "recording")
    if recording.keys() - {"max_duration", "max_bytes", "max_age"}:
        raise ConfigError("recording has unknown settings")
    check_runs_section(data)
    return Config(
        record_max_duration=_integer(
            recording, "recording", "max_duration", 3600, 1, 86400
        ),
        record_max_bytes=_integer(
            recording, "recording", "max_bytes", 5 * 1024**3, 4 * 1024**2, 1024**4
        ),
        record_max_age=_integer(
            recording, "recording", "max_age", 7 * 86400, 1, 365 * 86400
        ),
        hostname=hostname,
        zone=zone,
        email=email,
        agent_root=agent_root,
        max_width=max_width,
        max_height=max_height,
        stream_port=stream_port,
        tunnel_metrics_port=metrics_port,
        mcp_port=mcp_port,
        mcp_https_port=mcp_https_port,
        web_port=web_port,
        runs_port=runs_port,
        runs_https_port=runs_https_port,
        fast_enabled=fast_enabled,
        fast_clipboard=fast_clipboard,
        fast_stream_port=fast_stream_port,
        fast_https_port=fast_https_port,
        fast_media_port=fast_media_port,
        apps=apps,
        backup=backup_section(data),
        notify=notify_section(data),
    )


def load(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            f"{path} not found. Copy config/romper.example.toml to romper.toml "
            "and fill in your values."
        ) from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path} is not valid TOML: {error}") from None
    return parse(data)
