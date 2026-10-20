"""Files romper keeps on the host, and secrets typed at a prompt."""

import getpass
import json
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ETC = Path("/etc/romper")
SECRETS = ETC / "secrets"
SETTINGS = ETC / "romper.toml"
OWNED = Path("/var/lib/romper/owned")


class HostError(RuntimeError):
    pass


def owned(path: Path, *, ledger: Path | None = None) -> bool:
    ledger = OWNED if ledger is None else ledger
    try:
        return str(path) in ledger.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False


def own(path: Path, *, ledger: Path | None = None) -> None:
    ledger = OWNED if ledger is None else ledger
    if owned(path, ledger=ledger):
        return
    ledger.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(f"{path}\n")


def write_private(path: Path, data: bytes) -> None:
    """Replace path with data, readable only by its owner (root on the host)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise HostError(f"{path} does not hold a JSON object")
    return data


def write_json(path: Path, data: dict) -> None:
    write_private(path, json.dumps(data, indent=2, sort_keys=True).encode() + b"\n")


def secret(
    name: str,
    label: str,
    *,
    directory: Path = SECRETS,
    ask: Callable[[str], str] = getpass.getpass,
    interactive: Callable[[], bool] = sys.stdin.isatty,
) -> str:
    """Return the stored secret, or ask for it once and store it."""
    path = directory / name
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    if not interactive():
        raise HostError(
            f"{label} is not stored on the host yet. Run ./setup HOST from a "
            "terminal so you can type it at the prompt."
        )
    value = ask(f"{label} (input is hidden): ").strip()
    if not value:
        raise HostError(f"{label} is required")
    write_private(path, value.encode() + b"\n")
    return value
