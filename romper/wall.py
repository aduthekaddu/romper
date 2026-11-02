"""What the wall shows about each machine, read from sources the romper user owns."""

import os
import pwd
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from romper import apps, catalog, desktop
from romper.provision import host
from romper.usage.model import utc_now
from romper.usage.store import Ledger

MACHINES = ("host",)
NOT_AGENTS = frozenset({"chrome"})
EXPECTED = (
    OSError,
    ValueError,
    sqlite3.Error,
    subprocess.SubprocessError,
    apps.AppError,
    catalog.CatalogError,
    desktop.DesktopError,
    host.HostError,
)
BACKUP_UNITS = ("romper-backup.service", "romper-backup.timer")
SERVICE_PROPERTIES = "LoadState,ActiveState,Result,ExecMainExitTimestamp"
TIMER_PROPERTIES = "LoadState,ActiveState,NextElapseUSecRealtime"
TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) UTC")
RUNNING = frozenset({"activating", "active", "deactivating", "reloading"})
COUNTS = ("input", "output", "cache_read", "cache_write")

Reader = Callable[[], object]


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def cpu_percent(before: str, after: str) -> float:
    def sample(text: str) -> tuple[int, int]:
        values = [int(v) for v in text.splitlines()[0].split()[1:]]
        idle = values[3] + values[4]
        return sum(values) - idle, sum(values)

    busy_before, total_before = sample(before)
    busy_after, total_after = sample(after)
    elapsed = total_after - total_before
    if elapsed <= 0:
        return 0.0
    return round(100 * (busy_after - busy_before) / elapsed, 1)


def memory(meminfo: str) -> tuple[int, int]:
    fields = {}
    for line in meminfo.splitlines():
        key, _, rest = line.partition(":")
        if rest:
            fields[key] = int(rest.split()[0]) * 1024
    total = fields["MemTotal"]
    return total - fields["MemAvailable"], total


def read_health(proc: Path = Path("/proc")) -> dict:
    before = (proc / "stat").read_text()
    time.sleep(0.25)
    after = (proc / "stat").read_text()
    used, total = memory((proc / "meminfo").read_text())
    return {
        "cpu_percent": cpu_percent(before, after),
        "memory_used_bytes": used,
        "memory_total_bytes": total,
    }


def _real_uid(entry: Path) -> int:
    for line in (entry / "status").read_text().splitlines():
        if line.startswith("Uid:"):
            return int(line.split()[1])
    raise ValueError("process status has no Uid line")


@dataclass(frozen=True)
class Agent:
    name: str
    binary: Path
    checkout: Path | None = None


def _process(entry: Path) -> tuple[set[str], list[str]]:
    paths = set()
    try:
        paths.add(os.readlink(entry / "exe"))
    except OSError:
        pass
    argv = [
        os.fsdecode(arg) for arg in (entry / "cmdline").read_bytes().split(b"\0") if arg
    ]
    for arg in argv[:2]:
        if arg.startswith("/"):
            paths.add(os.path.realpath(arg))
    return paths, argv


def _launches_checkout(argv: list[str], checkout: str) -> bool:
    # The Hermes source launcher execs its bundled Python as `python -I -c`
    # with the checkout on sys.path. Only that program argument counts.
    return argv[1:3] == ["-I", "-c"] and len(argv) > 3 and checkout in argv[3]


def running_agents(proc: Path, uid: int, installed: Mapping[str, Agent]) -> list[dict]:
    agents = {
        app_id: agent for app_id, agent in installed.items() if app_id not in NOT_AGENTS
    }
    binaries = {
        os.path.realpath(agent.binary): app_id for app_id, agent in agents.items()
    }
    # A script-installed app runs as its own interpreter, which names the
    # checkout in its command line rather than as the program.
    checkouts = {
        str(agent.checkout): app_id
        for app_id, agent in agents.items()
        if agent.checkout is not None
    }
    running = set()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if _real_uid(entry) != uid:
                continue
            paths, argv = _process(entry)
        except (OSError, ValueError, IndexError):
            continue
        running.update(binaries[path] for path in paths if path in binaries)
        running.update(
            app_id
            for checkout, app_id in checkouts.items()
            if _launches_checkout(argv, checkout)
        )
    return sorted(
        ({"id": app_id, "name": agents[app_id].name} for app_id in running),
        key=lambda row: row["name"],
    )


