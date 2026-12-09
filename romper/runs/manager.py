"""Local-root fixture run manager."""

import fcntl
import hashlib
import json
import os
import secrets
import selectors
import subprocess
import sys
import time
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RepoConfig,
    RunError,
    valid_idempotency_key,
    valid_run_id,
    valid_sha40,
)
from romper.runs._local_owner import OWNER_LOCK_FILE, acquire_private_lock
from romper.runs.audit import digest_text
from romper.runs.codex import (
    GROUP_TERM_GRACE_SECONDS,
    ensure_codex_fixture_available,
    run_codex_fixture,
)
from romper.runs.layout import WORKTREE, RunsLayout, check_private_lock_file
from romper.runs.store import (
    EXECUTION_MODE_BACKGROUND,
    EXECUTION_MODE_DAEMON,
    EXECUTION_MODE_FOREGROUND,
    RunStore,
)
from romper.runs.worktree import (
    capture_snapshot,
    clear_snapshot_refs,
    prepare_run_workspace,
    publish_snapshot_refs,
    resolve_source_repo,
    validate_base_tree,
)

LAUNCH_LOCK_FILE = "launch.lock"
OWNER_STARTUP_TIMEOUT_SECONDS = 15.0
OWNER_TERM_GRACE_SECONDS = GROUP_TERM_GRACE_SECONDS + 3.0
MISSING_OWNER_GRACE_SECONDS = 3.0
STOP_WAIT_TIMEOUT_SECONDS = 25.0
STOP_POLL_INTERVAL_SECONDS = 0.02
MAX_READY_BYTES = 16 * 1024
CREATE_WAIT_TIMEOUT_SECONDS = 120.0
CREATE_WAIT_POLL_SECONDS = 0.1
SETTLED_RUN_ERRORS = {"stopped": "run_stopped", "interrupted": "run_interrupted"}


