"""Run a worker that emits one JSON object per line."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from romper.runs import PROMPT_FILE_ARG, SESSION_ARG, RunError, valid_thread_id
from romper.runs.adapters.base import (
    SIGNAL_INTERRUPT_GRACE_SECONDS,
    AdapterSpec,
    Interrupt,
    LaunchContext,
    NdjsonInput,
    ProbeContext,
    ProbeResult,
    Resume,
    Transport,
    Usage,
    WorkerAbandoned,
    leader_exit,
)
from romper.runs.adapters.command import start_command
from romper.runs.adapters.stdio import (
    WORKER_PROTOCOL_ERROR,
    FrameReader,
    FrameWriter,
    WorkerExited,
    WorkerInputClosed,
    _close_stream,
    _reap_process_group,
)
from romper.runs.transitions import Control, TurnOutcome

if TYPE_CHECKING:
    from romper.runs import usage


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
    # A newline-delimited worker says nothing until it is given a prompt, and a
    # prompt is a turn: there is no exchange that proves the credential with the
    # network unshared. So this transport has no handshake a report may run, and
    # a report says so by listing no `handshake` among the checks that passed.
    has_handshake = False

    def readiness(self, spec: AdapterSpec, probe: ProbeContext) -> ProbeResult:
        return ProbeResult.SKIPPED

    def check_available(self, spec: AdapterSpec) -> None:
        return

    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> NdjsonSession:
        frames = spec.ndjson
        assert frames is not None
        if spec.interrupt is not Interrupt.SIGINT:
            raise RunError(
                WORKER_PROTOCOL_ERROR, "the NDJSON worker needs a SIGINT channel"
            )
        if spec.transport is Transport.NDJSON_BIDI and frames.input is None:
            raise RunError(
                WORKER_PROTOCOL_ERROR, "the NDJSON worker needs an input frame"
            )
        assert ctx.settings is not None
        arguments = ctx.settings.arguments or frames.arguments
        resume = spec.resume is Resume.SESSION and (
            not ctx.settings.arguments or any(SESSION_ARG in arg for arg in arguments)
        )
        if resume and ctx.thread_id is not None:
            arguments += frames.resume_arguments
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        proc = None
        try:
            proc = start_command(
                spec,
                ctx,
                arguments,
                prompt=ctx.prompt
                if frames.prompt_stdin
                or any(PROMPT_FILE_ARG in arg for arg in arguments)
                else None,
                interrupt_fd=read_fd,
                prompt_stdin=frames.prompt_stdin,
            )
            return NdjsonSession(proc, spec, ctx.thread_id, resume, write_fd)
        except BaseException:
            os.close(write_fd)
            if proc is not None:
                _reap_process_group(proc)
            raise
        finally:
            os.close(read_fd)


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
    ) -> TurnOutcome:
        frames = self.spec.ndjson
        assert frames is not None
        deadline = time.monotonic() + turn_timeout
        cancel_deadline: float | None = None
        cancel_outcome = TurnOutcome.INTERRUPTED
        writer = self.writer
        shape = frames.input
        prompt_taken = writer is None
        if writer is not None:
            assert shape is not None

            def on_prompt() -> None:
                nonlocal prompt_taken
                prompt_taken = True

            writer.send(_user_frame(shape, prompt), on_prompt)

        outcome: TurnOutcome | None = None
        # Whether a steer may still be sent. The first result ends that, and the
        # stream is closed once the worker has what was already on its way.
        input_open = writer is not None
        exit_deadline: float | None = None
        last_words: float | None = None
        usage_mapper = (
            frames.usage_mapper()
            if self.spec.usage is Usage.PROTOCOL and frames.usage_mapper is not None
            else None
        )
        terminal_outcomes = dict(frames.outcomes)
        event_map = {event.kind: event for event in frames.events}

        def write_input(
            data: bytes = b"", on_written: Callable[[], None] | None = None
        ) -> None:
            nonlocal input_open
            stdin = self.proc.stdin
            if writer is None or stdin is None or stdin.closed:
                return
            try:
                if data:
                    writer.send(data, on_written)
                else:
                    writer.pump()
            except WorkerInputClosed:
                # A worker closes its input when it is about to finish. Once it
                # has the prompt, its output and its exit settle the turn.
                if not prompt_taken:
                    raise
                input_open = False
                _close_stream(stdin)
                return
            if not input_open and not writer.pending_bytes:
                _close_stream(stdin)

        def control_poll() -> bool:
            nonlocal cancel_deadline, cancel_outcome, exit_deadline, last_words
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned()
            if check_egress is not None:
                check_egress()
            write_input()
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
            # A worker is asked to exit by the end of its input, which waits for
            # a steer on its way; until then the write's own deadline bounds it.
            stdin = self.proc.stdin
            if outcome is not None and (stdin is None or stdin.closed):
                if exit_deadline is None:
                    exit_deadline = now + SIGNAL_INTERRUPT_GRACE_SECONDS
                elif now >= exit_deadline:
                    # Nothing is read during a poll, and one that checks the way
                    # out can outlast this wait. So what the worker had said by
                    # now is read first: it may have exited or opened a turn.
                    if last_words is None:
                        last_words = self.reader.arrived()
                    if (
                        self.reader.gave_all(last_words)
                        and self.reader.arrived() != math.inf
                    ):
                        raise RunError("worker_timeout", "NDJSON worker did not exit")
            if (
                input_open
                and steer_seq is not None
                and claim_steer is not None
                and shape is not None
            ):
                text = claim_steer(steer_seq)
                if text is not None:
                    write_input(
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
                    if self.thread_id is None:
                        self.thread_id = session
                        if started:
                            on_thread_id(session)
                if (
                    writer is not None
                    and outcome is not None
                    and frames.session is not None
                    and kind == frames.session[0]
                    and (
                        frames.opening is None
                        or _pointer(frame, frames.opening[0]) == frames.opening[1]
                    )
                ):
                    # A steer that reached the worker late is answered as a turn
                    # of its own, after the result of the one it was in, and that
                    # answer needs a result too. The turn's own deadline bounds it.
                    outcome = None
                    exit_deadline = None
                    last_words = None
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
                    input_open = False
                    write_input()
                event = event_map.get(kind)
                if event is not None:
                    payload = {
                        key: _pointer(frame, pointer) for key, pointer in event.fields
                    }
                    # A tool call of Claude's is a message with no text in it.
                    if all(isinstance(value, str) for value in payload.values()):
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
                rc = leader_exit(self.proc, SIGNAL_INTERRUPT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                raise RunError(
                    "worker_failed", "worker closed stdout without exiting"
                ) from None
            if rc != 0:
                raise RunError(
                    "worker_failed", "NDJSON worker exited with an error"
                ) from None
            if not prompt_taken:
                raise RunError(
                    "worker_failed", "NDJSON worker never took its prompt"
                ) from None
            if outcome is TurnOutcome.FAILED:
                # A failed turn settles with the code of its failure, and the
                # worker's own report is the only one there is.
                raise RunError(
                    "worker_failed", "NDJSON worker reported a failed turn"
                ) from None
            return outcome or TurnOutcome.COMPLETED
