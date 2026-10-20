"""Read and check romper.toml, the owner's settings for one host."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
APP_ID = re.compile(r"[a-z][a-z0-9-]{0,30}")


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

    def env(self) -> dict[str, str]:
        """The settings the host's scripts and units read, as shell variables."""
        return {
            "ROMPER_HOSTNAME": self.hostname,
            "ROMPER_AGENT_ROOT": "true" if self.agent_root else "false",
            "ROMPER_MAX_WIDTH": str(self.max_width),
            "ROMPER_MAX_HEIGHT": str(self.max_height),
            "ROMPER_STREAM_PORT": str(self.stream_port),
            "ROMPER_TUNNEL_METRICS_PORT": str(self.tunnel_metrics_port),
            "ROMPER_APPS": "all" if self.apps is None else " ".join(self.apps),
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
    if stream_port == metrics_port:
        raise ConfigError("ports.stream and ports.tunnel_metrics must differ")
    install = _section(data, "apps").get("install", "all")
    if install == "all":
        apps = None
    elif isinstance(install, list) and all(
        isinstance(app, str) and APP_ID.fullmatch(app) for app in install
    ):
        apps = tuple(install)
    else:
        raise ConfigError('apps.install must be "all" or a list of app ids')
    return Config(
        hostname=hostname,
        zone=zone,
        email=email,
        agent_root=agent_root,
        max_width=max_width,
        max_height=max_height,
        stream_port=stream_port,
        tunnel_metrics_port=metrics_port,
        apps=apps,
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
