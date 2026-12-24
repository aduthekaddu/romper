"""Exact-unit transient scopes for host run workers."""

import math
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from romper.runs import RUN_ID_RE, valid_run_id

SERVICE = "romper-runs.service"
UNIT_RE = re.compile(rf"romper-run-{RUN_ID_RE.pattern}-[1-9][0-9]*\.scope")
# The same name with the run it belongs to named, for the one reader that
# starts from a scope and asks whose it is. A run id may itself end in a
# dash and digits, and the greedy group then takes the longer run id, which
# is the one `unit_name` would have written.
RUN_SCOPE_RE = re.compile(
    rf"romper-run-(?P<run_id>{RUN_ID_RE.pattern})-[1-9][0-9]*\.scope"
)
INVOCATION_ID_RE = re.compile(r"[0-9a-f]{32}")
PROPERTIES = ("LoadState", "ActiveState", "ControlGroup", "BindsTo", "InvocationID")
SYSTEMCTL_TIMEOUT_SECONDS = 5
SHOW_FLOOR_SECONDS = 1
POLL_SECONDS = 0.05
UNIT_READ_SECONDS = 1
LAUNCHER_ALIVE = "systemd-run did not exit after SIGKILL"
UNREADABLE = "scope cgroup could not be read"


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
    invocation_id: str


@dataclass(frozen=True)
class Foreign:
    reason: str


UnitState = Gone | Owned | Foreign
Cgroup = Literal["absent", "empty", "populated"]
Drain = Literal["drained", "waiting", "timed out"]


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


def live_run_ids(cgroup_root: Path) -> set[str] | None:
    """Every run with a scope of its own that still holds a process, by run id,
    or None when the slice could not be listed.

    One listing of the slice answers it for every run at once, and it answers
    from the kernel rather than from a row: a scope's cgroup directory holds
    the processes inside it, and its `cgroup.events` says whether any are left.
    A run id read this way says which rows may still have a worker. It names no
    unit to act on, because every stop goes to the unit a launch recorded.

    A scope directory this root cannot read counts as holding a process, for
    the reason `drained` refuses a scope it cannot read: nothing then proves
    what is still inside it. A slice that is missing, is not cgroup v2 or
    cannot be listed is no answer at all, never an empty one: an empty set says
    no run has a live worker, and a listing that failed has not read that.
    """
    live: set[str] = set()
    try:
        _check_slice(cgroup_root)
        entries = sorted((cgroup_root / "system.slice").iterdir())
    except OSError:
        return None
    for entry in entries:
        found = RUN_SCOPE_RE.fullmatch(entry.name)
        if found is None:
            continue
        try:
            events = (entry / "cgroup.events").read_text().splitlines()
        except OSError:
            live.add(found["run_id"])
            continue
        if "populated 0" not in events:
            live.add(found["run_id"])
    return live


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


