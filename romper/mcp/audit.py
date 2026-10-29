import fcntl
import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from romper.mcp.tools import TOOLS


def _digest(value) -> dict:
    raw = (
        value.encode()
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True).encode()
    )
    return {
        "length": len(value) if isinstance(value, str) else len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def redacted(tool: str, arguments: dict) -> dict:
    if tool == "type":
        result = {"text": _digest(arguments.get("text"))}
        if len(arguments) > 1:
            result["extra_arguments"] = len(arguments) - 1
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
        fd = os.open(
            self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise OSError("audit file must be private and owned by the server")
            fcntl.flock(fd, fcntl.LOCK_EX)
            with os.fdopen(fd, "ab", closefd=False) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
