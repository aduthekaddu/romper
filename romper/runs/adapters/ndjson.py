"""Run a worker that emits one JSON object per line."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING

from romper.runs import SESSION_ARG, RunError, credentials, launcher, valid_thread_id
from romper.runs.adapters.base import (
    SIGNAL_INTERRUPT_GRACE_SECONDS,
    AdapterSpec,
    BoundData,
    Interrupt,
    LaunchContext,
    NdjsonInput,
    ProbeContext,
    Resume,
    Transport,
    Usage,
    WorkerAbandoned,
)
from romper.runs.adapters.stdio import (
    WORKER_PROTOCOL_ERROR,
    FrameReader,
    FrameWriter,
    WorkerExited,
    _close_stream,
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


def _user_frame(shape: NdjsonInput, text: str) -> bytes:
    frame = json.loads(shape.template)
    parent, _, key = shape.text.rpartition("/")
    container = _pointer(frame, parent)
    key = key.replace("~1", "/").replace("~0", "~")
    if isinstance(container, dict):
        container[key] = text
    elif isinstance(container, list):
        container[int(key)] = text
    else:
        raise TypeError("the NDJSON input template has no parent for its text")
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


class NdjsonAdapter:
    def readiness(self, spec: AdapterSpec, probe: ProbeContext) -> Reason | None:
        return None

    def check_available(self, spec: AdapterSpec) -> None:
        return

    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> NdjsonSession:
        frames = spec.ndjson
        assert frames is not None
        if ctx.pinned is None or ctx.settings is None:
            raise RunError(
                "binary_mismatch", "the NDJSON worker needs a pinned command"
            )
        if ctx.sandbox is None:
            raise RunError("sandbox_unavailable", "the NDJSON worker needs a sandbox")
        if spec.interrupt is not Interrupt.SIGINT:
            raise RunError(
                WORKER_PROTOCOL_ERROR, "the NDJSON worker needs a SIGINT channel"
            )
        if spec.transport is Transport.NDJSON_BIDI and frames.input is None:
            raise RunError(
                WORKER_PROTOCOL_ERROR, "the NDJSON worker needs an input frame"
            )
        arguments = ctx.settings.arguments or frames.arguments
        resume = spec.resume is Resume.SESSION and (
            not ctx.settings.arguments or any(SESSION_ARG in arg for arg in arguments)
        )
        if resume and ctx.thread_id is not None:
            arguments += frames.resume_arguments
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
            target = spec.credential
            bound_credential = None
            if target is not None:
                if not isinstance(target, BoundData):
                    raise RunError(
                        "credential_missing",
                        "the NDJSON worker needs a bound credential",
                    )
                credential = opened.enter_context(
                    credentials.handover(ctx.layout, spec.key)
                )
                fd = launcher._memfd_holding(
                    credentials.account_file(credential), "romper-auth"
                )
                opened.callback(os.close, fd)
                bound_credential = (target, fd)

            read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            opened.callback(os.close, read_fd)
            proc = None
            try:
                proc = launcher.start_worker(
                    worktree=ctx.worktree,
                    home_dir=ctx.home_dir,
                    lock_fd=ctx.lock_fd,
                    sandbox=ctx.sandbox,
                    display=ctx.display,
                    ndjson=launcher.NdjsonLaunch(
                        command_fd=command_fd,
                        arguments=arguments,
                        session=ctx.thread_id or "",
                        prompt_fd=prompt_fd,
                        interrupt_fd=read_fd,
                        lock_fd=ctx.lock_fd,
                        credential=bound_credential,
                    ),
                )
                return NdjsonSession(proc, spec, ctx.thread_id, resume, write_fd)
            except BaseException:
                os.close(write_fd)
                if proc is not None:
                    _reap_process_group(proc)
                raise


class NdjsonSession:
    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        spec: AdapterSpec,
        thread_id: str | None,
        resume: bool,
        interrupt_fd: int,
    ) -> None:
        assert proc.stdout is not None and proc.stdin is not None
        self.proc = proc
        self.spec = spec
        self.thread_id = thread_id
        self.resume = resume
        self.interrupt_fd = interrupt_fd
        self.writer = (
            FrameWriter(proc.stdin) if spec.transport is Transport.NDJSON_BIDI else None
        )
        self.reader = FrameReader(proc.stdout.fileno(), _parse_frame)
        if self.writer is None:
            self.proc.stdin.close()

    def close(self) -> None:
        os.close(self.interrupt_fd)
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
        writer = self.writer
        shape = frames.input
        if writer is not None:
            assert shape is not None
            writer.send(_user_frame(shape, prompt))

        outcome: TurnOutcome | None = None
        exit_deadline: float | None = None
        usage_mapper = (
            frames.usage_mapper()
            if self.spec.usage is Usage.PROTOCOL and frames.usage_mapper is not None
            else None
        )
        terminal_outcomes = dict(frames.outcomes)
        event_map = {event.kind: event for event in frames.events}

        def control_poll() -> bool:
            nonlocal cancel_deadline, cancel_outcome
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned()
            if check_egress is not None:
                check_egress()
            if writer is not None and outcome is None:
                writer.pump()
            control, steer_seq = read_control()
            now = time.monotonic()
            if cancel_deadline is None and (
                control is not Control.RUN or now >= deadline
            ):
                if control is Control.RUN:
                    cancel_outcome = TurnOutcome.TURN_TIMEOUT
                if interrupt is Interrupt.SIGINT:
                    try:
                        os.write(self.interrupt_fd, b"\0")
                    except BrokenPipeError:
                        pass
                cancel_deadline = now + SIGNAL_INTERRUPT_GRACE_SECONDS
            if cancel_deadline is not None:
                return now >= cancel_deadline
            if exit_deadline is not None and now >= exit_deadline:
                raise RunError("worker_timeout", "NDJSON worker did not exit")
            if (
                outcome is None
                and steer_seq is not None
                and claim_steer is not None
                and writer is not None
                and shape is not None
            ):
                text = claim_steer(steer_seq)
                if text is not None:
                    writer.send(
                        _user_frame(shape, text), lambda: on_steer(steer_seq, None)
                    )
            return False

        # The reader calls the control poll on the same schedule even when
        # stdout stays busy or the worker emits nothing.
        started = False
        try:
            while True:
                frame = self.reader.read_frame(float("inf"), on_poll=control_poll)
                if frame is None:
                    return cancel_outcome
                kind = _pointer(frame, frames.kind)
                if not isinstance(kind, str):
                    raise RunError(WORKER_PROTOCOL_ERROR, "NDJSON frame has no type")
                if (
                    self.resume
                    and frames.session is not None
                    and kind == frames.session[0]
                ):
                    session = _pointer(frame, frames.session[1])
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
                if frames.terminal is not None and kind == frames.terminal[0]:
                    value = _pointer(frame, frames.terminal[1])
                    normalized = (
                        terminal_outcomes.get(value) if isinstance(value, str) else None
                    )
                    if normalized is None:
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "worker reported an invalid outcome"
                        )
                    outcome = TurnOutcome(normalized)
                    _close_stream(self.proc.stdin)
                    exit_deadline = time.monotonic() + SIGNAL_INTERRUPT_GRACE_SECONDS
                event = event_map.get(kind)
                if event is not None:
                    payload = {
                        key: _pointer(frame, pointer) for key, pointer in event.fields
                    }
                    on_event(event.event, payload)
                if usage_mapper is not None:
                    reported = usage_mapper(frame)
                    if reported is not None:
                        on_usage(reported)
        except WorkerExited:
            if cancel_deadline is not None:
                return cancel_outcome
            if outcome is None and (frames.terminal is not None or not started):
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
            return outcome or TurnOutcome.COMPLETED
