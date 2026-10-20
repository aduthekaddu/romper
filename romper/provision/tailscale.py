"""Reuse the host's Tailscale, or install it and join the tailnet.

Runs on the host as root. A running, logged-in tailscaled is used exactly as it
is: romper never runs `tailscale up` on it and never changes its settings.
"""

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from romper.provision import host

STATE = host.ETC / "tailscale.json"
KEYRING = Path("/usr/share/keyrings/tailscale-archive-keyring.gpg")
SOURCE = Path("/etc/apt/sources.list.d/tailscale.list")
REPO = "https://pkgs.tailscale.com/stable/ubuntu"

Runner = Callable[..., subprocess.CompletedProcess]


class TailscaleError(RuntimeError):
    pass


@dataclass(frozen=True)
class Pins:
    version: str
    keyring_sha256: str


def _run(runner: Runner, *argv: str) -> subprocess.CompletedProcess:
    result = runner(list(argv), capture_output=True, text=True)
    if result.returncode:
        raise TailscaleError(f"{' '.join(argv)} failed: {result.stderr.strip()}")
    return result


def status(runner: Runner) -> dict:
    result = runner(["tailscale", "status", "--json"], capture_output=True, text=True)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise TailscaleError(
            "tailscale is installed, but `tailscale status --json` gave no status. "
            "Start tailscaled yourself; romper does not change it."
        ) from None
    if not isinstance(data, dict):
        raise TailscaleError("tailscale status --json did not return an object")
    return data


def tailnet_name(data: dict) -> str:
    return str((data.get("Self") or {}).get("DNSName", "")).rstrip(".")


def install(runner: Runner, pins: Pins, ask_key: Callable[[], str]) -> dict:
    """Add Tailscale's apt repository, install the pinned version and join."""
    _run(runner, "curl", "-fsSLo", str(KEYRING), f"{REPO}/noble.noarmor.gpg")
    digest = _run(runner, "sha256sum", str(KEYRING)).stdout.split()[0]
    if digest != pins.keyring_sha256:
        KEYRING.unlink(missing_ok=True)
        raise TailscaleError("Tailscale's apt key does not match the pinned sha256")
    SOURCE.write_text(f"deb [signed-by={KEYRING}] {REPO} noble main\n")
    _run(runner, "apt-get", "update", "-qq")
    _run(
        runner,
        "apt-get",
        "install",
        "-y",
        "-qq",
        "--no-install-recommends",
        f"tailscale={pins.version}",
    )
    _run(runner, "systemctl", "enable", "--now", "tailscaled.service")
    ask_key()
    key_file = host.SECRETS / "tailscale-auth-key"
    _run(runner, "tailscale", "up", f"--auth-key=file:{key_file}")
    return status(runner)


def ensure(
    pins: Pins,
    ask_key: Callable[[], str],
    *,
    runner: Runner = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    state_path: Path = STATE,
) -> dict:
    """Return the recorded Tailscale state after reusing or installing it."""
    recorded = host.read_json(state_path)
    if which("tailscale") is None:
        data = install(runner, pins, ask_key)
        installed = True
    else:
        data = status(runner)
        installed = bool(recorded.get("installed_by_romper"))
    backend = data.get("BackendState")
    if backend != "Running":
        raise TailscaleError(
            f"Tailscale is installed but its state is {backend!r}, not Running. "
            "romper does not run `tailscale up` on a Tailscale it did not install: "
            "log in yourself, then run ./setup again."
        )
    state = {"installed_by_romper": installed, "tailnet_host": tailnet_name(data)}
    host.write_json(state_path, state)
    return state
