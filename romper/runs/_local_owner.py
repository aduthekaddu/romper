"""Detached local-root fixture run owner.

Coordinates one bundled codex fixture process in explicit --local-root mode,
polls SQLite for cooperative stop requests, captures a trusted snapshot after
the owned fixture exits, and settles the run atomically.
"""

import argparse
import fcntl
import json
import os
import signal
from pathlib import Path

from romper.runs import (
    RunError,
    driver,
    open_private_subdir,
    valid_run_id,
    valid_sha40,
)
from romper.runs.layout import HOME, WORKTREE, RunsLayout, check_private_lock_file
from romper.runs.store import SHA256_HEX_RE, RunStore

OWNER_LOCK_FILE = "owner.lock"


def acquire_private_lock(run_dir_fd: int, filename: str, busy_message: str) -> int:
    """Lock a staging file, then publish it as filename.

    stop probes only the published name, so its shared lock can never meet
    this exclusive lock. A second acquirer fails on the staging lock or on
    the published name.
    """
    staging = f"{filename}.new"
    lock_fd = os.open(
        staging,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=run_dir_fd,
    )
    try:
        os.set_inheritable(lock_fd, False)
        check_private_lock_file(lock_fd, run_dir_fd, staging)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunError("run_in_progress", busy_message) from None
        try:
            os.lstat(filename, dir_fd=run_dir_fd)
        except FileNotFoundError:
            os.rename(staging, filename, src_dir_fd=run_dir_fd, dst_dir_fd=run_dir_fd)
            return lock_fd
        raise RunError("run_in_progress", busy_message)
    except BaseException:
        os.close(lock_fd)
        raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write on owner readiness pipe")
        written += count


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--local-root", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--turn-id", type=int, required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--audit-time", required=True)
    parser.add_argument("--prompt-length", type=int, required=True)
    parser.add_argument("--prompt-sha256", required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    parsed = _parse_args(argv)
    ready_fd: int | None = parsed.ready_fd
    if ready_fd is None or ready_fd < 3:
        return 1
    try:
        os.set_inheritable(ready_fd, False)
    except OSError:
        return 1

    def _notify_ready(payload: dict[str, object]) -> None:
        nonlocal ready_fd
        if ready_fd is None:
            return
        fd = ready_fd
        ready_fd = None
        try:
            raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            _write_all(fd, raw)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    layout: RunsLayout | None = None
    run_dir_fd: int | None = None
    lock_fd: int | None = None
    store: RunStore | None = None
    clock: driver.MonotonicClock | None = None
    failure: RunError | None = None
    settled = False

    def _on_sigterm(_signum: int, _frame: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise RunError("owner_terminated", "local run owner was terminated")

    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        run_id: str = parsed.run_id
        turn_id: int = parsed.turn_id
        base_sha: str = parsed.base_sha
        prompt_length: int = parsed.prompt_length
        prompt_sha256: str = parsed.prompt_sha256
        if (
            not valid_run_id(run_id)
            or turn_id < 1
            or not valid_sha40(base_sha)
            or prompt_length < 0
            or not SHA256_HEX_RE.fullmatch(prompt_sha256)
        ):
            raise RunError("run_failed", "local run owner arguments are invalid")

        clock = driver.MonotonicClock(parsed.audit_time)
        prompt_digest: dict[str, int | str] = {
            "length": prompt_length,
            "sha256": prompt_sha256,
        }

        layout = RunsLayout.local(parsed.local_root)
        run_dir_fd = layout.open_run_dir(run_id, create=False)
        worktree_fd = open_private_subdir(run_dir_fd, WORKTREE, create=False)
        os.close(worktree_fd)
        home_fd = open_private_subdir(run_dir_fd, HOME, create=False)
        os.close(home_fd)

        lock_fd = acquire_private_lock(
            run_dir_fd, OWNER_LOCK_FILE, "run already has an active local owner"
        )
        store = RunStore(layout)
        driver.drive_turn(
            layout,
            store,
            run_dir_fd,
            run_id=run_id,
            turn_id=turn_id,
            base_sha=base_sha,
            prompt_digest=prompt_digest,
            clock=clock,
            on_running=lambda run: _notify_ready({"ok": True, "run": run}),
        )
        settled = True
        return 0
    except RunError as error:
        failure = error
        return 1
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if not settled:
            if failure is None:
                failure = RunError("run_failed", "local run owner execution failed")
            if store is not None and clock is not None:
                driver.fail_run(
                    store, parsed.run_id, parsed.turn_id, failure.code, clock
                )
            _notify_ready(
                {"ok": False, "code": failure.code, "message": failure.message}
            )
        if ready_fd is not None:
            try:
                os.close(ready_fd)
            except OSError:
                pass
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        if run_dir_fd is not None:
            try:
                os.close(run_dir_fd)
            except OSError:
                pass
        if layout is not None:
            try:
                os.close(layout.root_fd)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
