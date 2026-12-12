"""Local-root fixture run manager: the CLI side of a daemon-owned run."""

import hashlib
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

from romper.runs import (
    RepoConfig,
    RunError,
    check_idempotency_key,
    valid_run_id,
    valid_sha40,
)
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout, lock_is_held
from romper.runs.store import MessageKey, RunStore
from romper.runs.transitions import STEER_DELIVERY, Action, RunState
from romper.runs.worktree import resolve_source_repo

STOP_WAIT_TIMEOUT_SECONDS = 25.0
STOP_POLL_INTERVAL_SECONDS = 0.02
CREATE_WAIT_TIMEOUT_SECONDS = 120.0
# How long `steer` waits for the worker's answer to a steer.
STEER_WAIT_TIMEOUT_SECONDS = 15.0
STEER_POLL_SECONDS = 0.1
# How long `interrupt` waits for the turn it interrupted to settle.
INTERRUPT_WAIT_TIMEOUT_SECONDS = 60.0
CREATE_WAIT_POLL_SECONDS = 0.1
SETTLED_RUN_ERRORS = {"stopped": "run_stopped", "interrupted": "run_interrupted"}


def _request_digest(payload: dict[str, object]) -> str:
    """The one serialization every request digest uses: sorted keys, no
    padding, no escaping, SHA-256 over the UTF-8 bytes. Each payload carries
    its own version, so two kinds of request never share a digest."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _create_request_digest(
    *,
    repo: RepoConfig,
    agent: str,
    prompt: str,
    gui: bool = False,
) -> str:
    """What a `create` request asked for (version 2).

    A screen is part of the request, so one key cannot answer both a headless
    create and a GUI one: with `gui` left out of this the second request
    replays the first run and its screen is silently dropped. A field a
    request did not ask for is absent rather than false, so the digest of a
    headless request is the one version 2 has always had and a retry in
    flight still replays.
    """
    payload: dict[str, object] = {
        "version": 2,
        "repo": repo.slug,
        "repo_path": str(repo.path),
        "base_ref": repo.base_ref,
        "agent": agent,
        "prompt": prompt,
    }
    if gui:
        payload["gui"] = True
    return _request_digest(payload)


def _replay_key(
    *,
    action: str,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    actor: str,
) -> MessageKey | None:
    """The replay key a `message`, `resume` or `steer` carries (version 1),
    or None when the caller passed none. The action is part of the digest, so
    one key never names two of them, and the actor scopes the key, so one
    client's key is its own."""
    if idempotency_key is None:
        return None
    check_idempotency_key(idempotency_key)
    return MessageKey(
        actor=actor,
        key=idempotency_key,
        request_sha256=_request_digest(
            {
                "version": 1,
                "action": action,
                "run_id": run_id,
                "prompt": prompt,
            }
        ),
    )


@dataclass(frozen=True)
class Created:
    """The run a create asked for, and whether an identical earlier request of
    the same caller already asked for it. A replay created nothing, so a route
    answers 200 for one and 201 for a run this request created."""

    run: dict[str, object]
    replayed: bool


class LockState(Enum):
    ABSENT = "absent"
    HELD = "held"
    RELEASED = "released"


