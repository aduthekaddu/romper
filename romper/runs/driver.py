"""Drive one run: its workspace, the fixture turn, a trusted snapshot, the settle.

The run daemon drives every run through here. It reaches the fixture, the
snapshot and the settle through their modules, so a test can patch one
attribute for each.
"""

import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from romper.runs import (
    RepoConfig,
    RunError,
    SandboxConfig,
    codex,
    launcher,
    store,
    worktree,
)
from romper.runs.layout import HOME, WORKTREE, RunsLayout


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


def drive_turn(
    layout: RunsLayout,
    runs: store.RunStore,
    run_dir_fd: int,
    *,
    run_id: str,
    turn_id: int,
    base_sha: str,
    prompt_digest: dict[str, int | str],
    clock: MonotonicClock,
    lock_fd: int,
    sandbox: SandboxConfig | None = None,
    stopping: Callable[[], bool] | None = None,
) -> None:
    """Run the fixture turn, polling for stop, then snapshot and settle."""
    run_dir = layout.run_dir(run_id)
    session = codex.CodexFixtureSession.start(
        worktree=run_dir / WORKTREE,
        home_dir=run_dir / HOME,
        lock_fd=lock_fd,
        sandbox=sandbox,
    )
    try:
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
        session.close()

    snapshot = worktree.capture_snapshot(run_dir_fd, run_dir, base_sha, layout)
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
            base_sha=claim.base_sha,
            prompt_digest=claim.prompt_digest,
            clock=clock,
            lock_fd=lock_fd,
            sandbox=sandbox,
            stopping=stopping,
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
