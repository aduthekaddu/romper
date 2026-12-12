"""Write-before-act private JSONL audit log for local runs."""

import fcntl
import hashlib
import json
import os
import stat
from datetime import UTC, datetime

from romper.runs import Caller
from romper.runs.layout import AUDIT_FILE, RunsLayout

MAX_BYTES = 10 * 1024 * 1024
PREVIOUS_FILE = f"{AUDIT_FILE}.1"
# Every request that asks to change a run that already exists. A refusal of
# one of these is recorded as a denial of that action.
MUTATING_ACTIONS = frozenset({"stop", "interrupt", "message", "resume", "steer"})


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
    def __init__(self, layout: RunsLayout) -> None:
        self.layout = layout

    def append(self, event: dict[str, object]) -> None:
        data = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > MAX_BYTES:
            raise OSError("audit record exceeds the storage limit")
        logs_fd = self.layout.open_logs_dir()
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
        caller: Caller,
        idempotency_key: str | None = None,
    ) -> str:
        timestamp = datetime.now(UTC).isoformat()
        record: dict[str, object] = {
            "time": timestamp,
            "actor": caller.actor,
            "transport": caller.transport.value,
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
        caller: Caller,
        idempotency_key: str | None = None,
    ) -> None:
        record: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(),
            "actor": caller.actor,
            "transport": caller.transport.value,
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

    def record_recovery(
        self, *, run_id: str, repo: str, outcome: str, reason: str | None
    ) -> str:
        """Record how the daemon settled a run an earlier daemon left active.
        It is written before the row changes, so nothing settles unrecorded."""
        timestamp = datetime.now(UTC).isoformat()
        record: dict[str, object] = {
            "time": timestamp,
            "actor": "daemon",
            "action": "recover",
            "outcome": outcome,
            "run_id": run_id,
            "repo": repo,
        }
        if reason is not None:
            record["reason"] = reason
        self.append(record)
        return timestamp

    def record_display_release(self, *, display: int) -> None:
        """Record that the daemon releases a run display no active run names.
        It is written before the display is stopped, so none goes unrecorded."""
        self.append(
            {
                "time": datetime.now(UTC).isoformat(),
                "actor": "daemon",
                "action": "release_display",
                "outcome": "requested",
                "display": display,
            }
        )

    def record_turn(
        self,
        *,
        action: str,
        run_id: str | dict[str, int | str],
        repo: str | None,
        prompt: str,
        caller: Caller,
        idempotency_key: str | None = None,
        reason: str | None = None,
    ) -> str:
        """Record one more turn asked for on a run that already exists. The
        prompt is a digest, as in every record: the text stays in the store,
        and a replay key is a digest too. A `reason` names why the request was
        denied before anything was stored.

        A request that named no run of this root has no repository to record
        and the key is left out, and a run id the rules refuse is a caller's
        own string, so it is recorded as a digest."""
        timestamp = datetime.now(UTC).isoformat()
        record: dict[str, object] = {
            "time": timestamp,
            "actor": caller.actor,
            "transport": caller.transport.value,
            "action": action,
            "outcome": "requested" if reason is None else "denied",
        }
        if reason is not None:
            record["reason"] = reason
        record["run_id"] = run_id
        if repo is not None:
            record["repo"] = repo
        record["prompt"] = digest_text(prompt)
        if idempotency_key is not None:
            record["idempotency_key"] = _digest_key(idempotency_key)
        self.append(record)
        return timestamp

    def record_credential(self, *, operation: str, agent: str, kind: str) -> str:
        """Record a credential change before it happens. The record names the
        action, the agent and the kind that is being stored. A login is
        recorded once the agent has signed in and before the account file is
        stored, so a login that never got that far records nothing. The value never
        appears, here or anywhere else, not even as a digest."""
        if operation not in ("set", "login", "clear"):
            raise ValueError("a credential record names only set, login or clear")
        timestamp = datetime.now(UTC).isoformat()
        self.append(
            {
                "time": timestamp,
                "actor": "local-cli",
                "action": f"credential_{operation}",
                "outcome": "requested",
                "agent": agent,
                "kind": kind,
            }
        )
        return timestamp

    def record_control(
        self,
        *,
        action: str,
        run_id: str | dict[str, int | str],
        repo: str | None,
        caller: Caller,
        reason: str | None = None,
    ) -> str:
        """Record a stop or an interrupt of a run before it is asked for. A
        `reason` names why the request was denied before anything happened.

        The run id and the repository follow `record_turn`'s rules: a request
        that named no run of this root records no repository, and a refused
        run id is recorded as a digest."""
        if action not in ("stop", "interrupt"):
            raise ValueError("a control record names only stop or interrupt")
        timestamp = datetime.now(UTC).isoformat()
        record: dict[str, object] = {
            "time": timestamp,
            "actor": caller.actor,
            "transport": caller.transport.value,
            "action": action,
            "outcome": "requested" if reason is None else "denied",
        }
        if reason is not None:
            record["reason"] = reason
        record["run_id"] = run_id
        if repo is not None:
            record["repo"] = repo
        self.append(record)
        return timestamp

    def record_denied(
        self, *, action: str, run_id: str, repo: str, reason: str, caller: Caller
    ) -> None:
        """Record that a request on an existing run was refused, with the code
        it was refused for.

        Every refusal leaves a denial, whoever refused it. A request the
        manager refused has the request's own record before this one, and
        names the repository of the run that record named.
        """
        if action not in MUTATING_ACTIONS:
            raise ValueError(f"a denial record names one of {sorted(MUTATING_ACTIONS)}")
        record: dict[str, object] = {
            "time": datetime.now(UTC).isoformat(),
            "actor": caller.actor,
            "transport": caller.transport.value,
            "action": action,
            "outcome": "denied",
            "reason": reason,
            "run_id": run_id,
            "repo": repo,
        }
        self.append(record)
