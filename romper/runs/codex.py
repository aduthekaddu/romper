"""Fixed bundled synthetic Codex-shaped JSON-RPC stdio runner.

Runs only the bundled same-user test fixture in a short-lived, timeout-bounded,
reaped child process. Provides no configurable program or production sandbox.
"""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

from romper.runs import RunError

_FIXTURE_SCRIPT = Path(__file__).resolve().with_name("_codex_fixture.py")
FIXTURE_TIMEOUT_SECONDS = 10.0
BACKGROUND_FIXTURE_TIMEOUT_SECONDS = 50.0
CANCEL_GRACE_SECONDS = 8.0
GROUP_TERM_GRACE_SECONDS = 2.0
GROUP_REAP_TIMEOUT_SECONDS = 3.0
STOP_POLL_INTERVAL_SECONDS = 0.05
MAX_FRAME_BYTES = 64 * 1024
MAX_FRAMES = 64
ALLOWED_CHANGE_STATUSES = frozenset({"added", "modified", "deleted"})


class WorkerAbandoned(Exception):
    """The daemon is shutting down, so this turn is left where it is.

    The session's own cleanup terminates and reaps the worker group, and the
    daemon then settles the run with the recovery table, as a restart after a
    crash would. Nothing about the run is written on this path.
    """


def ensure_codex_fixture_available() -> Path:
    if not _FIXTURE_SCRIPT.is_file() or _FIXTURE_SCRIPT.is_symlink():
        raise RunError("worker_failed", "bundled codex fixture is unavailable")
    return _FIXTURE_SCRIPT


def _parse_frame(raw_line: bytes) -> dict[str, object]:
    try:
        frame = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RunError(
            "worker_failed", "codex fixture emitted malformed JSON-RPC"
        ) from None
    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        raise RunError("worker_failed", "codex fixture emitted invalid JSON-RPC frame")
    return frame


class _FrameReader:
    def __init__(self, stdout_fd: int) -> None:
        self._fd = stdout_fd
        self._buf = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(stdout_fd, selectors.EVENT_READ)

    def close(self) -> None:
        try:
            self._selector.unregister(self._fd)
        except (KeyError, ValueError):
            pass
        self._selector.close()

    def read_frame(
        self,
        deadline: float,
        *,
        on_poll: Callable[[], bool] | None = None,
        poll_interval: float = STOP_POLL_INTERVAL_SECONDS,
    ) -> dict[str, object] | None:
        while True:
            newline = self._buf.find(b"\n")
            if newline != -1:
                raw_line = bytes(self._buf[:newline])
                del self._buf[: newline + 1]
                return _parse_frame(raw_line)
            if len(self._buf) > MAX_FRAME_BYTES:
                raise RunError("worker_failed", "codex fixture frame exceeded limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunError("worker_timeout", "codex fixture timed out")
            wait_seconds = min(remaining, poll_interval) if on_poll else remaining
            events = self._selector.select(timeout=wait_seconds)
            if not events:
                if on_poll is not None and on_poll():
                    return None
                continue
            try:
                chunk = os.read(self._fd, 4096)
            except OSError:
                raise RunError(
                    "worker_failed", "failed reading from codex fixture"
                ) from None
            if not chunk:
                raise RunError("worker_failed", "codex fixture exited unexpectedly")
            self._buf.extend(chunk)
            if len(self._buf) > MAX_FRAME_BYTES and b"\n" not in self._buf:
                raise RunError("worker_failed", "codex fixture frame exceeded limit")


def _send_frame(proc: subprocess.Popen[bytes], payload: dict[str, object]) -> None:
    if proc.stdin is None:
        raise RunError("worker_failed", "codex fixture stdin is unavailable")
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        proc.stdin.write(data)
        proc.stdin.flush()
    except OSError:
        raise RunError("worker_failed", "failed writing to codex fixture") from None


def _close_stream(stream: IO[bytes] | None) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _signal_group(proc: subprocess.Popen[bytes], signum: int) -> None:
    # Popen sets returncode only when it reaps the leader. An unreaped leader
    # keeps its PID, and so the group ID, from reuse by another process.
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except (ProcessLookupError, PermissionError):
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
    _signal_group(proc, signal.SIGTERM)
    if proc.returncode is None:
        _await_leader_exit(proc, GROUP_TERM_GRACE_SECONDS)
    _signal_group(proc, signal.SIGKILL)
    _close_stream(proc.stdout)
    _close_stream(proc.stderr)
    try:
        proc.wait(timeout=GROUP_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _valid_reported_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") and part.lower() != ".git" for part in parts)


class CodexFixtureSession:
    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        reader: _FrameReader,
        thread_id: str,
    ) -> None:
        self.proc = proc
        self.reader = reader
        self.thread_id = thread_id
        self._closed = False
        self._verified_exit = False

    @classmethod
    def start(
        cls,
        *,
        worktree: Path,
        home_dir: Path,
        lock_fd: int,
        startup_timeout: float = FIXTURE_TIMEOUT_SECONDS,
    ) -> "CodexFixtureSession":
        """Launch the fixture in its own process group, holding the run's
        worker lock through an inherited descriptor, so the lock stays taken
        while any process of that group can still write to the run."""
        script_path = ensure_codex_fixture_available()
        env = {
            "HOME": str(home_dir),
            "TMPDIR": str(home_dir),
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
        }
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(script_path)],
                cwd=worktree,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(lock_fd,),
            )
        except OSError:
            raise RunError("worker_failed", "could not launch codex fixture") from None

        reader: _FrameReader | None = None
        try:
            if proc.stdout is None:
                raise RunError("worker_failed", "codex fixture stdout is unavailable")
            reader = _FrameReader(proc.stdout.fileno())
            deadline = time.monotonic() + startup_timeout

            _send_frame(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "romper", "version": "0.1.0"}},
                },
            )
            init_reply = reader.read_frame(deadline)
            if (
                init_reply is None
                or init_reply.get("id") != 1
                or not isinstance(init_reply.get("result"), dict)
            ):
                raise RunError("worker_failed", "codex fixture initialize failed")

            _send_frame(
                proc,
                {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            )
            _send_frame(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "thread/start",
                    "params": {"cwd": str(worktree)},
                },
            )
            thread_reply = reader.read_frame(deadline)
            thread_result = (
                thread_reply.get("result") if thread_reply is not None else None
            )
            thread_obj = (
                thread_result.get("thread") if isinstance(thread_result, dict) else None
            )
            thread_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
            if (
                thread_reply is None
                or thread_reply.get("id") != 2
                or not isinstance(thread_id, str)
                or not thread_id
            ):
                raise RunError("worker_failed", "codex fixture thread/start failed")
            return cls(proc=proc, reader=reader, thread_id=thread_id)
        except BaseException:
            if reader is not None:
                reader.close()
            _reap_process_group(proc)
            raise

    def close(self) -> None:
        if self._closed:
            return
        self.reader.close()
        _reap_process_group(self.proc)
        self._closed = True

    def verify_exited(self) -> None:
        if not self._verified_exit or self.proc.poll() != 0:
            raise RunError(
                "worker_failed",
                "codex fixture did not exit cleanly before snapshot",
            )

    def _finish_process(self, deadline: float) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        remaining = max(0.2, deadline - time.monotonic())
        try:
            rc = self.proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise RunError(
                "worker_timeout", "codex fixture did not exit in time"
            ) from None
        if rc != 0:
            raise RunError("worker_failed", "codex fixture exited non-zero")
        self._verified_exit = True

    def run_turn(
        self,
        *,
        prompt_digest: dict[str, int | str],
        on_event: Callable[[str, dict[str, object]], None],
        should_stop: Callable[[], bool] | None = None,
        should_abandon: Callable[[], bool] | None = None,
        timeout: float = FIXTURE_TIMEOUT_SECONDS,
    ) -> str:
        def abandon_poll() -> bool:
            """Raise as soon as the daemon is shutting down. The turn is
            abandoned rather than cancelled, because a cancelled turn settles
            and this one is left for the daemon's own settle."""
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned("the run daemon is shutting down")
            return False

        def stop_poll() -> bool:
            abandon_poll()
            return should_stop is not None and should_stop()

        # While the turn runs, a poll watches for a stop and for a shutdown.
        # After a cancel, only the shutdown is left to watch for.
        running_poll: Callable[[], bool] | None = None
        if should_stop is not None:
            running_poll = stop_poll
        elif should_abandon is not None:
            running_poll = abandon_poll
        cancelled_poll = abandon_poll if should_abandon is not None else None
        deadline = time.monotonic() + timeout
        abandon_poll()
        if should_stop is not None and should_stop():
            self._finish_process(min(deadline, time.monotonic() + CANCEL_GRACE_SECONDS))
            return "stopped"

        _send_frame(
            self.proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": self.thread_id,
                    "input": [
                        {
                            "type": "text",
                            "text": f"sha256:{prompt_digest['sha256']}",
                        }
                    ],
                },
            },
        )

        cancel_sent = False
        active_deadline = deadline
        turn_completed = False
        turn_responded = False
        completed_status: str | None = None
        response_status: str | None = None
        frames_seen = 0

        def _send_cancel() -> None:
            nonlocal cancel_sent, active_deadline
            cancel_sent = True
            active_deadline = min(deadline, time.monotonic() + CANCEL_GRACE_SECONDS)
            _send_frame(
                self.proc,
                {
                    "jsonrpc": "2.0",
                    "method": "turn/cancel",
                    "params": {"threadId": self.thread_id},
                },
            )

        while not (turn_completed and turn_responded):
            if not cancel_sent and should_stop is not None and should_stop():
                _send_cancel()
            frame = self.reader.read_frame(
                active_deadline,
                on_poll=running_poll if not cancel_sent else cancelled_poll,
            )
            if frame is None:
                if not cancel_sent:
                    _send_cancel()
                continue
            frames_seen += 1
            if frames_seen > MAX_FRAMES:
                raise RunError("worker_failed", "codex fixture exceeded frame limit")
            if "error" in frame:
                raise RunError("worker_failed", "codex fixture reported an error")
            allowed_statuses = (
                frozenset({"completed", "stopped"})
                if cancel_sent
                else frozenset({"completed"})
            )
            if frame.get("id") == 3:
                result = frame.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                status = turn.get("status") if isinstance(turn, dict) else None
                if not isinstance(status, str) or status not in allowed_statuses:
                    raise RunError(
                        "worker_failed", "codex fixture turn did not complete"
                    )
                response_status = status
                turn_responded = True
                continue
            method = frame.get("method")
            params = frame.get("params")
            if not isinstance(method, str) or not isinstance(params, dict):
                raise RunError(
                    "worker_failed", "codex fixture emitted unexpected frame"
                )
            if method == "turn/started":
                if params.get("threadId") != self.thread_id:
                    raise RunError("worker_failed", "codex fixture thread mismatch")
            elif method == "item/completed":
                item = params.get("item")
                if not isinstance(item, dict):
                    raise RunError("worker_failed", "codex fixture item was invalid")
                item_type = item.get("type")
                if item_type == "fileChange":
                    changed_path = item.get("path")
                    status = item.get("status")
                    if (
                        not _valid_reported_path(changed_path)
                        or status not in ALLOWED_CHANGE_STATUSES
                    ):
                        raise RunError(
                            "worker_failed", "codex fixture emitted invalid fileChange"
                        )
                    on_event(
                        "file.changed",
                        {"path": changed_path, "status": status},
                    )
                elif item_type == "agentMessage":
                    text = item.get("text")
                    if not isinstance(text, str) or not text:
                        raise RunError(
                            "worker_failed",
                            "codex fixture emitted invalid agentMessage",
                        )
                    on_event("message.assistant", {"text": text})
            elif method == "turn/completed":
                status = params.get("status")
                if (
                    params.get("threadId") != self.thread_id
                    or not isinstance(status, str)
                    or status not in allowed_statuses
                ):
                    raise RunError(
                        "worker_failed", "codex fixture turn completion failed"
                    )
                completed_status = status
                turn_completed = True

        if completed_status != response_status or completed_status is None:
            raise RunError("worker_failed", "codex fixture turn status mismatched")
        self._finish_process(active_deadline)
        return completed_status
