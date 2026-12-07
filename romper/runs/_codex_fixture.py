"""Fixed bundled synthetic Codex-shaped JSON-RPC 2.0 stdio fixture.

Trusted same-user local-root test fixture only; not an OS-enforced sandbox.
"""

import json
import os
import selectors
import signal
import stat
import sys
import time

MAX_LINE_BYTES = 64 * 1024
MAX_README_BYTES = 1024 * 1024
MAX_HOLD_MARKER_BYTES = 4096
IDLE_TIMEOUT_SECONDS = 60.0
HOLD_TIMEOUT_SECONDS = 45.0
POLL_INTERVAL_SECONDS = 0.05
THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
README_FILE = "README.md"
OUTPUT_FILE = "fixture-output.txt"
HOLD_MARKER_FILE = "fixture-hold.txt"
HOLD_READY_FILE = "fixture-hold-ready.txt"
PARTIAL_FILE = "fixture-partial.txt"
README_APPEND = b"Updated by romper codex fixture.\n"
OUTPUT_CONTENT = b"romper codex fixture output\n"
PARTIAL_CONTENT = b"romper codex fixture partial output\n"
HOLD_READY_CONTENT = b"ready\n"
ASSISTANT_MESSAGE = "Updated README.md and wrote fixture-output.txt."


def _send(payload: dict[str, object]) -> None:
    line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()


def _send_error(req_id: object, code: int, message: str) -> None:
    if req_id is not None:
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": message},
            }
        )


def _write_safe_file(filename: str, content: bytes) -> None:
    out_fd = os.open(
        filename,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        oinfo = os.fstat(out_fd)
        if not stat.S_ISREG(oinfo.st_mode) or oinfo.st_nlink != 1:
            raise OSError(f"{filename} is not a safe regular file")
        with os.fdopen(out_fd, "wb", closefd=False) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(out_fd)
    finally:
        os.close(out_fd)


def _is_hold_mode() -> bool:
    try:
        marker_fd = os.open(
            HOLD_MARKER_FILE,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(marker_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > MAX_HOLD_MARKER_BYTES
        ):
            raise OSError("fixture-hold.txt is not a safe regular file")
    finally:
        os.close(marker_fd)
    return True


def _apply_deterministic_edits() -> None:
    read_fd = os.open(README_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(read_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > MAX_README_BYTES
        ):
            raise OSError("README.md is not a safe regular file")
        with os.fdopen(read_fd, "rb") as handle:
            read_fd = -1
            existing = handle.read(MAX_README_BYTES + 1)
    finally:
        if read_fd >= 0:
            os.close(read_fd)
    if len(existing) > MAX_README_BYTES:
        raise OSError("README.md exceeds size limit")

    updated = existing
    if updated and not updated.endswith(b"\n"):
        updated += b"\n"
    updated += README_APPEND

    write_fd = os.open(
        README_FILE,
        os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
    )
    try:
        winfo = os.fstat(write_fd)
        if not stat.S_ISREG(winfo.st_mode) or winfo.st_nlink != 1:
            raise OSError("README.md changed before write")
        with os.fdopen(write_fd, "wb", closefd=False) as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(write_fd)
    finally:
        os.close(write_fd)

    _write_safe_file(OUTPUT_FILE, OUTPUT_CONTENT)


class _StdinReader:
    def __init__(self, stdin_fd: int) -> None:
        self._fd = stdin_fd
        self._buf = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(stdin_fd, selectors.EVENT_READ)

    def close(self) -> None:
        try:
            self._selector.unregister(self._fd)
        except (KeyError, ValueError):
            pass
        self._selector.close()

    def read_line(
        self,
        *,
        deadline: float,
        stop_state: list[bool],
    ) -> bytes | None:
        while True:
            newline = self._buf.find(b"\n")
            if newline != -1:
                if newline + 1 > MAX_LINE_BYTES:
                    raise ValueError("input frame exceeds limit")
                line = bytes(self._buf[: newline + 1])
                del self._buf[: newline + 1]
                return line
            if len(self._buf) > MAX_LINE_BYTES:
                raise ValueError("input frame exceeds limit")
            if stop_state[0]:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for JSON-RPC input")
            try:
                events = self._selector.select(
                    timeout=min(remaining, POLL_INTERVAL_SECONDS)
                )
            except InterruptedError:
                continue
            if not events:
                continue
            try:
                chunk = os.read(self._fd, 4096)
            except InterruptedError:
                continue
            if not chunk:
                if self._buf:
                    raise ValueError("truncated JSON-RPC frame before EOF")
                return None
            self._buf.extend(chunk)
            if len(self._buf) > MAX_LINE_BYTES and b"\n" not in self._buf:
                raise ValueError("input frame exceeds limit")


def _parse_frame(raw: bytes) -> dict[str, object]:
    frame = json.loads(raw.decode("utf-8"))
    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        raise ValueError("invalid JSON-RPC frame")
    return frame


def _emit_stopped(req_id: object) -> None:
    try:
        _send(
            {
                "jsonrpc": "2.0",
                "method": "turn/completed",
                "params": {
                    "threadId": THREAD_ID,
                    "turnId": TURN_ID,
                    "status": "stopped",
                },
            }
        )
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "turn": {
                        "id": TURN_ID,
                        "status": "stopped",
                    }
                },
            }
        )
    except BrokenPipeError:
        pass


