"""The worker boundary shared by the run driver and readiness checks."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from romper.runs import AgentConfig, launcher, usage
    from romper.runs.egress import WorkerEgress
    from romper.runs.layout import RunsLayout
    from romper.runs.readiness import Reason, WorkerPin
    from romper.runs.transitions import Control, TurnOutcome


class Transport(Enum):
    APP_SERVER = auto()
    ACP = auto()
    NDJSON_BIDI = auto()
    NDJSON_ONESHOT = auto()


class Steer(Enum):
    PROTOCOL = auto()
    STDIN = auto()
    NONE = auto()


class Interrupt(Enum):
    PROTOCOL = auto()
    SIGINT = auto()


class Resume(Enum):
    THREAD = auto()
    SESSION = auto()
    NONE = auto()


class Usage(Enum):
    PROTOCOL = auto()
    NONE = auto()


@dataclass(frozen=True)
class TmpfsFile:
    path: Path
    mode: int


@dataclass(frozen=True)
class BoundData:
    path: Path
    additional_paths: tuple[Path, ...] = ()

    @property
    def paths(self) -> tuple[Path, ...]:
        return (self.path, *self.additional_paths)


CredentialTarget = TmpfsFile | BoundData


@dataclass(frozen=True)
class NdjsonEvent:
    kind: str
    event: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class NdjsonInput:
    template: str
    text: str


@dataclass(frozen=True)
class NdjsonFrames:
    kind: str
    session: tuple[str, str] | None
    terminal: tuple[str, str] | None
    events: tuple[NdjsonEvent, ...]
    arguments: tuple[str, ...] = ()
    resume_arguments: tuple[str, ...] = ()
    prompt_stdin: bool = False
    outcomes: tuple[tuple[str, str], ...] = (
        ("completed", "completed"),
        ("interrupted", "interrupted"),
    )
    input: NdjsonInput | None = None
    # The pointer and value that mark the session frame a turn opens with, for a
    # worker whose other frames share its kind. Without it every one opens a turn.
    opening: tuple[str, str] | None = None
    usage_mapper: (
        Callable[[], Callable[[dict[str, object]], usage.Advance | usage.Fault | None]]
        | None
    ) = None


@dataclass(frozen=True)
class AdapterSpec:
    key: str
    catalog_id: str | None
    transport: Transport
    steer: Steer
    interrupt: Interrupt
    resume: Resume
    usage: Usage
    credential: CredentialTarget | None
    gui: bool
    ledger_agent: str | None
    ndjson: NdjsonFrames | None = None
    acp_arguments: tuple[str, ...] = ()
    flags_verified: bool = True

    @property
    def requires_pin(self) -> bool:
        return self.catalog_id is not None or self.transport is not Transport.APP_SERVER


def credential_target(
    spec: AdapterSpec, setting: AgentConfig
) -> CredentialTarget | None:
    path = setting.credential_path
    return spec.credential if path is None else BoundData(path)


def capability_words(spec: AdapterSpec) -> dict[str, object]:
    """One row's capabilities as a client reads them: the lower-case name of
    each enum member, and whether the row may be launched with a screen.

    The words live beside the enums, so discovery and a run's own view name a
    capability the same way and a renamed member changes one place.
    """
    return {
        "steer": spec.steer.name.lower(),
        "interrupt": spec.interrupt.name.lower(),
        "resume": spec.resume.name.lower(),
        "usage": spec.usage.name.lower(),
        "gui": spec.gui,
    }


@dataclass(frozen=True)
class LaunchContext:
    layout: RunsLayout
    worktree: Path
    home_dir: Path
    lock_fd: int
    sandbox: launcher.WorkerLaunch | None
    pinned: WorkerPin | None
    thread_id: str | None
    display: launcher.DisplayLease | None
    prompt: str = ""
    settings: AgentConfig | None = None
    # Told of the worker's process as soon as there is one, so a launch that
    # fails after that still says which process to prove gone.
    on_spawn: Callable[[subprocess.Popen[bytes]], None] = lambda proc: None


@dataclass(frozen=True)
class ProbeContext:
    layout: RunsLayout
    sandbox: launcher.WorkerLaunch
    pinned: WorkerPin
    egress: WorkerEgress | None
    allow_account_probe: bool


class ProbeResult(Enum):
    VERIFIED = auto()
    SKIPPED = auto()


class WorkerAbandoned(Exception):
    """The daemon is shutting down and will settle the turn itself."""


SIGNAL_INTERRUPT_GRACE_SECONDS = 2.0


def signal_group(proc: subprocess.Popen[bytes], signum: int) -> None:
    # An unreaped launcher keeps its PID, and therefore its process group ID,
    # from reuse. The launcher starts in a new session with that group ID.
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


GROUP_POLL_SECONDS = 0.05


def leader_exit(proc: subprocess.Popen[bytes], timeout: float) -> int:
    """The exit status of a worker's leader, read without reaping it.

    `wait` and `poll` reap the leader, and `signal_group` then reaches nothing
    the leader left behind. This leaves it for the session's close, which
    signals the group first. Raises `TimeoutExpired` like `wait`.
    """
    deadline = time.monotonic() + timeout
    while proc.returncode is None:
        ended = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        if ended is not None:
            exited = ended.si_code == os.CLD_EXITED
            return ended.si_status if exited else -ended.si_status
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(GROUP_POLL_SECONDS)
    return proc.returncode


def group_gone(proc: subprocess.Popen[bytes], grace: float) -> bool:
    """Whether nothing is left of a reaped leader's group within the grace.

    It asks with signal 0 and ends nothing. Once the leader is reaped and its
    group is empty, the kernel may give the number to a stranger's group, so
    this must never signal it. A stranger there, like a member that will not
    end, only makes the answer no.
    """
    if proc.returncode is None:
        return False
    deadline = time.monotonic() + grace
    while True:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(GROUP_POLL_SECONDS)


class WorkerSession(Protocol):
    @property
    def proc(self) -> subprocess.Popen[bytes]: ...

    @property
    def thread_id(self) -> str | None: ...

    def run_turn(
        self,
        *,
        prompt: str,
        on_event: Callable[[str, dict[str, object]], None],
        on_started: Callable[[], None],
        on_thread_id: Callable[[str], None],
        on_request: Callable[[dict[str, object]], None],
        on_usage: Callable[[usage.Advance | usage.Fault], None],
        read_control: Callable[[], tuple[Control, int | None]],
        check_egress: Callable[[], None] | None,
        should_abandon: Callable[[], bool] | None,
        claim_steer: Callable[[int], str | None] | None,
        on_steer: Callable[[int, str | None], None],
        interrupt: Interrupt,
        idle_timeout: float | None,
        turn_timeout: float,
    ) -> TurnOutcome: ...

    def verify_exited(self) -> None: ...
    def worker_counts(self) -> dict[str, int] | None: ...
    def close(self) -> None: ...


class Adapter(Protocol):
    # Whether this transport has a readiness handshake that starts no turn.
    # A probe can still skip a handshake its caller cannot run.
    has_handshake: bool

    def readiness(
        self, spec: AdapterSpec, probe: ProbeContext
    ) -> Reason | ProbeResult: ...
    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> WorkerSession: ...
    def check_available(self, spec: AdapterSpec) -> None: ...
