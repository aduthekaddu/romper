"""Write-before-act private JSONL audit log for local runs."""

import fcntl
import hashlib
import json
import os
import stat
from datetime import UTC, datetime

MAX_BYTES = 10 * 1024 * 1024
LOGS_DIR = "logs"
AUDIT_FILE = "runs-audit.jsonl"
PREVIOUS_FILE = "runs-audit.jsonl.1"


def digest_text(value: str) -> dict[str, int | str]:
    raw = value.encode("utf-8")
    return {
        "length": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _digest_key(value: str) -> dict[str, int | str]:
    raw = value.encode("utf-8", errors="surrogateescape")
    return {
        "length": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _check_private_dir(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise OSError("audit directory must be private and owned by this user")


def _open_logs_dir(root_fd: int) -> int:
    _check_private_dir(root_fd)
    try:
        os.mkdir(LOGS_DIR, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    logs_fd = os.open(
        LOGS_DIR,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=root_fd,
    )
    try:
        _check_private_dir(logs_fd)
        return logs_fd
    except BaseException:
        os.close(logs_fd)
        raise


def _check_private_file(fd: int, logs_fd: int, name: str) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OSError(
            "audit file must be a private single-link regular file owned by this user"
        )
    entry = os.lstat(name, dir_fd=logs_fd)
    if not stat.S_ISREG(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        raise OSError("audit path changed while opening")


def _open_private_file(logs_fd: int, name: str) -> int:
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, 0o600, dir_fd=logs_fd)
    try:
        _check_private_file(fd, logs_fd, name)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _entry_exists(logs_fd: int, name: str) -> bool:
    try:
        os.lstat(name, dir_fd=logs_fd)
        return True
    except FileNotFoundError:
        return False


def _tail(fd: int) -> bytes:
    start = max(0, os.fstat(fd).st_size - MAX_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    data = os.read(fd, MAX_BYTES)
    if start:
        data = data.partition(b"\n")[2]
    return data[: data.rfind(b"\n") + 1]


class RunsAudit:
    def __init__(self, root_fd: int) -> None:
        self.root_fd = root_fd

    def append(self, event: dict[str, object]) -> None:
        data = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_BYTES:
            raise OSError("audit record exceeds the storage limit")
        logs_fd = _open_logs_dir(self.root_fd)
        try:
            fd = _open_private_file(logs_fd, AUDIT_FILE)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                _check_private_file(fd, logs_fd, AUDIT_FILE)
                rotate = os.fstat(fd).st_size + len(data) > MAX_BYTES
                if rotate or _entry_exists(logs_fd, PREVIOUS_FILE):
                    previous_fd = _open_private_file(logs_fd, PREVIOUS_FILE)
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
        finally:
            os.close(logs_fd)

    def record_create(
        self,
        *,
        repo: str,
        agent: str,
        prompt: str,
        idempotency_key: str | None = None,
    ) -> str:
        timestamp = datetime.now(UTC).isoformat()
        record: dict[str, object] = {
            "time": timestamp,
            "actor": "local-cli",
            "action": "create",
            "outcome": "requested",
            "repo": repo,
            "agent": agent,
            "prompt": digest_text(prompt),
        }
        if idempotency_key is not None:
            record["idempotency_key"] = _digest_key(idempotency_key)
        self.append(record)
        return timestamp

    def record_denied_create(
        self,
        *,
        repo: str | dict[str, int | str],
        agent: str,
        prompt: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> None:
        record: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(),
            "actor": "local-cli",
            "action": "create",
            "outcome": "denied",
            "reason": reason,
            "repo": repo,
            "agent": agent,
            "prompt": digest_text(prompt),
        }
        if idempotency_key is not None:
            record["idempotency_key"] = _digest_key(idempotency_key)
        self.append(record)

    def record_stop(self, *, run_id: str, repo: str) -> str:
        timestamp = datetime.now(UTC).isoformat()
        self.append(
            {
                "time": timestamp,
                "actor": "local-cli",
                "action": "stop",
                "outcome": "requested",
                "run_id": run_id,
                "repo": repo,
            }
        )
        return timestamp
