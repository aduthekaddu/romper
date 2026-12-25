"""Bounded reads and process cleanup shared by stdio workers."""

import array
import fcntl
import math
import os
import selectors
import signal
import subprocess
import termios
import time
from collections import deque
from collections.abc import Callable
from typing import IO

from romper.runs import RunError
from romper.runs.adapters.base import signal_group

GROUP_TERM_GRACE_SECONDS = 2.0
GROUP_REAP_TIMEOUT_SECONDS = 3.0
STOP_POLL_INTERVAL_SECONDS = 0.1
READ_CHUNK_BYTES = 64 * 1024
MAX_FRAME_BYTES = 1024 * 1024
MAX_TURN_OUTPUT_BYTES = 256 * 1024 * 1024
WORKER_PROTOCOL_ERROR = "worker_protocol_error"
WORKER_OUTPUT_LIMIT = "worker_output_limit"
WORKER_UNRESPONSIVE = "worker_unresponsive"
WRITE_DEADLINE_SECONDS = 5.0


class WorkerExited(RunError):
    pass


class WorkerInputClosed(RunError):
    pass


class FrameReader:
    def __init__(
        self,
        stdout_fd: int,
        parse: Callable[[bytes], dict[str, object]],
        max_output: int = MAX_TURN_OUTPUT_BYTES,
    ) -> None:
        self._fd = stdout_fd
        self._parse = parse
        self._max_output = max_output
        self._buf = bytearray()
        # Everything this reader has taken from the worker, against the bound
        # on what one turn may read.
        self.bytes_read = 0
        self.frames_read = 0
        self._next_poll = time.monotonic() + STOP_POLL_INTERVAL_SECONDS
        self._selector = selectors.DefaultSelector()
        self._selector.register(stdout_fd, selectors.EVENT_READ)

    def close(self) -> None:
        try:
            self._selector.unregister(self._fd)
        except (KeyError, ValueError):
            pass
        self._selector.close()

    def arrived(self) -> float:
        """What `bytes_read` will be once all the worker has written by now is
        read. It has no end once the worker has closed its output, because the
        reader meets that end itself."""
        if not self._selector.select(timeout=0):
            return self.bytes_read
        waiting = array.array("i", [0])
        fcntl.ioctl(self._fd, termios.FIONREAD, waiting)
        return self.bytes_read + waiting[0] if waiting[0] else math.inf

    def gave_all(self, mark: float) -> bool:
        """Whether each whole line within the first `mark` bytes was given out."""
        newline = self._buf.find(b"\n")
        line_end = self.bytes_read - len(self._buf) + newline
        return self.bytes_read >= mark and (newline == -1 or line_end >= mark)

    def read_frame(
        self,
        deadline: float,
        *,
        on_poll: Callable[[], bool] | None = None,
    ) -> dict[str, object] | None:
        while True:
            now = time.monotonic()
            if on_poll is not None and self._next_poll <= now < deadline:
                self._next_poll = now + STOP_POLL_INTERVAL_SECONDS
                if on_poll():
                    return None
                now = time.monotonic()
            # The line's own length decides, so where its end falls inside a
            # chunk changes nothing: a line romper has read past the limit is
            # refused whether its newline has arrived or not.
            newline = self._buf.find(b"\n")
            if newline != -1:
                if newline > MAX_FRAME_BYTES:
                    raise RunError(
                        WORKER_PROTOCOL_ERROR,
                        "worker sent a line past the limit",
                    )
                raw_line = bytes(self._buf[:newline])
                del self._buf[: newline + 1]
                self.frames_read += 1
                return self._parse(raw_line)
            if len(self._buf) > MAX_FRAME_BYTES:
                raise RunError(
                    WORKER_PROTOCOL_ERROR, "worker sent a line past the limit"
                )
            remaining = deadline - now
            if remaining <= 0:
                raise RunError("worker_timeout", "worker timed out")
            wait_seconds = remaining
            if on_poll is not None:
                wait_seconds = min(remaining, max(0.0, self._next_poll - now))
            events = self._selector.select(timeout=wait_seconds)
            if not events:
                continue
            try:
                chunk = os.read(self._fd, READ_CHUNK_BYTES)
            except OSError:
                raise RunError("worker_failed", "failed reading from worker") from None
            if not chunk:
                if self._buf:
                    raise RunError(
                        WORKER_PROTOCOL_ERROR, "worker sent an incomplete frame"
                    )
                raise WorkerExited("worker_failed", "worker exited unexpectedly")
            self.bytes_read += len(chunk)
            if self.bytes_read > self._max_output:
                raise RunError(
                    WORKER_OUTPUT_LIMIT, "worker sent more than one turn reads"
                )
            self._buf.extend(chunk)


class FrameWriter:
    """Every frame romper sends its worker, written as its stdin accepts it.

    The worker's stdin is non-blocking and the frames wait in this queue, so a
    worker that stops reading can never stop the driver from reading frames or
    from reading what the operator asked for. A frame the worker has not taken
    within `WRITE_DEADLINE_SECONDS` fails the turn: nothing romper does from
    then on could reach that worker (C19).
    """

    def __init__(self, stdin: IO[bytes]) -> None:
        self._stdin = stdin
        self._fd = stdin.fileno()
        os.set_blocking(self._fd, False)
        # Each frame with the time by which the worker must have taken it. The
        # frame at the front is the one being written.
        self._queue: deque[tuple[bytes, float, Callable[[], None] | None]] = deque()
        self._written = 0

    @property
    def pending_bytes(self) -> int:
        """What romper has handed this writer and the worker has not taken."""
        return sum(len(data) for data, _, _ in self._queue) - self._written

    def send(self, data: bytes, on_written: Callable[[], None] | None = None) -> None:
        self._queue.append(
            (data, time.monotonic() + WRITE_DEADLINE_SECONDS, on_written)
        )
        self.pump()

    def pump(self) -> bool:
        """Write what the worker will take now. Always False: a frame still
        waiting is no reason for a reader to stop waiting for its own."""
        while self._queue:
            data, deadline, on_written = self._queue[0]
            if time.monotonic() >= deadline:
                raise RunError(
                    WORKER_UNRESPONSIVE,
                    f"worker left {self.pending_bytes} bytes unread",
                )
            try:
                self._written += os.write(self._fd, memoryview(data)[self._written :])
            except BlockingIOError:
                pass
            except BrokenPipeError:
                raise WorkerInputClosed(
                    "worker_failed", "worker closed its input"
                ) from None
            except OSError:
                raise RunError("worker_failed", "failed writing to worker") from None
            if self._written < len(data):
                return False
            self._queue.popleft()
            self._written = 0
            if on_written is not None:
                on_written()
        return False


def _close_stream(stream: IO[bytes] | None) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _await_leader_exit(proc: subprocess.Popen[bytes], timeout: float) -> None:
    # The fixture's stdout pipe is open only in the fixture itself, so EOF
    # marks its exit without reaping it.
    if proc.stdout is None or proc.stdout.closed:
        return
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if selector.select(timeout=remaining):
                try:
                    if not os.read(fd, 4096):
                        return
                except OSError:
                    return


def _reap_process_group(proc: subprocess.Popen[bytes]) -> None:
    _close_stream(proc.stdin)
    signal_group(proc, signal.SIGTERM)
    if proc.returncode is None:
        _await_leader_exit(proc, GROUP_TERM_GRACE_SECONDS)
    signal_group(proc, signal.SIGKILL)
    _close_stream(proc.stdout)
    _close_stream(proc.stderr)
    try:
        proc.wait(timeout=GROUP_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass
