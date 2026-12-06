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

from romper.runs import RunError

_FIXTURE_SCRIPT = Path(__file__).resolve().with_name("_codex_fixture.py")
FIXTURE_TIMEOUT_SECONDS = 10.0
MAX_FRAME_BYTES = 64 * 1024
MAX_FRAMES = 64
ALLOWED_CHANGE_STATUSES = frozenset({"added", "modified", "deleted"})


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

    def read_frame(self, deadline: float) -> dict[str, object]:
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
            events = self._selector.select(timeout=remaining)
            if not events:
                raise RunError("worker_timeout", "codex fixture timed out")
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


def _reap_process_group(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def _valid_reported_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") and part.lower() != ".git" for part in parts)


def run_codex_fixture(
    *,
    worktree: Path,
    home_dir: Path,
    prompt_digest: dict[str, int | str],
    on_event: Callable[[str, dict[str, object]], None],
) -> None:
    if not _FIXTURE_SCRIPT.is_file() or _FIXTURE_SCRIPT.is_symlink():
        raise RunError("worker_failed", "bundled codex fixture is unavailable")

    env = {
        "HOME": str(home_dir),
        "TMPDIR": str(home_dir),
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
    }
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(_FIXTURE_SCRIPT)],
            cwd=worktree,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        raise RunError("worker_failed", "could not launch codex fixture") from None

    reader: _FrameReader | None = None
    try:
        if proc.stdout is None:
            raise RunError("worker_failed", "codex fixture stdout is unavailable")
        reader = _FrameReader(proc.stdout.fileno())
        deadline = time.monotonic() + FIXTURE_TIMEOUT_SECONDS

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
        if init_reply.get("id") != 1 or not isinstance(init_reply.get("result"), dict):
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
        thread_result = thread_reply.get("result")
        thread_obj = (
            thread_result.get("thread") if isinstance(thread_result, dict) else None
        )
        thread_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
        if (
            thread_reply.get("id") != 2
            or not isinstance(thread_id, str)
            or not thread_id
        ):
            raise RunError("worker_failed", "codex fixture thread/start failed")

        _send_frame(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": thread_id,
                    "input": [
                        {
                            "type": "text",
                            "text": f"sha256:{prompt_digest['sha256']}",
                        }
                    ],
                },
            },
        )

        turn_completed = False
        turn_responded = False
        frames_seen = 0
        while not (turn_completed and turn_responded):
            frames_seen += 1
            if frames_seen > MAX_FRAMES:
                raise RunError("worker_failed", "codex fixture exceeded frame limit")
            frame = reader.read_frame(deadline)
            if "error" in frame:
                raise RunError("worker_failed", "codex fixture reported an error")
            if frame.get("id") == 3:
                result = frame.get("result")
                turn = result.get("turn") if isinstance(result, dict) else None
                if not isinstance(turn, dict) or turn.get("status") != "completed":
                    raise RunError(
                        "worker_failed", "codex fixture turn did not complete"
                    )
                turn_responded = True
                continue
            method = frame.get("method")
            params = frame.get("params")
            if not isinstance(method, str) or not isinstance(params, dict):
                raise RunError(
                    "worker_failed", "codex fixture emitted unexpected frame"
                )
            if method == "turn/started":
                if params.get("threadId") != thread_id:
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
                if (
                    params.get("threadId") != thread_id
                    or params.get("status") != "completed"
                ):
                    raise RunError(
                        "worker_failed", "codex fixture turn completion failed"
                    )
                turn_completed = True

        if proc.stdin is not None:
            proc.stdin.close()
        remaining = max(0.1, deadline - time.monotonic())
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise RunError(
                "worker_timeout", "codex fixture did not exit in time"
            ) from None
        if rc != 0:
            raise RunError("worker_failed", "codex fixture exited non-zero")
    finally:
        if reader is not None:
            reader.close()
        _reap_process_group(proc)
