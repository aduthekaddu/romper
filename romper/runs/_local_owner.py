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
import stat
from datetime import UTC, datetime
from pathlib import Path

from romper.runs import (
    RunError,
    open_local_root,
    open_private_subdir,
    valid_run_id,
    valid_sha40,
)
from romper.runs.codex import (
    BACKGROUND_FIXTURE_TIMEOUT_SECONDS,
    CodexFixtureSession,
)
from romper.runs.store import SHA256_HEX_RE, STATE_DIR, RunStore
from romper.runs.worktree import (
    capture_snapshot,
    clear_snapshot_refs,
    publish_snapshot_refs,
)

RUNS_SUBDIR = "runs"
OWNER_LOCK_FILE = "owner.lock"


class _MonotonicClock:
    def __init__(self, floor: str | None = None) -> None:
        self._last = datetime.fromisoformat(floor).astimezone(UTC) if floor else None

    def now(self) -> str:
        current = datetime.now(UTC)
        if self._last is not None and current < self._last:
            current = self._last
        self._last = current
        return current.isoformat()


def check_private_lock_file(
    fd: int,
    run_dir_fd: int,
    filename: str = OWNER_LOCK_FILE,
) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OSError("owner lock must be a private single-link regular file")
    entry = os.lstat(filename, dir_fd=run_dir_fd)
    if not stat.S_ISREG(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        raise OSError("owner lock path changed while opening")


def _open_run_dir(root_fd: int, run_id: str) -> int:
    state_fd = open_private_subdir(root_fd, STATE_DIR, create=False)
    try:
        runs_fd = open_private_subdir(state_fd, RUNS_SUBDIR, create=False)
    finally:
        os.close(state_fd)
    try:
        return open_private_subdir(runs_fd, run_id, create=False)
    finally:
        os.close(runs_fd)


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

    root_fd: int | None = None
    run_dir_fd: int | None = None
    lock_fd: int | None = None
    session: CodexFixtureSession | None = None
    store: RunStore | None = None
    clock: _MonotonicClock | None = None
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

        clock = _MonotonicClock(parsed.audit_time)
        prompt_digest: dict[str, int | str] = {
            "length": prompt_length,
            "sha256": prompt_sha256,
        }

        root_fd, resolved_root = open_local_root(parsed.local_root)
        run_dir_fd = _open_run_dir(root_fd, run_id)
        run_dir = resolved_root / STATE_DIR / RUNS_SUBDIR / run_id
        worktree_fd = open_private_subdir(run_dir_fd, "worktree", create=False)
        os.close(worktree_fd)
        home_fd = open_private_subdir(run_dir_fd, "home", create=False)
        os.close(home_fd)
        worktree = run_dir / "worktree"
        home_dir = run_dir / "home"

        lock_fd = acquire_private_lock(
            run_dir_fd, OWNER_LOCK_FILE, "run already has an active local owner"
        )
        store = RunStore(root_fd, resolved_root)
        session = CodexFixtureSession.start(worktree=worktree, home_dir=home_dir)

        started_at = clock.now()
        message_at = clock.now()
        running_run = store.mark_running(
            run_id=run_id,
            turn_id=turn_id,
            started_at=started_at,
            base_sha=base_sha,
            message_at=message_at,
            prompt_digest=prompt_digest,
        )
        _notify_ready({"ok": True, "run": running_run})

        def _record_event(event_type: str, payload: dict[str, object]) -> None:
            assert store is not None and clock is not None
            store.append_event(
                run_id=run_id,
                turn_id=turn_id,
                event_type=event_type,
                created_at=clock.now(),
                payload=payload,
            )

        outcome = session.run_turn(
            prompt_digest=prompt_digest,
            on_event=_record_event,
            should_stop=lambda: store.is_stop_requested(run_id),
            timeout=BACKGROUND_FIXTURE_TIMEOUT_SECONDS,
        )
        session.verify_exited()
        session.close()
        session = None

        snapshot = capture_snapshot(
            run_dir_fd,
            run_dir,
            base_sha,
            resolved_root,
        )
        refs_staged = False

        def _publish_candidate_refs() -> None:
            nonlocal refs_staged
            refs_staged = True
            assert run_dir_fd is not None
            publish_snapshot_refs(
                run_dir_fd,
                run_dir,
                snapshot.revision_sha,
                resolved_root,
            )

        try:
            store.settle_background_run(
                run_id=run_id,
                turn_id=turn_id,
                revision_sha=snapshot.revision_sha,
                tree_sha=snapshot.tree_sha,
                finished_at=clock.now(),
                force_stopped=(outcome == "stopped"),
                before_commit=_publish_candidate_refs,
            )
            settled = True
        finally:
            if not settled and refs_staged:
                try:
                    stored = store.show_run(run_id)
                    if stored["revision_sha"] != snapshot.revision_sha:
                        clear_snapshot_refs(
                            run_dir_fd,
                            run_dir,
                            snapshot.revision_sha,
                            resolved_root,
                        )
                except (RunError, OSError):
                    pass
        return 0
    except RunError as error:
        failure = error
        return 1
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if session is not None:
            session.close()
        if not settled:
            if failure is None:
                failure = RunError("run_failed", "local run owner execution failed")
            if store is not None and clock is not None:
                try:
                    store.fail_run(
                        run_id=parsed.run_id,
                        turn_id=parsed.turn_id,
                        reason=failure.code,
                        finished_at=clock.now(),
                        snapshot_status="failed",
                    )
                except (RunError, OSError):
                    pass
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
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
