"""Synchronous local-root fixture run manager."""

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    LocalRunsConfig,
    RunError,
    open_private_subdir,
    valid_idempotency_key,
    valid_run_id,
)
from romper.runs.audit import digest_text
from romper.runs.codex import run_codex_fixture
from romper.runs.store import STATE_DIR, RunStore
from romper.runs.worktree import (
    capture_snapshot,
    clear_snapshot_refs,
    prepare_run_workspace,
    publish_snapshot_refs,
    resolve_source_repo,
    validate_base_tree,
)

RUNS_SUBDIR = "runs"


def _create_request_digest(
    *,
    repo: str,
    repo_path: Path,
    agent: str,
    prompt: str,
) -> str:
    canonical = json.dumps(
        {
            "version": 1,
            "repo": repo,
            "repo_path": str(repo_path),
            "agent": agent,
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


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
    def __init__(self, root_fd: int, resolved_root: Path) -> None:
        self.root_fd = root_fd
        self.resolved_root = resolved_root
        self.store = RunStore(root_fd, resolved_root)

    def _create_run_dir(self, run_id: str) -> tuple[int, Path]:
        state_fd = open_private_subdir(self.root_fd, STATE_DIR, create=True)
        try:
            runs_fd = open_private_subdir(state_fd, RUNS_SUBDIR, create=True)
        finally:
            os.close(state_fd)
        try:
            run_dir_fd = open_private_subdir(
                runs_fd, run_id, create=True, exclusive=True
            )
        finally:
            os.close(runs_fd)
        return run_dir_fd, self.resolved_root / STATE_DIR / RUNS_SUBDIR / run_id

    def create_and_wait(
        self,
        *,
        settings: LocalRunsConfig,
        agent: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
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
                repo=settings.slug,
                repo_path=settings.repo_path,
                agent=agent,
                prompt=prompt,
            )
            if idempotency_key is not None
            else None
        )
        if idempotency_key is not None and request_sha256 is not None:
            replayed_run = self.store.lookup_idempotency_claim(
                repo=settings.slug,
                idempotency_key=idempotency_key,
                request_sha256=request_sha256,
            )
            if replayed_run is not None:
                return replayed_run
        src_git_dir, base_sha = resolve_source_repo(
            self.root_fd,
            self.resolved_root,
            settings.repo_path,
        )

        run_id = secrets.token_hex(8)
        run_dir = self.resolved_root / STATE_DIR / RUNS_SUBDIR / run_id
        expected_worktree = run_dir / "worktree"

        reservation = self.store.create_run(
            run_id=run_id,
            repo=settings.slug,
            agent=agent,
            worktree=str(expected_worktree),
            base_sha=base_sha,
            created_at=clock.now(),
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
        )
        if not reservation.claimed:
            if reservation.replayed_run is None:
                raise RunError(
                    "store_unavailable",
                    "idempotency replay did not return a persisted run",
                )
            return reservation.replayed_run
        if reservation.turn_id is None:
            raise RunError(
                "store_unavailable",
                "run reservation did not return an initial turn",
            )
        turn_id = reservation.turn_id

        run_dir_fd: int | None = None
        try:
            validate_base_tree(src_git_dir, base_sha, self.resolved_root)
            run_dir_fd, created_run_dir = self._create_run_dir(run_id)
            _, worktree, home_dir = prepare_run_workspace(
                run_dir_fd,
                created_run_dir,
                src_git_dir,
                base_sha,
                self.resolved_root,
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
                self.resolved_root,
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
                    self.resolved_root,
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
                            self.resolved_root,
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

    def show(self, run_id: str) -> dict[str, object]:
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        return self.store.show_run(run_id)