def _systemctl(
    *args: str, timeout: float = SYSTEMCTL_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["systemctl", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _show(unit: str, deadline: float = math.inf) -> dict[str, str] | None:
    timeout = max(
        SHOW_FLOOR_SECONDS,
        min(SYSTEMCTL_TIMEOUT_SECONDS, deadline - time.monotonic()),
    )
    shown = _systemctl("show", "-p", ",".join(PROPERTIES), unit, timeout=timeout)
    if shown is None or shown.returncode:
        return None
    lines = shown.stdout.splitlines()
    properties = dict(line.split("=", 1) for line in lines if "=" in line)
    if len(lines) != len(PROPERTIES) or set(properties) != set(PROPERTIES):
        return None
    return properties


def _check_slice(cgroup_root: Path) -> None:
    if not (cgroup_root / "system.slice" / "cgroup.events").is_file():
        raise OSError("cgroup root has no cgroup v2 system.slice")


def cgroup_state(cgroup_root: Path, unit: str) -> Cgroup:
    """What a system unit's own cgroup holds: `absent` once the directory has
    gone, `empty` when its `cgroup.events` reads `populated 0`, else
    `populated`. A directory that is there and cannot be read raises, and so
    does a host with no cgroup v2 slice to look in, so no caller can mistake
    either for a unit that has gone."""
    directory = cgroup_root / "system.slice" / unit
    for attempt in range(2):
        try:
            events = (directory / "cgroup.events").read_text().splitlines()
            return "empty" if "populated 0" in events else "populated"
        except OSError:
            if not directory.exists(follow_symlinks=False):
                _check_slice(cgroup_root)
                return "absent"
            if attempt:
                raise


def _foreign_reason(record: ScopeRecord, properties: dict[str, str]) -> str | None:
    if properties["LoadState"] != "loaded":
        return "unit is not loaded"
    if properties["ControlGroup"] != f"/system.slice/{record.unit}":
        return "unit ControlGroup is not its own scope cgroup"
    if SERVICE not in properties["BindsTo"].split():
        return f"unit is not bound to {SERVICE}"
    if not INVOCATION_ID_RE.fullmatch(properties["InvocationID"]):
        return "unit has no InvocationID"
    if (
        record.invocation_id is not None
        and properties["InvocationID"] != record.invocation_id
    ):
        return "unit InvocationID differs from the recorded one"
    return None


def _read_unit(
    record: ScopeRecord, cgroup_root: Path, deadline: float = math.inf
) -> UnitState:
    try:
        if not (cgroup_root / "system.slice" / "cgroup.events").is_file():
            return Foreign("cgroup root has no cgroup v2 system.slice")
        for _ in range(2):
            properties = _show(record.unit, deadline)
            if properties is None:
                return Foreign("systemctl show failed")
            absent = cgroup_state(cgroup_root, record.unit) == "absent"
            if properties["ControlGroup"] or absent:
                break
    except OSError as error:
        return Foreign(f"{UNREADABLE}: {error}")
    load = properties["LoadState"]
    dead = properties["ActiveState"] in {"inactive", "failed"}
    if absent and (
        load == "not-found"
        or (load == "loaded" and dead and properties["ControlGroup"] == "")
    ):
        return Gone()
    reason = _foreign_reason(record, properties)
    if reason is not None:
        return Foreign(reason)
    return Owned(properties["InvocationID"])


def _drain(cgroup: Cgroup, unit: UnitState | None, expired: bool) -> Drain:
    if cgroup == "empty" or (cgroup == "absent" and isinstance(unit, Gone)):
        return "drained"
    return "timed out" if expired else "waiting"


def _wait_drained(record: ScopeRecord, cgroup_root: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    unit: UnitState | None = None
    read_at = -math.inf
    while True:
        now = time.monotonic()
        expired = now >= deadline
        cgroup = cgroup_state(cgroup_root, record.unit)
        if cgroup == "absent" and (expired or now - read_at >= UNIT_READ_SECONDS):
            unit, read_at = _read_unit(record, cgroup_root, deadline), now
        drain = _drain(cgroup, unit, expired)
        if drain != "waiting":
            return drain == "drained"
        time.sleep(POLL_SECONDS)


def drained(
    record: ScopeRecord, *, cgroup_root: Path, deadline: float = math.inf
) -> bool:
    """Whether this scope holds no process any more, asked once and without
    signalling it.

    It is `_wait_drained`'s question with no wait, for a caller that only
    wants to know whether a worker it already signalled has gone: a scope this
    root cannot read as its own is never called drained, because nothing then
    proves what is still inside it.

    `deadline` is the caller's own, in `time.monotonic` terms, and bounds the
    unit read this asks for when the cgroup is gone: a caller with a budget for
    a run of these gives what is left of it, down to the read's own floor.
    """
    try:
        cgroup = cgroup_state(cgroup_root, record.unit)
        unit = _read_unit(record, cgroup_root, deadline) if cgroup == "absent" else None
    except OSError:
        return False
    return _drain(cgroup, unit, expired=True) == "drained"


def _signal(record: ScopeRecord, cgroup_root: Path, grace: float) -> StopResult:
    for name in ("SIGTERM", "SIGKILL"):
        killed = _systemctl("kill", "--kill-whom=all", f"--signal={name}", record.unit)
        if killed is None or killed.returncode:
            state = _read_unit(record, cgroup_root)
            if isinstance(state, Gone) or (
                isinstance(state, Owned) and _wait_drained(record, cgroup_root, 0)
            ):
                return Drained()
            return Refused(f"systemctl kill {name} failed and the scope is not empty")
        if _wait_drained(record, cgroup_root, grace):
            return Drained()
        if name == "SIGTERM":
            match _read_unit(record, cgroup_root):
                case Gone():
                    return Drained()
                case Foreign(reason=reason):
                    return Refused(reason)
    return Refused("scope still has processes after SIGKILL")


def _kill(handle: subprocess.Popen, timeout: float) -> bool:
    handle.kill()
    try:
        handle.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def wait_invocation_id(
    handle: subprocess.Popen, record: ScopeRecord, timeout: float
) -> str | None:
    deadline = time.monotonic() + timeout
    while True:
        properties = _show(record.unit)
        if properties is not None and _foreign_reason(record, properties) is None:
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
    deadline = time.monotonic() + grace
    state = _read_unit(record, cgroup_root)
    if isinstance(state, Gone) and handle is not None and handle.poll() is None:
        if not _kill(handle, grace):
            return Refused(LAUNCHER_ALIVE)
        state = _read_unit(record, cgroup_root)
    match state:
        case Owned(invocation_id=invocation_id):
            pinned = ScopeRecord(record.unit, invocation_id)
            try:
                result = _signal(pinned, cgroup_root, grace)
            except OSError as error:
                result = Refused(f"{UNREADABLE}: {error}")
        case Gone():
            result = Drained()
        case Foreign(reason=reason):
            result = Refused(reason)
    if handle is not None:
        if isinstance(result, Refused):
            deadline = time.monotonic()
        try:
            handle.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            if not _kill(handle, grace):
                return Refused(LAUNCHER_ALIVE)
    return result
