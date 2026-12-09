"""Exact-unit transient scopes for host run workers."""

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ScopeRecord:
    unit: str
    invocation_id: str | None = None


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
    return f"romper-run-{run_id}-{seq}.scope"


def launch_argv(record: ScopeRecord, inner_argv: Sequence[str]) -> list[str]:
    return list(inner_argv)


def wait_invocation_id(
    handle: subprocess.Popen, record: ScopeRecord, timeout: float
) -> str | None:
    return None


def stop(
    handle: subprocess.Popen | None,
    record: ScopeRecord,
    *,
    grace: float,
    cgroup_root: Path,
) -> StopResult:
    return Refused("not implemented")
