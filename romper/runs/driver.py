"""Drive one run: its workspace, the fixture turn, a trusted snapshot, the settle.

The run daemon drives every run through here. It reaches the fixture, the
snapshot and the settle through their modules, so a test can patch one
attribute for each.
"""

import fcntl
import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from romper.runs import (
    RepoConfig,
    RunError,
    SandboxConfig,
    codex,
    launcher,
    scopes,
    store,
    worktree,
)
from romper.runs.layout import HOME, WORKTREE, RunsLayout, RunsMode

# The scope's own TimeoutStopSec, so a stop here never outlasts systemd's.
SCOPE_GRACE_SECONDS = 5.0
# How long the daemon waits for the scope systemd-run created to be loaded and
# to carry an invocation id. The worker has already answered a frame by then.
INVOCATION_WAIT_SECONDS = 5.0
# Why a run whose scope would not drain is failed closed.
SCOPE_UNDRAINED = "scope_undrained"


class MonotonicClock:
    def __init__(self, floor: str | None = None) -> None:
        self._last = datetime.fromisoformat(floor).astimezone(UTC) if floor else None

    def now(self) -> str:
        current = datetime.now(UTC)
        if self._last is not None and current < self._last:
            current = self._last
        self._last = current
        return current.isoformat()


def take_worker_lock(layout: RunsLayout, run_dir_fd: int) -> int:
    """Take the run's worker lock before its first worker starts. The worker
    inherits this descriptor, so the lock stays held until every process that
    can still write to the run directory is gone."""
    lock_fd = layout.open_worker_lock(run_dir_fd, create=True)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise RunError(
            "worker_unavailable", "another worker still holds this run"
        ) from None
    except BaseException:
        os.close(lock_fd)
        raise
    return lock_fd


@contextmanager
def staged_snapshot_refs(
    runs: store.RunStore,
    layout: RunsLayout,
    run_dir_fd: int,
    run_dir: Path,
    *,
    run_id: str,
    revision_sha: str,
) -> Iterator[Callable[[], None]]:
    """Publish a snapshot's refs inside a settle, then keep or clear them by
    the committed row.

    The settle calls the yielded function as its `before_commit`, so the refs
    are on disk before the row names them. If anything then raises, the commit
    may already have happened, so this reads the row back and clears the refs
    only when the row does not hold that revision. It never decides from how
    far the caller got (#51).
    """
    staged = False

    def publish() -> None:
        nonlocal staged
        staged = True
        worktree.publish_snapshot_refs(run_dir_fd, run_dir, revision_sha, layout)

    try:
        yield publish
    except BaseException:
        if staged:
            try:
                if runs.show_run(run_id)["revision_sha"] != revision_sha:
                    worktree.clear_snapshot_refs(
                        run_dir_fd, run_dir, revision_sha, layout
                    )
            except (RunError, OSError):
                pass
        raise


def abandon_if_stopping(stopping: Callable[[], bool] | None) -> None:
    """Leave the run where it is when the daemon is shutting down, so the
    daemon's own settle decides it with the recovery table."""
    if stopping is not None and stopping():
        raise codex.WorkerAbandoned("the run daemon is shutting down")


def start_scope(
    layout: RunsLayout,
    runs: store.RunStore,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int,
) -> scopes.ScopeRecord | None:
    """Name the scope a host worker will run in and persist it before the
    launch, so a crash in between still leaves the daemon the unit to stop.
    A local worker runs in a process group and has no scope."""
    if layout.mode is RunsMode.LOCAL:
        return None
    record = scopes.ScopeRecord(scopes.unit_name(run_id, turn_seq))
    runs.record_scope_unit(run_id=run_id, turn_id=turn_id, unit=record.unit)
    return record


def drain_scope(
    layout: RunsLayout,
    scope: scopes.ScopeRecord | None,
    handle: subprocess.Popen[bytes] | None,
) -> str | None:
    """Drain the scope a host worker ran in, with the live launcher handle when
    this daemon still holds one. None when nothing can write to the run any
    more; otherwise why the scope is not drained."""
    if scope is None:
        return None
    result = scopes.stop(
        handle, scope, grace=SCOPE_GRACE_SECONDS, cgroup_root=layout.cgroup_root
    )
    return None if isinstance(result, scopes.Drained) else result.reason