def _run_held_turn(
    reader: _StdinReader,
    req_id: object,
    stop_state: list[bool],
) -> int:
    try:
        _write_safe_file(PARTIAL_FILE, PARTIAL_CONTENT)
        _send(
            {
                "jsonrpc": "2.0",
                "method": "item/completed",
                "params": {
                    "item": {
                        "type": "fileChange",
                        "path": PARTIAL_FILE,
                        "status": "added",
                    }
                },
            }
        )
        _write_safe_file(HOLD_READY_FILE, HOLD_READY_CONTENT)
    except OSError:
        _send_error(req_id, -32000, "fixture partial workspace edit failed")
        return 1

    hold_deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
    while True:
        try:
            raw = reader.read_line(deadline=hold_deadline, stop_state=stop_state)
        except TimeoutError:
            _send_error(req_id, -32001, "fixture hold timed out")
            return 1
        except (OSError, ValueError):
            return 1
        if raw is None:
            _emit_stopped(req_id)
            return 0
        try:
            frame = _parse_frame(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return 1
        method = frame.get("method")
        cancel_req_id = frame.get("id")
        if method == "turn/cancel":
            _emit_stopped(req_id)
            return 0
        _send_error(cancel_req_id, -32601, "method not found")
        return 1


def main() -> int:
    stop_state = [False]

    def _on_sigterm(_signum: int, _frame: object) -> None:
        stop_state[0] = True

    signal.signal(signal.SIGTERM, _on_sigterm)

    initialized = False
    thread_started = False
    turn_ran = False
    reader = _StdinReader(sys.stdin.fileno())
    try:
        while True:
            try:
                raw = reader.read_line(
                    deadline=time.monotonic() + IDLE_TIMEOUT_SECONDS,
                    stop_state=stop_state,
                )
            except (TimeoutError, OSError, ValueError):
                return 1
            if raw is None:
                return 0
            try:
                frame = _parse_frame(raw)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return 1
            method = frame.get("method")
            req_id = frame.get("id")
            params = frame.get("params")
            if not isinstance(method, str):
                _send_error(req_id, -32600, "invalid request")
                return 1

            if method == "initialize":
                if req_id is None:
                    return 1
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "serverInfo": {
                                "name": "romper-codex-fixture",
                                "version": "1",
                            }
                        },
                    }
                )
                initialized = True
            elif method == "initialized":
                if not initialized:
                    return 1
            elif method == "thread/start":
                if not initialized or req_id is None:
                    _send_error(req_id, -32002, "not initialized")
                    return 1
                thread_started = True
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"thread": {"id": THREAD_ID}},
                    }
                )
            elif method == "turn/start":
                if (
                    not initialized
                    or not thread_started
                    or turn_ran
                    or req_id is None
                    or not isinstance(params, dict)
                    or params.get("threadId") != THREAD_ID
                ):
                    _send_error(req_id, -32602, "invalid turn/start request")
                    return 1
                turn_ran = True
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "turn/started",
                        "params": {"threadId": THREAD_ID, "turnId": TURN_ID},
                    }
                )
                try:
                    hold_mode = _is_hold_mode()
                except OSError:
                    _send_error(req_id, -32000, "fixture hold marker check failed")
                    return 1
                if hold_mode:
                    return _run_held_turn(reader, req_id, stop_state)
                try:
                    _apply_deterministic_edits()
                except OSError:
                    _send_error(req_id, -32000, "fixture workspace edit failed")
                    return 1
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "fileChange",
                                "path": README_FILE,
                                "status": "modified",
                            }
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "fileChange",
                                "path": OUTPUT_FILE,
                                "status": "added",
                            }
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "agentMessage",
                                "text": ASSISTANT_MESSAGE,
                            }
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {
                            "threadId": THREAD_ID,
                            "turnId": TURN_ID,
                            "status": "completed",
                        },
                    }
                )
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "turn": {
                                "id": TURN_ID,
                                "status": "completed",
                            }
                        },
                    }
                )
            elif method == "turn/cancel":
                return 0
            else:
                _send_error(req_id, -32601, "method not found")
                return 1
    finally:
        reader.close()


if __name__ == "__main__":
    raise SystemExit(main())
