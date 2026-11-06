import fcntl
import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from romper.mcp.tools import TOOLS

MAX_BYTES = 10 * 1024 * 1024


def _open_private(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise OSError("audit file must be private and owned by the server")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _tail(fd: int) -> bytes:
    start = max(0, os.fstat(fd).st_size - MAX_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    data = os.read(fd, MAX_BYTES)
    if start:
        data = data.partition(b"\n")[2]
    return data[: data.rfind(b"\n") + 1]


def _digest(value) -> dict:
    raw = (
        value.encode()
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True).encode()
    )
    return {
        "length": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def redacted(tool: str, arguments: dict) -> dict:
    sensitive = {
        "type": "text",
        "clipboard": "text",
        "a11y_action": "value",
        "exec": "command",
    }
    if tool in sensitive:
        field = sensitive[tool]
        result = {field: _digest(arguments.get(field))}
        spec = TOOLS.get(tool)
        try:
            values = spec.arguments.model_validate(arguments).model_dump()
            result.update({key: value for key, value in values.items() if key != field})
        except (AttributeError, ValidationError):
            result["redacted"] = _digest(arguments)
        return result
    try:
        return TOOLS[tool].arguments.model_validate(arguments).model_dump()
    except (KeyError, ValidationError):
        return {"redacted": _digest(arguments)}


class Audit:
    def __init__(self, path: Path = Path("/var/log/romper/mcp-audit.jsonl")):
        self.path = path

    def record(self, token_name: str, tool: str, arguments: dict) -> None:
        event = {
            "time": datetime.now(UTC).isoformat(),
            "token": token_name,
            "tool": tool,
            "arguments": redacted(tool, arguments),
        }
        data = (json.dumps(event, separators=(",", ":")) + "\n").encode()
        if len(data) > MAX_BYTES:
            raise OSError("audit record exceeds the storage limit")
        fd = _open_private(self.path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            rotate = os.fstat(fd).st_size + len(data) > MAX_BYTES
            previous = self.path.with_name(self.path.name + ".1")
            if rotate or previous.exists():
                previous_fd = _open_private(previous)
                try:
                    if rotate or os.fstat(previous_fd).st_size > MAX_BYTES:
                        retained = _tail(fd if rotate else previous_fd)
                        os.ftruncate(previous_fd, 0)
                        with os.fdopen(previous_fd, "ab", closefd=False) as handle:
                            handle.write(retained)
                            handle.flush()
                            os.fsync(previous_fd)
                finally:
                    os.close(previous_fd)
            if rotate:
                os.ftruncate(fd, 0)
            with os.fdopen(fd, "ab", closefd=False) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
