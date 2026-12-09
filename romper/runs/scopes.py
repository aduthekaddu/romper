"""Exact-unit transient scopes for host run workers."""

import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from romper.runs import RUN_ID_RE, valid_run_id

SERVICE = "romper-runs.service"
UNIT_RE = re.compile(rf"romper-run-{RUN_ID_RE.pattern}-[1-9][0-9]*\.scope")
INVOCATION_ID_RE = re.compile(r"[0-9a-f]{32}")
PROPERTIES = ("LoadState", "ActiveState", "ControlGroup", "BindsTo", "InvocationID")
SYSTEMCTL_TIMEOUT_SECONDS = 5
POLL_SECONDS = 0.05


@dataclass(frozen=True)
class ScopeRecord:
    unit: str
    invocation_id: str | None = None

    def __post_init__(self) -> None:
        if not UNIT_RE.fullmatch(self.unit):
            raise ValueError("scope unit is not a run scope name")
        if self.invocation_id is not None and not INVOCATION_ID_RE.fullmatch(
            self.invocation_id
        ):
            raise ValueError("scope invocation id is not 32 hex digits")


@dataclass(frozen=True)
class Gone:
    pass


@dataclass(frozen=True)
class Owned:
    pass


@dataclass(frozen=True)
class Foreign:
    reason: str


UnitState = Gone | Owned | Foreign


@dataclass(frozen=True)
class Drained:
    pass


@dataclass(frozen=True)
class Refused:
    reason: str


StopResult = Drained | Refused


def unit_name(run_id: str, seq: int) -> str:
    if not valid_run_id(run_id) or type(seq) is not int or seq < 1:
        raise ValueError("scope unit needs a run id and a turn seq of 1 or more")
    return f"romper-run-{run_id}-{seq}.scope"


def launch_argv(record: ScopeRecord, inner_argv: Sequence[str]) -> list[str]:
    return [
        "systemd-run",
        "--system",
        "--scope",
        "--quiet",
        "--collect",
        "--no-ask-password",
        "--expand-environment=no",
        "--slice=system.slice",
        f"--unit={record.unit}",
        "--property=KillMode=control-group",
        "--property=KillSignal=SIGKILL",
        "--property=TimeoutStopSec=5",
        f"--property=BindsTo={SERVICE}",
        f"--property=Before={SERVICE}",
        "--",
        *inner_argv,
    ]


def _systemctl(*args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["systemctl", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _show(unit: str) -> dict[str, str] | None:
    shown = _systemctl("show", "-p", ",".join(PROPERTIES), unit)
    if shown is None or shown.returncode:
        return None
    lines = shown.stdout.splitlines()
    properties = dict(line.split("=", 1) for line in lines if "=" in line)
    if len(lines) != len(PROPERTIES) or set(properties) != set(PROPERTIES):
        return None
    return properties


def _cgroup(cgroup_root: Path, unit: str) -> Path:
    return cgroup_root / "system.slice" / unit


def _read_unit(record: ScopeRecord, cgroup_root: Path) -> UnitState:
    properties = _show(record.unit)
    if properties is None:
        return Foreign("systemctl show failed")
    load = properties["LoadState"]
    dead = properties["ActiveState"] in {"inactive", "failed"}
    if not _cgroup(cgroup_root, record.unit).exists(follow_symlinks=False) and (
        load == "not-found"
        or (load == "loaded" and dead and properties["ControlGroup"] == "")
    ):
        return Gone()
    if load != "loaded":
        return Foreign("unit is not loaded")
    if properties["ControlGroup"] != f"/system.slice/{record.unit}":
        return Foreign("unit ControlGroup is not its own scope cgroup")
    if SERVICE not in properties["BindsTo"].split():
        return Foreign(f"unit is not bound to {SERVICE}")
    if (
        record.invocation_id is not None
        and properties["InvocationID"] != record.invocation_id
    ):
        return Foreign("unit InvocationID differs from the recorded one")
    return Owned()


def _empty(cgroup_root: Path, unit: str) -> bool:
    directory = _cgroup(cgroup_root, unit)
    try:
        events = (directory / "cgroup.events").read_text()
    except FileNotFoundError:
        return not directory.exists(follow_symlinks=False)
    return "populated 0" in events.splitlines()


def _wait_empty(cgroup_root: Path, unit: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not _empty(cgroup_root, unit):
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def _signal(record: ScopeRecord, cgroup_root: Path, grace: float) -> StopResult:
    for name in ("SIGTERM", "SIGKILL"):
        killed = _systemctl("kill", "--kill-whom=all", f"--signal={name}", record.unit)
        if killed is None or killed.returncode:
            state = _read_unit(record, cgroup_root)
            if isinstance(state, Gone) or (
                isinstance(state, Owned) and _empty(cgroup_root, record.unit)
            ):
                return Drained()
            return Refused(f"systemctl kill {name} failed and the scope is not empty")
        if _wait_empty(cgroup_root, record.unit, grace):
            return Drained()
    return Refused("scope still has processes after SIGKILL")


def _kill(handle: subprocess.Popen) -> None:
    handle.kill()
    handle.wait()


def wait_invocation_id(
    handle: subprocess.Popen, record: ScopeRecord, timeout: float
) -> str | None:
    deadline = time.monotonic() + timeout
    while True:
        properties = _show(record.unit)
        if (
            properties is not None
            and properties["LoadState"] == "loaded"
            and INVOCATION_ID_RE.fullmatch(properties["InvocationID"])
        ):
            return properties["InvocationID"]
        if handle.poll() is not None or time.monotonic() >= deadline:
            return None
        time.sleep(POLL_SECONDS)


def stop(
    handle: subprocess.Popen | None,
    record: ScopeRecord,
    *,
    grace: float,
    cgroup_root: Path,
) -> StopResult:
    state = _read_unit(record, cgroup_root)
    if isinstance(state, Gone) and handle is not None and handle.poll() is None:
        _kill(handle)
        state = _read_unit(record, cgroup_root)
    deadline = time.monotonic() + grace
    match state:
        case Owned():
            result = _signal(record, cgroup_root, grace)
        case Gone():
            result = Drained()
        case Foreign(reason=reason):
            result = Refused(reason)
    if handle is not None:
        try:
            handle.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill(handle)
    return result