def installed_agents() -> dict[str, Agent]:
    recipes = catalog.load()
    state = apps.read_state()
    return {
        app_id: Agent(
            recipe.name,
            apps.binary_path(recipe, state[app_id].get("version")),
            apps.expand(recipe.source.checkout) if recipe.source.checkout else None,
        )
        for app_id, recipe in recipes.items()
        if app_id in state
    }


def read_agents() -> list[dict]:
    return running_agents(
        Path("/proc"), pwd.getpwnam(desktop.USER).pw_uid, installed_agents()
    )


def usage_today(database: Path, now: datetime) -> dict:
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    totals = Ledger(database, read_only=True).report(
        period="day", start=stamp(start), end=stamp(end), machine="host", now=now
    )["totals"]
    priced = totals["priced_usd"]
    complete = totals["cost_usd"] is not None
    return {
        "day": start.strftime("%Y-%m-%d"),
        "tokens": sum(totals[key] for key in COUNTS),
        "cost_usd": priced if complete or Decimal(priced) > 0 else None,
        "cost_complete": complete,
    }


def _timestamp(value: str) -> str | None:
    match = TIMESTAMP.search(value or "")
    return f"{match[1]}T{match[2]}Z" if match else None


def backup_state(
    configured: bool, service: Mapping[str, str], timer: Mapping[str, str]
) -> dict:
    if not configured or timer.get("LoadState") != "loaded":
        state = "not-configured"
    elif service.get("ActiveState") in RUNNING:
        state = "running"
    elif timer.get("ActiveState") != "active":
        state = "paused"
    elif _timestamp(service.get("ExecMainExitTimestamp", "")) is None:
        state = "no-run-since-boot"
    elif service.get("Result") == "success":
        state = "ok"
    else:
        state = "failed"
    return {
        "state": state,
        "last_finished": _timestamp(service.get("ExecMainExitTimestamp", "")),
        "next_run": _timestamp(timer.get("NextElapseUSecRealtime", ""))
        if timer.get("ActiveState") == "active"
        else None,
    }


def properties(text: str) -> dict[str, str]:
    result = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            result[key] = value
    return result


def _show(unit: str, names: str) -> dict[str, str]:
    output = subprocess.run(
        ["systemctl", "show", unit, "--timestamp=utc", f"--property={names}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout
    return properties(output)


def read_backup() -> dict:
    return backup_state(
        os.environ.get("ROMPER_BACKUP_CONFIGURED") == "true",
        _show(BACKUP_UNITS[0], SERVICE_PROPERTIES),
        _show(BACKUP_UNITS[1], TIMER_PROPERTIES),
    )


def capture_thumbnail() -> bytes:
    command = desktop.as_desktop_user(
        [sys.executable, "-I", "-m", "romper.web.thumbnail", "--max-width", "640"],
        desktop.current_env(),
    )
    return subprocess.run(command, capture_output=True, timeout=10, check=True).stdout


@dataclass(frozen=True)
class Wall:
    readers: Mapping[str, Reader]
    capture: Callable[[], bytes]
    clock: Callable[[], datetime] = field(default=utc_now)

    @classmethod
    def default(cls, database: Path) -> "Wall":
        return cls(
            readers={
                "health": read_health,
                "agents": read_agents,
                "usage": lambda: usage_today(database, utc_now()),
                "backup": read_backup,
            },
            capture=capture_thumbnail,
        )


def snapshot(wall: Wall) -> dict:
    machine: dict[str, object] = {
        "id": MACHINES[0],
        "desktop_url": "/",
        "thumbnail_url": f"/romper/api/wall/machines/{MACHINES[0]}/thumbnail",
    }
    for name, read in wall.readers.items():
        try:
            machine[name] = read()
        except EXPECTED:
            machine[name] = None
    return {"generated_at": stamp(wall.clock()), "machines": [machine]}
