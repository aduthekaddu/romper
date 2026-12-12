"""Start and stop romper's systemd units on the host."""

import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from romper import dock
from romper.provision import host

FIREWALL = "romper-firewall.service"
DESKTOP = "romper-desktop.service"
STREAM = "romper-stream.service"
TUNNEL = "romper-tunnel.service"
ENV = host.ETC / "romper.env"
TUNNEL_TOKEN = host.SECRETS / "tunnel-token"
DESKTOP_USER = "romper"
RUNTIME = Path("/run/romper")

Runner = Callable[..., subprocess.CompletedProcess]


class ServiceError(RuntimeError):
    pass


def become_root() -> None:
    """Run this command again with sudo unless it already runs as root."""
    if os.geteuid() == 0:
        return
    try:
        os.execvp("sudo", ["sudo", "--", sys.argv[0], *sys.argv[1:]])
    except OSError as error:
        raise ServiceError(
            f"this command needs root, and sudo did not run: {error}"
        ) from None


def read_env(path: Path = ENV) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = shlex.split(value)[0] if value else ""
    return values


class Services:
    def __init__(
        self,
        env: dict[str, str],
        runner: Runner = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        proc: Path = Path("/proc"),
    ):
        self.env = env
        self.runner = runner
        self.sleep = sleep
        self.clock = clock
        self.proc = proc

    def ok(self, *argv: str) -> bool:
        return self.runner(list(argv), capture_output=True).returncode == 0

    def systemctl(self, *args: str) -> None:
        result = self.runner(["systemctl", *args], capture_output=True, text=True)
        if result.returncode:
            raise ServiceError(
                f"systemctl {' '.join(args)} failed: {result.stderr.strip()}"
            )

    def as_desktop_user(self, *argv: str) -> bool:
        """Run a check as the romper user, which the loopback firewall admits."""
        return self.ok("runuser", "-u", DESKTOP_USER, "--", *argv)

    def wait(self, ready: Callable[[], bool], unit: str, what: str, seconds: float):
        deadline = self.clock() + seconds
        while not ready():
            if not self.ok("systemctl", "is-active", "--quiet", unit):
                raise ServiceError(
                    f"{unit} stopped before {what}. Read: journalctl -u {unit}"
                )
            if self.clock() > deadline:
                raise ServiceError(
                    f"timed out waiting for {what}. Read: journalctl -u {unit}"
                )
            self.sleep(1)

    def desktop_ready(self) -> bool:
        """The display answers and has its own panel."""
        display = self.env.get("ROMPER_DISPLAY", ":77")
        if not self.as_desktop_user(
            "env",
            f"DISPLAY={display}",
            f"XAUTHORITY={RUNTIME / 'Xauthority'}",
            "xdpyinfo",
        ):
            return False
        try:
            return bool(
                dock.panels(display, self.runner, self.proc, self.sleep, self.clock)
            )
        except dock.DockError as error:
            raise ServiceError(
                f"cannot tell whether {display} has a panel: {error}"
            ) from None

    def http_ready(self, port: str, path: str = "/") -> bool:
        url = f"http://127.0.0.1:{port}{path}"
        return self.as_desktop_user("curl", "-fsS", "-o", "/dev/null", "-m", "2", url)

    def start(self, tunnel_token: Path = TUNNEL_TOKEN) -> list[str]:
        self.systemctl("enable", "--now", FIREWALL, DESKTOP)
        self.wait(self.desktop_ready, DESKTOP, "the Xfce desktop", 120)
        self.systemctl("enable", "--now", STREAM)
        stream_port = self.env["ROMPER_STREAM_PORT"]
        self.wait(lambda: self.http_ready(stream_port), STREAM, "the stream", 90)
        started = [FIREWALL, DESKTOP, STREAM]
        if tunnel_token.exists():
            self.systemctl("enable", "--now", TUNNEL)
            metrics = self.env["ROMPER_TUNNEL_METRICS_PORT"]
            self.wait(
                lambda: self.http_ready(metrics, "/ready"), TUNNEL, "the tunnel", 90
            )
            started.append(TUNNEL)
        return started

    def stop(self) -> None:
        self.systemctl("disable", "--now", TUNNEL, STREAM)