def _create_request_digest(
    *,
    repo: RepoConfig,
    agent: str,
    prompt: str,
) -> str:
    canonical = json.dumps(
        {
            "version": 2,
            "repo": repo.slug,
            "repo_path": str(repo.path),
            "base_ref": repo.base_ref,
            "agent": agent,
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _owner_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
    }
    for key in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _read_ready_payload(fd: int, *, timeout: float) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while b"\n" not in buf and len(buf) < MAX_READY_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunError("worker_timeout", "timed out starting local run owner")
            if not selector.select(timeout=remaining):
                raise RunError("worker_timeout", "timed out starting local run owner")
            chunk = os.read(fd, MAX_READY_BYTES - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    except OSError:
        raise RunError(
            "worker_failed", "could not read local run owner readiness"
        ) from None
    finally:
        selector.unregister(fd)
        selector.close()

    if b"\n" not in buf:
        raise RunError("worker_failed", "local run owner failed to start")
    line = bytes(buf.partition(b"\n")[0])
    try:
        payload = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RunError(
            "worker_failed", "local run owner returned invalid startup response"
        ) from None
    if not isinstance(payload, dict):
        raise RunError(
            "worker_failed", "local run owner returned invalid startup response"
        )
    return payload


def _reap_owner_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=OWNER_TERM_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass


class LockState(Enum):
    ABSENT = "absent"
    HELD = "held"
    RELEASED = "released"


def _probe_lock(lock_fd: int) -> LockState:
    """A shared probe: it never takes a lock an exclusive holder has."""
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return LockState.HELD
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    return LockState.RELEASED


class _MonotonicClock:
    def __init__(self, floor: str | None = None) -> None:
        self._last = datetime.fromisoformat(floor).astimezone(UTC) if floor else None

    def now(self) -> str:
        current = datetime.now(UTC)
        if self._last is not None and current < self._last:
            current = self._last
        self._last = current
        return current.isoformat()


class LocalRunManager:
    def __init__(self, layout: RunsLayout) -> None:
        self.layout = layout
        self.store = RunStore(layout)

    def _inspect_lock(self, run_id: str, filename: str) -> LockState:
        self.layout.verify_root()
        try:
            run_dir_fd = self.layout.open_run_dir(run_id, create=False)
        except FileNotFoundError:
            return LockState.ABSENT
        try:
            try:
                lock_fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=run_dir_fd,
                )
            except FileNotFoundError:
                return LockState.ABSENT
            try:
                check_private_lock_file(lock_fd, run_dir_fd, filename)
                return _probe_lock(lock_fd)
            finally:
                os.close(lock_fd)
        finally:
            os.close(run_dir_fd)

    def _inspect_daemon_lock(self) -> LockState:
        self.layout.verify_root()
        try:
            lock_fd = self.layout.open_daemon_lock(create=False)
        except FileNotFoundError:
            return LockState.ABSENT
        try:
            return _probe_lock(lock_fd)
        finally:
            os.close(lock_fd)

    def _reserve_run(
        self,
        *,
        repo: RepoConfig,
        agent: str,
        prompt: str,
        audit_time: str,
        execution_mode: str,
        idempotency_key: str | None = None,
    ) -> tuple[
        dict[str, object] | None,
        str,
        int,
        Path,
        str,
        dict[str, int | str],
        _MonotonicClock,
        dict[str, object] | None,
    ]:
        if agent != "codex":
            raise RunError("unsupported_agent", "only the codex fixture is supported")
        if idempotency_key is not None and not valid_idempotency_key(idempotency_key):
            raise RunError(
                "invalid_idempotency_key",
                f"idempotency key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} "
                "printable non-whitespace ASCII characters",
            )

        clock = _MonotonicClock(audit_time)
        prompt_digest = digest_text(prompt)
        request_sha256 = (
            _create_request_digest(
                repo=repo,
                agent=agent,
                prompt=prompt,
            )
            if idempotency_key is not None
            else None
        )
        if idempotency_key is not None and request_sha256 is not None:
            replayed_run = self.store.lookup_idempotency_claim(
                repo=repo.slug,
                idempotency_key=idempotency_key,
                request_sha256=request_sha256,
                execution_mode=execution_mode,
            )
            if replayed_run is not None:
                return (
                    replayed_run,
                    "",
                    0,
                    repo.path,
                    "",
                    prompt_digest,
                    clock,
                    None,
                )
        src_git_dir, base_sha = resolve_source_repo(
            self.layout, repo.path, repo.base_ref
        )

        run_id = secrets.token_hex(8)
        expected_worktree = self.layout.run_dir(run_id) / WORKTREE

        reservation = self.store.create_run(
            run_id=run_id,
            repo=repo.slug,
            agent=agent,
            worktree=str(expected_worktree),
            base_sha=base_sha,
            created_at=clock.now(),
            prompt_digest=prompt_digest,
            execution_mode=execution_mode,
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
        )
        if not reservation.claimed:
            if reservation.replayed_run is None:
                raise RunError(
                    "store_unavailable",
                    "idempotency replay did not return a persisted run",
                )
            return (
                reservation.replayed_run,
                "",
                0,
                src_git_dir,
                base_sha,
                prompt_digest,
                clock,
                None,
            )
        if reservation.turn_id is None:
            raise RunError(
                "store_unavailable",
                "run reservation did not return an initial turn",
            )
        return (
            None,
            run_id,
            reservation.turn_id,
            src_git_dir,
            base_sha,
            prompt_digest,
            clock,
            reservation.created_run,
        )

    def create(
        self,
        *,
        repo: RepoConfig,
        agent: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None,
        wait: bool,
    ) -> dict[str, object]:
        """Queue the run for the run daemon when one serves this root. With no
        daemon, run it in this process (wait) or in a per-run owner."""
        if self._inspect_daemon_lock() is not LockState.HELD:
            create = self.create_and_wait if wait else self.create_background
            return create(
                repo=repo,
                agent=agent,
                prompt=prompt,
                audit_time=audit_time,
                idempotency_key=idempotency_key,
            )
        replayed_run, *_, created_run = self._reserve_run(
            repo=repo,
            agent=agent,
            prompt=prompt,
            audit_time=audit_time,
            execution_mode=EXECUTION_MODE_DAEMON,
            idempotency_key=idempotency_key,
        )
        # The run as committed or replayed, never a later read: the daemon
        # may already have moved it on.
        run = replayed_run if replayed_run is not None else created_run
        if run is None:
            raise RunError("store_unavailable", "run reservation returned no run")
        if wait:
            return self._wait_for_settle(str(run["run_id"]))
        return run

    def _wait_for_settle(self, run_id: str) -> dict[str, object]:
        """Poll a daemon run until it settles. Only completed is a result."""
        deadline = time.monotonic() + CREATE_WAIT_TIMEOUT_SECONDS
        while True:
            # Probe before the row read: a daemon that settles the run and
            # exits in between is not reported lost.
            daemon = self._inspect_daemon_lock()
            run, failure_reason = self.store.read_run_for_stop(run_id)
            state = str(run["state"])
            if state == "completed":
                return run
            if state == "failed":
                raise RunError(
                    failure_reason or "run_failed",
                    f"run {run_id} failed",
                    run_id=run_id,
                    state=state,
                )
            if state in SETTLED_RUN_ERRORS:
                raise RunError(
                    SETTLED_RUN_ERRORS[state],
                    f"run {run_id} is {state}",
                    run_id=run_id,
                    state=state,
                )
            if daemon is not LockState.HELD:
                raise RunError(
                    "daemon_unavailable",
                    f"the run daemon stopped before run {run_id} settled",
                    run_id=run_id,
                    state=state,
                )
            if time.monotonic() >= deadline:
                raise RunError(
                    "wait_timeout",
                    f"run {run_id} did not settle in time",
                    run_id=run_id,
                    state=state,
                )
            time.sleep(CREATE_WAIT_POLL_SECONDS)

    def create_and_wait(
        self,
        *,
        repo: RepoConfig,
        agent: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        (
            replayed_run,
            run_id,
            turn_id,
            src_git_dir,
            base_sha,
            prompt_digest,
            clock,
            _,
        ) = self._reserve_run(
            repo=repo,
            agent=agent,
            prompt=prompt,
            audit_time=audit_time,
            execution_mode=EXECUTION_MODE_FOREGROUND,
            idempotency_key=idempotency_key,
        )
        if replayed_run is not None:
            return replayed_run

        run_dir_fd: int | None = None
        try:
            validate_base_tree(src_git_dir, base_sha, self.layout)
            run_dir_fd = self.layout.open_run_dir(run_id, create=True)
            created_run_dir = self.layout.run_dir(run_id)
            _, worktree, home_dir = prepare_run_workspace(
                run_dir_fd,
                created_run_dir,
                src_git_dir,
                repo.base_ref,
                base_sha,
                self.layout,
            )
            started_at = clock.now()
            message_at = clock.now()
            self.store.mark_running(
                run_id=run_id,
                turn_id=turn_id,
                started_at=started_at,
                base_sha=base_sha,
                message_at=message_at,
                prompt_digest=prompt_digest,
            )

            def _record_event(event_type: str, payload: dict[str, object]) -> None:
                self.store.append_event(
                    run_id=run_id,
                    turn_id=turn_id,
                    event_type=event_type,
                    created_at=clock.now(),
                    payload=payload,
                )

            run_codex_fixture(
                worktree=worktree,
                home_dir=home_dir,
                prompt_digest=prompt_digest,
                on_event=_record_event,
            )
            snapshot = capture_snapshot(
                run_dir_fd,
                created_run_dir,
                base_sha,
                self.layout,
            )
            refs_staged = False
            settled = False

            def _publish_candidate_refs() -> None:
                nonlocal refs_staged
                refs_staged = True
                publish_snapshot_refs(
                    run_dir_fd,
                    created_run_dir,
                    snapshot.revision_sha,
                    self.layout,
                )

            try:
                result = self.store.complete_run(
                    run_id=run_id,
                    turn_id=turn_id,
                    revision_sha=snapshot.revision_sha,
                    tree_sha=snapshot.tree_sha,
                    finished_at=clock.now(),
                    before_commit=_publish_candidate_refs,
                )
                settled = True
                return result
            finally:
                if not settled and refs_staged:
                    try:
                        clear_snapshot_refs(
                            run_dir_fd,
                            created_run_dir,
                            snapshot.revision_sha,
                            self.layout,
                        )
                    except (RunError, OSError):
                        pass
        except RunError as error:
            try:
                self.store.fail_run(
                    run_id=run_id,
                    turn_id=turn_id,
                    reason=error.code,
                    finished_at=clock.now(),
                    snapshot_status="failed",
                )
            except (RunError, OSError):
                pass
            raise RunError(error.code, error.message, run_id=run_id) from None
        except (OSError, ValueError):
            try:
                self.store.fail_run(
                    run_id=run_id,
                    turn_id=turn_id,
                    reason="run_failed",
                    finished_at=clock.now(),
                    snapshot_status="failed",
                )
            except (RunError, OSError):
                pass
            raise RunError(
                "run_failed",
                "local run execution failed",
                run_id=run_id,
            ) from None
        finally:
            if run_dir_fd is not None:
                os.close(run_dir_fd)

    def create_background(
        self,
        *,
        repo: RepoConfig,
        agent: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        (
            replayed_run,
            run_id,
            turn_id,
            src_git_dir,
            base_sha,
            prompt_digest,
            clock,
            _,
        ) = self._reserve_run(
            repo=repo,
            agent=agent,
            prompt=prompt,
            audit_time=audit_time,
            execution_mode=EXECUTION_MODE_BACKGROUND,
            idempotency_key=idempotency_key,
        )
        if replayed_run is not None:
            return replayed_run

        run_dir_fd: int | None = None
        launch_lock_fd: int | None = None
        ready_r: int | None = None
        ready_w: int | None = None
        owner_proc: subprocess.Popen[bytes] | None = None
        handed_off = False
        try:
            run_dir_fd = self.layout.open_run_dir(run_id, create=True)
            created_run_dir = self.layout.run_dir(run_id)
            launch_lock_fd = acquire_private_lock(
                run_dir_fd, LAUNCH_LOCK_FILE, "run already has an active local launch"
            )
            validate_base_tree(src_git_dir, base_sha, self.layout)
            ensure_codex_fixture_available()
            prepare_run_workspace(
                run_dir_fd,
                created_run_dir,
                src_git_dir,
                repo.base_ref,
                base_sha,
                self.layout,
            )
            ready_r, ready_w = os.pipe()
            try:
                owner_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-P",
                        "-B",
                        "-m",
                        "romper.runs._local_owner",
                        "--local-root",
                        str(self.layout.root),
                        "--run-id",
                        run_id,
                        "--turn-id",
                        str(turn_id),
                        "--base-sha",
                        base_sha,
                        "--audit-time",
                        clock.now(),
                        "--prompt-length",
                        str(prompt_digest["length"]),
                        "--prompt-sha256",
                        str(prompt_digest["sha256"]),
                        "--ready-fd",
                        str(ready_w),
                    ],
                    cwd=created_run_dir,
                    env=_owner_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    pass_fds=(ready_w,),
                    start_new_session=True,
                )
            except OSError:
                raise RunError(
                    "worker_failed", "could not launch local run owner"
                ) from None
            os.close(ready_w)
            ready_w = None

            response = _read_ready_payload(
                ready_r, timeout=OWNER_STARTUP_TIMEOUT_SECONDS
            )
            if response.get("ok") is True and isinstance(response.get("run"), dict):
                handed_off = True
                return response["run"]

            code = response.get("code")
            message = response.get("message")
            raise RunError(
                code if isinstance(code, str) and code else "worker_failed",
                (
                    message
                    if isinstance(message, str) and message
                    else "local run owner failed to start"
                ),
                run_id=run_id,
            )
        except RunError as error:
            if owner_proc is not None and not handed_off:
                _reap_owner_process(owner_proc)
            try:
                self.store.fail_run(
                    run_id=run_id,
                    turn_id=turn_id,
                    reason=error.code,
                    finished_at=clock.now(),
                    snapshot_status="failed",
                )
            except (RunError, OSError):
                pass
            raise RunError(error.code, error.message, run_id=run_id) from None
        except (OSError, ValueError):
            if owner_proc is not None and not handed_off:
                _reap_owner_process(owner_proc)
            try:
                self.store.fail_run(
                    run_id=run_id,
                    turn_id=turn_id,
                    reason="run_failed",
                    finished_at=clock.now(),
                    snapshot_status="failed",
                )
            except (RunError, OSError):
                pass
            raise RunError(
                "run_failed",
                "local run execution failed",
                run_id=run_id,
            ) from None
        finally:
            if ready_r is not None:
                os.close(ready_r)
            if ready_w is not None:
                os.close(ready_w)
            if launch_lock_fd is not None:
                os.close(launch_lock_fd)
            if run_dir_fd is not None:
                os.close(run_dir_fd)

    def stop(self, run_id: str) -> dict[str, object]:
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        request = self.store.request_stop(
            run_id=run_id, requested_at=_MonotonicClock().now()
        )
        if not request.needs_wait:
            if request.settled_run is None:
                raise RunError(
                    "store_unavailable",
                    "stopped run readback was unavailable",
                    run_id=run_id,
                )
            return request.settled_run

        deadline = time.monotonic() + STOP_WAIT_TIMEOUT_SECONDS
        startup_deadline = min(
            deadline, time.monotonic() + OWNER_STARTUP_TIMEOUT_SECONDS
        )
        missing_owner_deadline = min(
            startup_deadline, time.monotonic() + MISSING_OWNER_GRACE_SECONDS
        )
        while True:
            # Probe before reading the row: each lock holder settles or fails
            # the run before it releases its lock, and publishes the lock only
            # once held, so this row read already shows why a lock is free.
            try:
                launch = self._inspect_lock(run_id, LAUNCH_LOCK_FILE)
                owner = self._inspect_lock(run_id, OWNER_LOCK_FILE)
                daemon = self._inspect_daemon_lock()
            except OSError:
                raise RunError(
                    "run_failed",
                    "local run owner lock could not be verified",
                    run_id=run_id,
                ) from None

            run_payload, failure_reason = self.store.read_run_for_stop(run_id)
            state = str(run_payload["state"])
            if state == "stopped":
                if (
                    run_payload.get("snapshot_status") != "verified"
                    or not valid_sha40(run_payload.get("base_sha"))
                    or not valid_sha40(run_payload.get("revision_sha"))
                    or not valid_sha40(run_payload.get("tree_sha"))
                ):
                    raise RunError(
                        "run_failed",
                        f"stopped run {run_id} does not have a verified snapshot",
                        run_id=run_id,
                        state=state,
                    )
                while owner is LockState.HELD and time.monotonic() < deadline:
                    time.sleep(STOP_POLL_INTERVAL_SECONDS)
                    try:
                        owner = self._inspect_lock(run_id, OWNER_LOCK_FILE)
                    except OSError:
                        break
                return run_payload
            if state == "failed":
                raise RunError(
                    failure_reason or "run_failed",
                    f"run {run_id} failed during stop",
                    run_id=run_id,
                    state=state,
                )
            if state == "completed":
                raise RunError(
                    "run_already_completed",
                    f"run {run_id} completed before stop",
                    run_id=run_id,
                    state=state,
                )
            if state == "interrupted":
                raise RunError(
                    "run_interrupted",
                    f"run {run_id} is already interrupted",
                    run_id=run_id,
                    state=state,
                )

            now = time.monotonic()
            if request.daemon_run:
                # The run daemon owns this run, not a per-run owner.
                if daemon is not LockState.HELD:
                    raise RunError(
                        "worker_unavailable",
                        f"the run daemon for {run_id} is unavailable",
                        run_id=run_id,
                        state=state,
                    )
            elif owner is LockState.HELD:
                pass
            elif (
                owner is LockState.RELEASED
                or launch is LockState.RELEASED
                or (launch is LockState.ABSENT and now >= missing_owner_deadline)
            ):
                raise RunError(
                    "worker_unavailable",
                    f"local run owner for {run_id} is unavailable",
                    run_id=run_id,
                    state=state,
                )
            elif launch is LockState.HELD and now >= startup_deadline:
                raise RunError(
                    "stop_timeout",
                    f"timed out waiting for run {run_id} owner startup",
                    run_id=run_id,
                    state=state,
                )

            if now >= deadline:
                raise RunError(
                    "stop_timeout",
                    f"timed out waiting for run {run_id} to stop",
                    run_id=run_id,
                    state=state,
                )
            time.sleep(STOP_POLL_INTERVAL_SECONDS)

    def list_runs(
        self, *, repo: str | None, state: str | None
    ) -> list[dict[str, object]]:
        return self.store.list_runs(repo=repo, state=state)

    def show(self, run_id: str) -> dict[str, object]:
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        return self.store.show_run(run_id)
