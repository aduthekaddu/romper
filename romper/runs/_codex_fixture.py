"""Fixed bundled synthetic Codex-shaped JSON-RPC 2.0 stdio fixture.

Trusted same-user local-root test fixture only; not an OS-enforced sandbox.
"""

import json
import os
import stat
import sys

MAX_LINE_BYTES = 64 * 1024
MAX_README_BYTES = 1024 * 1024
THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
README_FILE = "README.md"
OUTPUT_FILE = "fixture-output.txt"
README_APPEND = b"Updated by romper codex fixture.\n"
OUTPUT_CONTENT = b"romper codex fixture output\n"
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

    out_fd = os.open(
        OUTPUT_FILE,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        oinfo = os.fstat(out_fd)
        if not stat.S_ISREG(oinfo.st_mode) or oinfo.st_nlink != 1:
            raise OSError("fixture-output.txt is not a safe regular file")
        with os.fdopen(out_fd, "wb", closefd=False) as handle:
            handle.write(OUTPUT_CONTENT)
            handle.flush()
            os.fsync(out_fd)
    finally:
        os.close(out_fd)


def main() -> int:
    initialized = False
    thread_started = False
    turn_ran = False

    while True:
        raw = sys.stdin.buffer.readline(MAX_LINE_BYTES + 1)
        if not raw:
            return 0
        if len(raw) > MAX_LINE_BYTES or not raw.endswith(b"\n"):
            return 1
        try:
            frame = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 1
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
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
        else:
            _send_error(req_id, -32601, "method not found")
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