def drive_turn(
    layout: RunsLayout,
    runs: store.RunStore,
    run_dir_fd: int,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int = 1,
    base_sha: str,
    prompt_digest: dict[str, int | str],
    clock: MonotonicClock,
    lock_fd: int,
    sandbox: SandboxConfig | None = None,
    stopping: Callable[[], bool] | None = None,
    stop_lock: AbstractContextManager[bool] | None = None,
) -> None:
    """Run the fixture turn, polling for stop, then snapshot and settle."""
    run_dir = layout.run_dir(run_id)
    scope = start_scope(layout, runs, run_id=run_id, turn_id=turn_id, turn_seq=turn_seq)
    launch = (
        launcher.local_launch(sandbox)
        if scope is None
        else launcher.host_launch(layout, scope)
    )
    session: codex.CodexFixtureSession | None = None
    undrained: str | None = None
    try:
        session = codex.CodexFixtureSession.start(
            worktree=run_dir / WORKTREE,
            home_dir=run_dir / HOME,
            lock_fd=lock_fd,
            sandbox=launch,
        )
        if scope is not None:
            # The worker answered its first frame, so systemd-run has started
            # the scope. A crash before that leaves the column empty, and the
            # unit name alone still decides every stop.
            invocation_id = scopes.wait_invocation_id(
                session.proc, scope, INVOCATION_WAIT_SECONDS
            )
            if invocation_id is not None:
                scope = scopes.ScopeRecord(scope.unit, invocation_id)
                runs.record_scope_invocation_id(
                    run_id=run_id, turn_id=turn_id, invocation_id=invocation_id
                )
        runs.mark_running(
            run_id=run_id,
            turn_id=turn_id,
            started_at=clock.now(),
            base_sha=base_sha,
            message_at=clock.now(),
            prompt_digest=prompt_digest,
        )

        def record_event(event_type: str, payload: dict[str, object]) -> None:
            runs.append_event(
                run_id=run_id,
                turn_id=turn_id,
                event_type=event_type,
                created_at=clock.now(),
                payload=payload,
            )

        outcome = session.run_turn(
            prompt_digest=prompt_digest,
            on_event=record_event,
            should_stop=lambda: runs.is_stop_requested(run_id),
            should_abandon=stopping,
            timeout=codex.BACKGROUND_FIXTURE_TIMEOUT_SECONDS,
        )
        session.verify_exited()
    finally:
        # Nothing of this turn may still write to the run before it is read,
        # and a launch that never finished its handshake leaves a scope too.
        handle = None if session is None else session.proc
        if session is not None:
            session.close()
        undrained = drain_scope(layout, scope, handle)
    if undrained is not None:
        raise RunError(SCOPE_UNDRAINED, f"the run scope is not drained: {undrained}")

    snapshot = worktree.capture_snapshot(run_dir_fd, run_dir, base_sha, layout)
    # The daemon sets its stop flag under the same lock. A stop that came
    # first leaves the run to the daemon, which settles it as a restart
    # would; a commit that came first stays (invariant 5).
    with stop_lock if stop_lock is not None else nullcontext():
        abandon_if_stopping(stopping)
        with staged_snapshot_refs(
            runs,
            layout,
            run_dir_fd,
            run_dir,
            run_id=run_id,
            revision_sha=snapshot.revision_sha,
        ) as publish_refs:
            runs.settle_background_run(
                run_id=run_id,
                turn_id=turn_id,
                revision_sha=snapshot.revision_sha,
                tree_sha=snapshot.tree_sha,
                finished_at=clock.now(),
                force_stopped=(outcome == "stopped"),
                before_commit=publish_refs,
            )


def drive_claimed_run(
    layout: RunsLayout,
    repo: RepoConfig | None,
    claim: store.RunClaim,
    *,
    sandbox: SandboxConfig | None = None,
    stopping: Callable[[], bool] | None = None,
    stop_lock: AbstractContextManager[bool] | None = None,
) -> None:
    """Build a claimed run's workspace, then drive its turn. Any error
    settles the run failed. A shutdown instead leaves the run as it is, for
    the daemon to settle with the recovery table."""
    runs = store.RunStore(layout)
    clock = MonotonicClock()
    run_dir_fd: int | None = None
    lock_fd: int | None = None
    try:
        # Stored values are parsed here, inside the handler, so a bad one
        # settles the run failed instead of ending the thread.
        clock = MonotonicClock(claim.created_at)
        abandon_if_stopping(stopping)
        store.check_worker(claim.worker)
        launcher.check_worker_launch(layout)
        if repo is None:
            raise RunError(
                "repo_not_allowed", "repository is not in the run daemon's config"
            )
        run_dir_fd = layout.open_run_dir(claim.run_id, create=True)
        run_dir = layout.run_dir(claim.run_id)
        src_git_dir, _ = worktree.resolve_source_repo(layout, repo.path, repo.base_ref)
        worktree.validate_base_tree(src_git_dir, claim.base_sha, layout)
        codex.ensure_codex_fixture_available()
        worktree.prepare_run_workspace(
            run_dir_fd, run_dir, src_git_dir, repo.base_ref, claim.base_sha, layout
        )
        # The handover comes first: a run marked ready always has a worktree
        # its own worker can write and the recovery walker can read (A3).
        layout.give_worker_dirs(run_dir_fd, run_dir)
        runs.mark_worktree_ready(claim.run_id)
        # No worker starts once the daemon is stopping: the run then has a
        # ready worktree and no worker, which the table settles interrupted.
        abandon_if_stopping(stopping)
        lock_fd = take_worker_lock(layout, run_dir_fd)
        drive_turn(
            layout,
            runs,
            run_dir_fd,
            run_id=claim.run_id,
            turn_id=claim.turn_id,
            turn_seq=claim.turn_seq,
            base_sha=claim.base_sha,
            prompt_digest=claim.prompt_digest,
            clock=clock,
            lock_fd=lock_fd,
            sandbox=sandbox,
            stopping=stopping,
            stop_lock=stop_lock,
        )
    except codex.WorkerAbandoned:
        # The daemon settles this run before it exits, so the row is left
        # exactly as it is and no event is appended here.
        pass
    except RunError as error:
        fail_run(runs, claim.run_id, claim.turn_id, error.code, clock)
    except BaseException:
        fail_run(runs, claim.run_id, claim.turn_id, "run_failed", clock)
        raise
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if run_dir_fd is not None:
            os.close(run_dir_fd)


def fail_run(
    runs: store.RunStore, run_id: str, turn_id: int, reason: str, clock: MonotonicClock
) -> None:
    """Settle an active run failed. A settled run keeps its committed row."""
    try:
        runs.fail_run(
            run_id=run_id,
            turn_id=turn_id,
            reason=reason,
            finished_at=clock.now(),
            snapshot_status="failed",
        )
    except (RunError, OSError):
        pass
