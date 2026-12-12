"""Run a worker that emits one JSON object per line."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING

from romper.runs import SESSION_ARG, RunError, launcher, valid_thread_id
from romper.runs.adapters.base import (
    SIGNAL_INTERRUPT_GRACE_SECONDS,
    AdapterSpec,
    Interrupt,
    LaunchContext,
    ProbeContext,
    WorkerAbandoned,
    signal_group,
)
from romper.runs.adapters.stdio import (
    WORKER_PROTOCOL_ERROR,
    FrameReader,
    WorkerExited,
    _reap_process_group,
)
from romper.runs.transitions import Control, TurnOutcome

if TYPE_CHECKING:
    from romper.runs import usage
    from romper.runs.readiness import Reason


def _parse_frame(line: bytes) -> dict[str, object]:
    try:
        value = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        raise RunError(
            WORKER_PROTOCOL_ERROR, "worker emitted malformed NDJSON"
        ) from None
    if not isinstance(value, dict):
        raise RunError(WORKER_PROTOCOL_ERROR, "an NDJSON frame must be an object")
    return value


def _pointer(frame: object, path: str) -> object:
    if path == "":
        return frame
    for part in path.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(frame, dict):
            frame = frame.get(key)
        elif (
            isinstance(frame, list)
            and key.isascii()
            and key.isdecimal()
            and len(key) < 10
        ):
            index = int(key)
            frame = frame[index] if index < len(frame) else None
        else:
            return None
    return frame


class NdjsonAdapter:
    def readiness(self, spec: AdapterSpec, probe: ProbeContext) -> Reason | None:
        return None

    def check_available(self, spec: AdapterSpec) -> None:
        return

    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> NdjsonSession:
        if ctx.pinned is None or ctx.settings is None:
            raise RunError(
                "binary_mismatch", "the NDJSON worker needs a pinned command"
            )
        if ctx.sandbox is None:
            raise RunError("sandbox_unavailable", "the NDJSON worker needs a sandbox")
        arguments = ctx.settings.arguments
        resume = any(SESSION_ARG in arg for arg in arguments)
        with ExitStack() as opened:
            pin = ctx.pinned
            command_fd = launcher.open_command(
                pin.path, pin.sha256, ctx.layout.trusted_uid
            )
            opened.callback(os.close, command_fd)
            prompt_fd = launcher._memfd_holding(
                ctx.prompt.encode("utf-8"), "romper-prompt"
            )
            opened.callback(os.close, prompt_fd)
            proc = launcher.start_worker(
                worktree=ctx.worktree,
                home_dir=ctx.home_dir,
                lock_fd=ctx.lock_fd,
                sandbox=ctx.sandbox,
                display=ctx.display,
                ndjson=launcher.NdjsonLaunch(
                    command_fd, arguments, ctx.thread_id or "", prompt_fd
                ),
            )
        try:
            return NdjsonSession(proc, spec, ctx.thread_id, resume)
        except BaseException:
            _reap_process_group(proc)
            raise


class NdjsonSession:
    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        spec: AdapterSpec,
        thread_id: str | None,
        resume: bool,
    ) -> None:
        assert proc.stdout is not None and proc.stdin is not None
        self.proc = proc
        self.spec = spec
        self.thread_id = thread_id
        self.resume = resume
        self.reader = FrameReader(proc.stdout.fileno(), _parse_frame)
        self.proc.stdin.close()

    def close(self) -> None:
        self.reader.close()
        _reap_process_group(self.proc)

    def verify_exited(self) -> None:
        # The driver closes and drains the owned worker before taking the snapshot.
        return

    def worker_counts(self) -> dict[str, int]:
        return {"frames": self.reader.frames_read, "bytes": self.reader.bytes_read}

    def run_turn(
        self,
        *,
        prompt: str,
        on_event: Callable[[str, dict[str, object]], None],
        on_started: Callable[[], None],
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
    ) -> TurnOutcome:
        frames = self.spec.ndjson
        assert frames is not None
        deadline = time.monotonic() + turn_timeout
        cancel_deadline: float | None = None
        cancel_outcome = TurnOutcome.INTERRUPTED

        def control_poll() -> bool:
            nonlocal cancel_deadline, cancel_outcome
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned()
            if check_egress is not None:
                check_egress()
            control, _ = read_control()
            now = time.monotonic()
            if cancel_deadline is None and (
                control is not Control.RUN or now >= deadline
            ):
                if control is Control.RUN:
                    cancel_outcome = TurnOutcome.TURN_TIMEOUT
                signal_group(self.proc, signal.SIGINT)
                cancel_deadline = now + SIGNAL_INTERRUPT_GRACE_SECONDS
            return cancel_deadline is not None and now >= cancel_deadline

        # The reader calls the control poll on the same schedule even when
        # stdout stays busy or the worker emits nothing.
        started = False
        outcome: TurnOutcome | None = None
        try:
            while True:
                frame = self.reader.read_frame(float("inf"), on_poll=control_poll)
                if frame is None:
                    return cancel_outcome
                kind = _pointer(frame, frames.kind)
                session_kind, session_pointer = frames.session
                if kind == session_kind and self.resume:
                    session = _pointer(frame, session_pointer)
                    if not valid_thread_id(session) or (
                        self.thread_id is not None and self.thread_id != session
                    ):
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "worker reported an invalid session"
                        )
                    self.thread_id = session
                if not started:
                    on_started()
                    started = True
                end_kind, end_pointer = frames.terminal
                if kind == end_kind:
                    value = _pointer(frame, end_pointer)
                    if value not in (TurnOutcome.COMPLETED, TurnOutcome.INTERRUPTED):
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "worker reported an invalid outcome"
                        )
                    outcome = TurnOutcome(value)
                for event in frames.events:
                    if kind == event.kind:
                        payload = {
                            key: _pointer(frame, pointer)
                            for key, pointer in event.fields
                        }
                        on_event(event.event, payload)
        except WorkerExited:
            if cancel_deadline is not None:
                return cancel_outcome
            if outcome is None:
                raise
            try:
                rc = self.proc.wait(timeout=SIGNAL_INTERRUPT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                raise RunError(
                    "worker_failed", "worker closed stdout without exiting"
                ) from None
            if rc != 0:
                raise RunError(
                    "worker_failed", "NDJSON worker exited with an error"
                ) from None
            return outcome