def _probe_lock(lock_fd: int) -> LockState:
    return LockState.HELD if lock_is_held(lock_fd) else LockState.RELEASED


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

    def _require_daemon(self) -> None:
        """Refuse unless a daemon serves this root and so owns what create
        stores (Q5)."""
        if self._inspect_daemon_lock() is not LockState.HELD:
            raise RunError(
                "daemon_unavailable",
                "no run daemon serves this local root; start "
                "'romper run daemon' for it first",
            )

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
        worker: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None,
        actor: str,
        gui: bool = False,
    ) -> Created:
        """Return the run this create owns: a new queued row, or the run an
        identical request this actor already claimed."""
        if idempotency_key is not None:
            check_idempotency_key(idempotency_key)

        clock = _MonotonicClock(audit_time)
        prompt_digest = digest_text(prompt)
        request_sha256 = (
            _create_request_digest(repo=repo, agent=agent, prompt=prompt, gui=gui)
            if idempotency_key is not None
            else None
        )
        if idempotency_key is not None and request_sha256 is not None:
            replayed_run = self.store.lookup_idempotency_claim(
                repo=repo.slug,
                idempotency_key=idempotency_key,
                request_sha256=request_sha256,
                actor=actor,
            )
            if replayed_run is not None:
                return Created(run=replayed_run, replayed=True)
        _, base_sha = resolve_source_repo(self.layout, repo.path, repo.base_ref)

        run_id = secrets.token_hex(8)
        reservation = self.store.create_run(
            run_id=run_id,
            repo=repo.slug,
            agent=agent,
            worktree=str(self.layout.run_dir(run_id) / WORKTREE),
            base_sha=base_sha,
            created_at=clock.now(),
            prompt_digest=prompt_digest,
            gui=gui,
            prompt=prompt,
            worker=worker,
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
            actor=actor,
            # The daemon may have stopped since the first probe, so probe again
            # inside the write. A stop after this probe leaves the row queued.
            before_commit=self._require_daemon,
        )
        # The run as this create committed or replayed it, never a later read:
        # the daemon may already have moved it on.
        run = (
            reservation.created_run if reservation.claimed else reservation.replayed_run
        )
        if run is None:
            raise RunError("store_unavailable", "run reservation returned no run")
        return Created(run=run, replayed=not reservation.claimed)

    def create(
        self,
        *,
        repo: RepoConfig,
        agent: str,
        worker: str,
        prompt: str,
        audit_time: str,
        idempotency_key: str | None,
        wait: bool,
        actor: str,
        gui: bool = False,
    ) -> Created:
        """Queue the run for the daemon that serves this root. With no daemon
        there is no owner, so the run is refused and nothing is stored."""
        self._require_daemon()
        created = self._reserve_run(
            repo=repo,
            agent=agent,
            worker=worker,
            prompt=prompt,
            audit_time=audit_time,
            idempotency_key=idempotency_key,
            actor=actor,
            gui=gui,
        )
        if wait:
            return Created(
                run=self._wait_for_settle(str(created.run["run_id"])),
                replayed=created.replayed,
            )
        return created

    def queue_turn(
        self,
        *,
        action: Action,
        run_id: str,
        prompt: str,
        audit_time: str,
        wait: bool,
        actor: str,
        idempotency_key: str | None = None,
        check_state: Callable[[RunState], None] | None = None,
    ) -> dict[str, object]:
        """Queue one more turn of a run for the daemon that serves this root.
        With no daemon nothing would ever claim the turn, so it is refused and
        nothing is stored.

        `check_state` is asked about the run the write transaction read, before
        that transaction writes anything.
        """
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        if self._inspect_daemon_lock() is not LockState.HELD:
            raise RunError(
                "daemon_unavailable",
                "no run daemon serves this local root; start "
                "'romper run daemon' for it first",
            )
        queued = self.store.queue_turn(
            run_id=run_id,
            action=action,
            prompt=prompt,
            prompt_digest=digest_text(prompt),
            created_at=_MonotonicClock(audit_time).now(),
            replay=_replay_key(
                action=action.value,
                run_id=run_id,
                prompt=prompt,
                idempotency_key=idempotency_key,
                actor=actor,
            ),
            check_state=check_state,
        )
        if wait:
            return self._wait_for_settle(run_id)
        return queued

    def steer(
        self,
        *,
        run_id: str,
        prompt: str,
        audit_time: str,
        wait: bool,
        actor: str,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Store a steer of the running turn.

        With `wait` only a delivered steer is a result, which is what the
        command line reports; a replayed steer waits the same way and ends by
        the state its own steer reached. Without it the answer is the steer
        this transaction committed, so a remote caller learns the rest from
        the run's events instead of holding a request open.

        With no daemon nothing would ever send the steer, so it is refused and
        nothing is stored.
        """
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        if self._inspect_daemon_lock() is not LockState.HELD:
            raise RunError(
                "daemon_unavailable",
                "no run daemon serves this local root; start "
                "'romper run daemon' for it first",
            )
        stored = self.store.request_steer(
            run_id=run_id,
            prompt=prompt,
            prompt_digest=digest_text(prompt),
            created_at=_MonotonicClock(audit_time).now(),
            replay=_replay_key(
                action=STEER_DELIVERY,
                run_id=run_id,
                prompt=prompt,
                idempotency_key=idempotency_key,
                actor=actor,
            ),
        )
        if not wait:
            return stored
        seq = int(stored["steer"]["seq"])  # type: ignore[index]
        deadline = time.monotonic() + STEER_WAIT_TIMEOUT_SECONDS
        while True:
            # Probe before the read: a daemon that answers and then exits is
            # not reported lost.
            daemon = self._inspect_daemon_lock()
            steer = self.store.read_steer(run_id, seq)
            if steer["state"] == "delivered":
                return {"run_id": run_id, "steer": steer}
            if steer["state"] == "rejected":
                raise RunError(
                    "steer_rejected",
                    f"steer {seq} of run {run_id} was rejected: {steer['reason']}",
                    run_id=run_id,
                    run={"steer": steer},
                )
            if daemon is not LockState.HELD:
                raise RunError(
                    "daemon_unavailable",
                    f"the run daemon stopped before steer {seq} was answered",
                    run_id=run_id,
                    run={"steer": steer},
                )
            if time.monotonic() >= deadline:
                raise RunError(
                    "wait_timeout",
                    f"steer {seq} of run {run_id} is still {steer['state']}",
                    run_id=run_id,
                    run={"steer": steer},
                )
            time.sleep(STEER_POLL_SECONDS)

    def interrupt(
        self, run_id: str, *, audit_time: str, wait: bool
    ) -> dict[str, object]:
        """Ask the active turn to end.

        With `wait` only a turn that settles interrupted is a result, and any
        other end is the code that outranked the interrupt. Without it the
        answer is the turn as this request left it, which is interrupting.
        With no daemon nothing would ever send it, so it is refused and
        nothing is stored.
        """
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        if self._inspect_daemon_lock() is not LockState.HELD:
            raise RunError(
                "daemon_unavailable",
                "no run daemon serves this local root; start "
                "'romper run daemon' for it first",
            )
        seq = self.store.request_interrupt(
            run_id=run_id, requested_at=_MonotonicClock(audit_time).now()
        )
        if not wait:
            return {"run_id": run_id, "turn": self.store.read_turn(run_id, seq)}
        deadline = time.monotonic() + INTERRUPT_WAIT_TIMEOUT_SECONDS
        while True:
            # Probe before the read: a daemon that settles the turn and then
            # exits is not reported lost.
            daemon = self._inspect_daemon_lock()
            turn = self.store.read_turn(run_id, seq)
            if turn["state"] == "interrupted":
                return {"run_id": run_id, "turn": turn}
            if turn["state"] in ("completed", "stopped", "failed"):
                raise RunError(
                    str(turn["reason"] or f"turn_{turn['state']}"),
                    f"turn {seq} of run {run_id} ended {turn['state']}",
                    run_id=run_id,
                    run={"turn": turn},
                )
            if daemon is not LockState.HELD:
                raise RunError(
                    "daemon_unavailable",
                    f"the run daemon stopped before turn {seq} settled",
                    run_id=run_id,
                    run={"turn": turn},
                )
            if time.monotonic() >= deadline:
                raise RunError(
                    "wait_timeout",
                    f"turn {seq} of run {run_id} is still {turn['state']}",
                    run_id=run_id,
                    run={"turn": turn},
                )
            time.sleep(STEER_POLL_SECONDS)

    def _wait_for_settle(self, run_id: str) -> dict[str, object]:
        """Poll a run until it settles. Only completed is a result (Q12)."""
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
                    run=run,
                )
            if state in SETTLED_RUN_ERRORS:
                raise RunError(
                    SETTLED_RUN_ERRORS[state],
                    f"run {run_id} is {state}",
                    run_id=run_id,
                    state=state,
                    run=run,
                )
            if daemon is not LockState.HELD:
                raise RunError(
                    "daemon_unavailable",
                    f"the run daemon stopped before run {run_id} settled",
                    run_id=run_id,
                    state=state,
                    run=run,
                )
            if time.monotonic() >= deadline:
                raise RunError(
                    "wait_timeout",
                    f"run {run_id} did not settle in time",
                    run_id=run_id,
                    state=state,
                    run=run,
                )
            time.sleep(CREATE_WAIT_POLL_SECONDS)

    def stop(self, run_id: str, *, wait: bool) -> dict[str, object]:
        """Ask the run to stop. With `wait` the answer is the settled run, as
        the command line reports it. Without it the answer is the run as this
        request left it: stopping, or already settled."""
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
        if not wait:
            return self.store.read_run_for_stop(run_id)[0]

        deadline = time.monotonic() + STOP_WAIT_TIMEOUT_SECONDS
        while True:
            # Probe before reading the row: the daemon settles or fails every
            # run it owns before it releases the lock, so this row read
            # already shows why the lock is free.
            try:
                daemon = self._inspect_daemon_lock()
            except OSError:
                raise RunError(
                    "run_failed",
                    "run daemon lock could not be verified",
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
            if daemon is not LockState.HELD:
                raise RunError(
                    "worker_unavailable",
                    f"the run daemon for {run_id} is unavailable",
                    run_id=run_id,
                    state=state,
                )
            if time.monotonic() >= deadline:
                raise RunError(
                    "stop_timeout",
                    f"timed out waiting for run {run_id} to stop",
                    run_id=run_id,
                    state=state,
                )
            time.sleep(STOP_POLL_INTERVAL_SECONDS)

    def show(self, run_id: str) -> dict[str, object]:
        if not valid_run_id(run_id):
            raise RunError("invalid_run_id", "run id is invalid")
        return self.store.show_run(run_id)
