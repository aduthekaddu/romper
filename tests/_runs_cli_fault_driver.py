"""Test-only child bootstrap for injecting one synthetic fault into the romper CLI."""

import argparse
import inspect
import json
import os
import runpy
import stat
import sys
from pathlib import Path

FIFO_FILENAME = "fixture-post-worker.fifo"
SYNTHETIC_STORE_ERROR_CODE = "store_unavailable"
SYNTHETIC_STORE_ERROR_MESSAGE = "synthetic storage error before settlement"
HOLD_TIMEOUT_SECONDS = 60.0
SHORT_FIXTURE_TIMEOUT_SECONDS = 2.0
# How often a held turn's egress check reads the plan, so a test waits for a
# poll rather than for the five seconds a host waits between them.
SHORT_EGRESS_WATCH_SECONDS = 0.1
SHORT_WALKER_IDLE_SECONDS = 2.0
# Long enough for a held thread to outlast the join, short enough to leave
# the rest of the shutdown budget for the settle.
SHORT_SHUTDOWN_JOIN_SECONDS = 1.0
# A whole shutdown budget short enough for a test to outwait, so a stop that
# holds its budget shows it by exiting rather than by making a test wait 60 s.
SHORT_SHUTDOWN_BUDGET_SECONDS = 5.0
# A budget a held settle outlasts within a test's own wait.
EXPIRING_SHUTDOWN_BUDGET_SECONDS = 1.0
# How long past that budget a held settle write may run before the process
# ends, short enough for a test to outwait.
SHORT_HARD_STOP_GRACE_SECONDS = 2.0
# How far out a test moves the event stream's backstop tick, so only the
# in-process wakeup can deliver a frame inside the test's own wait.
SLOW_SSE_TICK_SECONDS = 30.0
# A turn's stdout byte bound, scaled so a test crosses it in a second.
SCALED_TURN_OUTPUT_BYTES = 1024 * 1024
# A turn's stored-event cap, scaled so a test crosses it without paying for
# thousands of store writes.
SCALED_TURN_EVENT_CAP = 200
# The grace an interrupt allows while a write deadline is held, long enough
# that the grace ends no turn a test is holding and the held deadline decides.
HELD_CANCEL_GRACE_SECONDS = 120.0
GROUP_WRITE_HOOKS = {
    "group_write_after_resolve": "resolve_source_repo",
    "group_write_after_tree_check": "validate_base_tree",
}


def _append_observer_line(observer_path: Path, payload: dict[str, object]) -> None:
    """Append one JSON line and sync it, so a later SIGKILL keeps the record."""
    with observer_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _install_settle_store_error(observer_path: Path) -> None:
    """Fail the first settle of a run, as a storage error would."""
    from romper.runs import RunError
    from romper.runs.store import RunStore

    original_settle = RunStore.settle_background_run
    signature = inspect.signature(original_settle)
    calls = 0

    def wrapped_settle(self: object, *args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        _append_observer_line(
            observer_path,
            {
                "fault": "settle_store_error",
                "calls": calls,
                "run_id": bound.arguments.get("run_id"),
                "turn_id": bound.arguments.get("turn_id"),
                "revision_sha": bound.arguments.get("revision_sha"),
                "tree_sha": bound.arguments.get("tree_sha"),
                "finished_at": bound.arguments.get("finished_at"),
            },
        )
        if calls == 1:
            raise RunError(
                SYNTHETIC_STORE_ERROR_CODE,
                SYNTHETIC_STORE_ERROR_MESSAGE,
            )
        return original_settle(self, *args, **kwargs)

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]


def _install_settle_then_raise(observer_path: Path) -> None:
    from romper.runs import RunError, driver
    from romper.runs.store import RunStore

    original_settle = RunStore.settle_background_run
    original_drive = driver.drive_claimed_run

    def wrapped_settle(self: object, *args: object, **kwargs: object) -> object:
        settled = original_settle(self, *args, **kwargs)
        _append_observer_line(
            observer_path,
            {"fault": "settle_then_raise", "run": settled},
        )
        raise RunError(SYNTHETIC_STORE_ERROR_CODE, "synthetic error after settle")

    def wrapped_drive(*args: object, **kwargs: object) -> None:
        # Written after the run thread's error handlers have finished.
        claim = args[2]
        try:
            original_drive(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            _append_observer_line(
                observer_path,
                {"fault": "run_thread_done", "run_id": claim.run_id},  # type: ignore[attr-defined]
            )

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]
    driver.drive_claimed_run = wrapped_drive


def _install_plan_changes_mid_turn(observer_path: Path, changed: Path) -> None:
    """Make this host's rules stop enforcing the plan it has, while a worker
    runs.

    A local root has no rules of its own to change, so the change is made
    where a host's own check makes it: `EgressWatch.check` answers as it did
    until the target file appears, and refuses from then on, which is what a
    provider's route change looks like to the daemon. The interval between
    checks drops to a tenth of a second, so a test waits for a poll rather
    than for the five seconds a host waits.
    """
    from romper.runs import RunError, egress

    original = egress.EgressWatch.check
    egress.WATCH_INTERVAL_SECONDS = SHORT_EGRESS_WATCH_SECONDS
    answered: list[bool] = []

    def wrapped_check(self: object) -> object:
        stale = changed.exists()
        if not answered or answered[-1] != stale:
            answered.append(stale)
            _append_observer_line(
                observer_path, {"fault": "plan_changes_mid_turn", "stale": stale}
            )
        if stale:
            raise RunError(
                "egress_stale", "synthetic plan change while a worker was running"
            )
        return original(self)

    egress.EgressWatch.check = wrapped_check  # type: ignore[method-assign]


def _install_sigterm_after_settle(observer_path: Path) -> None:
    """Stop the daemon between a run's settle commit and the run thread's
    cleanup, so the cleanup must decide from the committed row (#51)."""
    import signal

    from romper.runs import RunError
    from romper.runs.store import RunStore

    original_settle = RunStore.settle_background_run

    def wrapped_settle(self: object, *args: object, **kwargs: object) -> object:
        original_settle(self, *args, **kwargs)
        _append_observer_line(
            observer_path,
            {"fault": "sigterm_after_settle", "run_id": kwargs.get("run_id")},
        )
        os.kill(os.getpid(), signal.SIGTERM)
        raise RunError(SYNTHETIC_STORE_ERROR_CODE, "synthetic error after the settle")

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]


def _install_walker_dies_mid_stream(observer_path: Path) -> None:
    """Run a stand-in for the snapshot walker that streams one entry and then
    kills itself, the way a walker that dies under the parent would."""
    import subprocess

    from romper.runs import worktree as worktree_mod

    stub = (
        "import os,signal,sys;"
        'sys.stdout.buffer.write(b\'{"mode":"100644","path":"README.md",'
        '"size":5}\\n\');'
        "sys.stdout.buffer.write(b'stub\\n');"
        "sys.stdout.buffer.flush();"
        "os.kill(os.getpid(), signal.SIGKILL)"
    )

    def wrapped_start(*args: object, **kwargs: object) -> object:
        _append_observer_line(observer_path, {"fault": "walker_dies_mid_stream"})
        return subprocess.Popen(
            [sys.executable, "-I", "-c", stub],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    worktree_mod._start_snapshot_walker = wrapped_start


def _install_walker_stalls(observer_path: Path) -> None:
    """Shorten the reader's wait for the walker's next bytes and replace the
    walker with one that sends none, the way a walk that cannot finish looks
    from the reader's side."""
    import subprocess

    from romper.runs import worktree as worktree_mod

    worktree_mod.WALKER_IDLE_TIMEOUT_SECONDS = SHORT_WALKER_IDLE_SECONDS

    def wrapped_start(*args: object, **kwargs: object) -> object:
        _append_observer_line(observer_path, {"fault": "walker_stalls"})
        return subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    worktree_mod._start_snapshot_walker = wrapped_start


def _install_walker_sends_file(observer_path: Path, stream: Path) -> None:
    """Replace the snapshot walker with one that writes, byte for byte, a
    stream the test wrote, and exits 0."""
    import subprocess

    from romper.runs import worktree as worktree_mod

    def wrapped_start(*args: object, **kwargs: object) -> object:
        _append_observer_line(observer_path, {"fault": "walker_sends_file"})
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys;sys.stdout.buffer.write(open(sys.argv[1],'rb').read())",
                str(stream),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    worktree_mod._start_snapshot_walker = wrapped_start


def _install_record_claims(observer_path: Path, release: Path | None) -> None:
    """Record each claim. With release, hold each claim until that file exists."""
    import time

    from romper.runs.store import RunStore

    original_claim = RunStore.claim_run

    def wrapped_claim(self: object, run_id: str) -> object:
        if release is not None:
            _append_observer_line(
                observer_path, {"fault": "hold_claims", "run_id": run_id}
            )
            deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        claim = original_claim(self, run_id)
        _append_observer_line(
            observer_path,
            {"fault": "record_claims", "run_id": run_id, "claimed": claim is not None},
        )
        return claim

    RunStore.claim_run = wrapped_claim  # type: ignore[attr-defined]


def _install_hold_after_claim(observer_path: Path, release: Path) -> None:
    """Hold each claimed run in starting until the release file exists."""
    import time

    from romper.runs.store import RunStore

    original_claim = RunStore.claim_run

    def wrapped_claim(self: object, run_id: str) -> object:
        claim = original_claim(self, run_id)
        if claim is None:
            return None
        _append_observer_line(
            observer_path, {"fault": "hold_after_claim", "run_id": run_id}
        )
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return claim

    RunStore.claim_run = wrapped_claim  # type: ignore[method-assign]


def _install_append_event_error(observer_path: Path) -> None:
    """Break the first event the run thread appends, with an error the thread
    has no handler for, and record the worker that was running at the time.

    The run reaches the thread's last resort this way, which is the rule the
    deleted per-run owner test held: an unexpected error fails the run and
    kills its worker. The worker's own pid is recorded because the fault can
    fire before the fixture has written anything about itself.
    """
    from romper.runs.adapters import codex
    from romper.runs.store import RunStore

    original_start = codex.CodexSession.start
    original_append = RunStore.append_event
    calls = 0

    def wrapped_start(*args: object, **kwargs: object) -> object:
        session = original_start(*args, **kwargs)
        _append_observer_line(
            observer_path,
            {"fault": "append_event_error", "worker_pid": session.proc.pid},
        )
        return session

    def wrapped_append(self: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls > 1:
            return original_append(self, **kwargs)  # type: ignore[arg-type]
        _append_observer_line(
            observer_path,
            {
                "fault": "append_event_error",
                "run_id": kwargs.get("run_id"),
                "event_type": kwargs.get("event_type"),
            },
        )
        raise RuntimeError("synthetic unexpected error appending an event")

    codex.CodexSession.start = wrapped_start
    RunStore.append_event = wrapped_append  # type: ignore[method-assign]


def _install_publish_then_raise(observer_path: Path) -> None:
    """Publish the snapshot refs, then fail before the settle commits."""
    from romper.runs import RunError
    from romper.runs import worktree as worktree_mod

    original_publish = worktree_mod.publish_snapshot_refs

    def wrapped_publish(*args: object, **kwargs: object) -> None:
        original_publish(*args, **kwargs)
        _append_observer_line(observer_path, {"fault": "publish_then_raise"})
        raise RunError(SYNTHETIC_STORE_ERROR_CODE, "synthetic error after the publish")

    worktree_mod.publish_snapshot_refs = wrapped_publish


def _install_sigkill_after_publish(observer_path: Path) -> None:
    """Publish the snapshot refs, then kill this process, as a crash between
    a publish and the settle's commit does."""
    import signal

    from romper.runs import worktree as worktree_mod

    original_publish = worktree_mod.publish_snapshot_refs

    def wrapped_publish(*args: object, **kwargs: object) -> None:
        original_publish(*args, **kwargs)
        _append_observer_line(observer_path, {"fault": "sigkill_after_publish"})
        os.kill(os.getpid(), signal.SIGKILL)

    worktree_mod.publish_snapshot_refs = wrapped_publish


def _install_clear_refs_fails(observer_path: Path) -> None:
    """Refuse every clear of the refs an unsettled snapshot left, the way git
    refuses a ref deletion it cannot take the lock for."""
    from romper.runs import RunError
    from romper.runs import worktree as worktree_mod

    original_clear = worktree_mod.clear_snapshot_refs

    def wrapped_clear(
        run_dir_fd: object,
        run_dir: object,
        revision_sha: object,
        layout: object,
        **kwargs: object,
    ) -> None:
        if revision_sha is not None:
            original_clear(run_dir_fd, run_dir, revision_sha, layout, **kwargs)  # type: ignore[arg-type]
            return
        _append_observer_line(observer_path, {"fault": "clear_refs_fails"})
        raise RunError("git_failed", "could not clear unsettled snapshot references")

    worktree_mod.clear_snapshot_refs = wrapped_clear


def _install_hold_after_recovery_audit(observer_path: Path, release: Path) -> None:
    """Hold the first settle of a recovery right after its audit record is
    written, until the release file exists.

    This is the one moment a stop can commit between what a settle recorded
    and what it writes, so a settle that records before it has the row leaves
    a record of an outcome the row never takes.
    """
    import time

    from romper.runs.audit import RunsAudit

    original_record = RunsAudit.record_recovery
    held = False

    def wrapped_record(self: object, **kwargs: object) -> object:
        nonlocal held
        timestamp = original_record(self, **kwargs)  # type: ignore[arg-type]
        if not held:
            held = True
            _append_observer_line(
                observer_path,
                {
                    "fault": "hold_after_recovery_audit",
                    "outcome": kwargs.get("outcome"),
                    "run_id": kwargs.get("run_id"),
                },
            )
            deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        return timestamp

    RunsAudit.record_recovery = wrapped_record  # type: ignore[method-assign]


def _install_expire_after_recovery_audit(observer_path: Path, release: Path) -> None:
    """Hold the first settle of a recovery right after its audit record is
    written, until the release file exists, with a shutdown budget short
    enough to run out while it is held once a stop arrives."""
    from romper.runs import daemon

    daemon.SHUTDOWN_BUDGET_SECONDS = EXPIRING_SHUTDOWN_BUDGET_SECONDS
    _install_hold_after_recovery_audit(observer_path, release)


def _install_hold_audit_past_hard_stop(observer_path: Path, release: Path) -> None:
    """Hold the first settle of a recovery right after its audit record is
    written, until the release file exists, with a budget and a hard stop
    short enough that a stop outlasts both while it is held."""
    from romper.runs import daemon

    daemon.SHUTDOWN_BUDGET_SECONDS = EXPIRING_SHUTDOWN_BUDGET_SECONDS
    daemon.HARD_STOP_GRACE_SECONDS = SHORT_HARD_STOP_GRACE_SECONDS
    _install_hold_after_recovery_audit(observer_path, release)


def _install_hold_capture_past_budget(observer_path: Path) -> None:
    """Hold every worktree capture for longer than the whole shutdown budget,
    which this gate shortens, so a stop that waits for one capture cannot
    finish inside it."""
    import time

    from romper.runs import daemon
    from romper.runs import worktree as worktree_mod

    original_capture = worktree_mod.capture_snapshot
    daemon.SHUTDOWN_BUDGET_SECONDS = SHORT_SHUTDOWN_BUDGET_SECONDS
    calls = 0

    def wrapped_capture(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        _append_observer_line(
            observer_path, {"fault": "hold_capture_past_budget", "calls": calls}
        )
        time.sleep(HOLD_TIMEOUT_SECONDS)
        return original_capture(*args, **kwargs)

    worktree_mod.capture_snapshot = wrapped_capture


def _install_hold_each_capture(observer_path: Path, release: Path) -> None:
    """Hold every worktree capture, the n-th until `<release>.n` exists, and
    shorten the shutdown's join so a held run thread outlasts it."""
    import time

    from romper.runs import daemon
    from romper.runs import worktree as worktree_mod

    original_capture = worktree_mod.capture_snapshot
    daemon.SHUTDOWN_JOIN_SECONDS = SHORT_SHUTDOWN_JOIN_SECONDS
    calls = 0

    def wrapped_capture(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        gate = release.with_name(f"{release.name}.{calls}")
        _append_observer_line(
            observer_path, {"fault": "hold_each_capture", "calls": calls}
        )
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return original_capture(*args, **kwargs)

    worktree_mod.capture_snapshot = wrapped_capture


def _install_hold_capture_until_stop(observer_path: Path) -> None:
    """Hold every worktree capture this daemon starts before it reports
    STOPPING=1, until it reports it. A run whose turn has finished is then in
    its final capture when the stop arrives.

    The report then waits until that run has committed its turn or left it to
    the stop. A daemon that reports STOPPING=1 before it sets its stop flag
    lets the turn commit inside that gap, after the stop was observable."""
    import threading

    from romper.runs import daemon, driver
    from romper.runs import worktree as worktree_mod
    from romper.runs.store import RunStore

    original_capture = worktree_mod.capture_snapshot
    original_notify = daemon._notify
    original_abandon = driver.abandon_if_stopping
    original_settle = RunStore.settle_background_run
    reported = threading.Event()
    decided = threading.Event()

    def wrapped_notify(message: str) -> None:
        original_notify(message)
        if message == "STOPPING=1" and not reported.is_set():
            reported.set()
            decided.wait(HOLD_TIMEOUT_SECONDS)

    def wrapped_capture(*args: object, **kwargs: object) -> object:
        if not reported.is_set():
            _append_observer_line(observer_path, {"fault": "hold_capture_until_stop"})
            reported.wait(HOLD_TIMEOUT_SECONDS)
        return original_capture(*args, **kwargs)

    def wrapped_abandon(*args: object, **kwargs: object) -> None:
        try:
            original_abandon(*args, **kwargs)  # type: ignore[arg-type]
        except BaseException:
            if reported.is_set():
                decided.set()
            raise

    def wrapped_settle(self: object, *args: object, **kwargs: object) -> object:
        try:
            return original_settle(self, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            if reported.is_set():
                decided.set()

    daemon._notify = wrapped_notify  # type: ignore[assignment]
    driver.abandon_if_stopping = wrapped_abandon  # type: ignore[assignment]
    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]
    worktree_mod.capture_snapshot = wrapped_capture


def _install_hold_capture_and_exit(observer_path: Path, release: Path) -> None:
    """Hold a run thread inside its capture, and hold this process after the
    serve loop returns, until `<release>.exit` exists.

    The capture gate (`<release>.capture`) is never opened here, so the thread
    can still write to its run for as long as the process lives, and the
    shortened join leaves it alive through the shutdown. The second hold keeps
    the process at the one moment the serve loop has finished and a thread of
    it has not, which is the moment another daemon must not be able to take
    the root.
    """
    import time

    from romper.runs import daemon
    from romper.runs import worktree as worktree_mod

    daemon.SHUTDOWN_JOIN_SECONDS = SHORT_SHUTDOWN_JOIN_SECONDS
    original_capture = worktree_mod.capture_snapshot
    original_serve = daemon.serve
    capture_gate = release.with_name(f"{release.name}.capture")
    exit_gate = release.with_name(f"{release.name}.exit")

    def hold(gate: Path) -> None:
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.02)

    def wrapped_capture(*args: object, **kwargs: object) -> object:
        _append_observer_line(
            observer_path, {"fault": "hold_capture_and_exit", "step": "capture"}
        )
        hold(capture_gate)
        return original_capture(*args, **kwargs)

    def wrapped_serve(*args: object, **kwargs: object) -> object:
        code = original_serve(*args, **kwargs)
        _append_observer_line(
            observer_path,
            {"fault": "hold_capture_and_exit", "step": "served", "code": code},
        )
        hold(exit_gate)
        return code

    worktree_mod.capture_snapshot = wrapped_capture
    daemon.serve = wrapped_serve


def _install_settle_and_fail_error(observer_path: Path) -> None:
    """Fail a run's own settle and the failure write that follows it, so its
    thread ends with the run still active."""
    from romper.runs import RunError
    from romper.runs.store import RunStore

    original_settle = RunStore.settle_background_run
    original_fail = RunStore.fail_run
    settles = 0
    failures = 0

    def wrapped_settle(self: object, *args: object, **kwargs: object) -> object:
        nonlocal settles
        settles += 1
        _append_observer_line(
            observer_path, {"fault": "settle_and_fail_error", "settles": settles}
        )
        if settles == 1:
            raise RunError(SYNTHETIC_STORE_ERROR_CODE, SYNTHETIC_STORE_ERROR_MESSAGE)
        return original_settle(self, *args, **kwargs)

    def wrapped_fail(self: object, *args: object, **kwargs: object) -> object:
        nonlocal failures
        failures += 1
        _append_observer_line(
            observer_path, {"fault": "settle_and_fail_error", "failures": failures}
        )
        if failures == 1:
            raise RunError(SYNTHETIC_STORE_ERROR_CODE, "synthetic error failing a run")
        return original_fail(self, *args, **kwargs)

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]
    RunStore.fail_run = wrapped_fail  # type: ignore[method-assign]


def _install_short_fixture_timeout(observer_path: Path) -> None:
    """Shorten the run thread's fixture timeout, so a held turn reaches it."""
    from romper.runs.adapters import codex

    codex.BACKGROUND_FIXTURE_TIMEOUT_SECONDS = SHORT_FIXTURE_TIMEOUT_SECONDS
    _append_observer_line(
        observer_path,
        {
            "fault": "short_fixture_timeout",
            "timeout": codex.BACKGROUND_FIXTURE_TIMEOUT_SECONDS,
        },
    )


def _install_ignore_stop(observer_path: Path) -> None:
    """Hide every stop request from the run thread, so the row stays stopping
    with the worker still held."""
    from romper.runs.store import RunStore
    from romper.runs.transitions import Control

    original_read_control = RunStore.read_control

    def wrapped_is_stop_requested(self: object, run_id: str) -> bool:
        _append_observer_line(observer_path, {"fault": "ignore_stop", "run_id": run_id})
        return False

    def wrapped_read_control(self: RunStore, run_id: str) -> tuple[Control, int | None]:
        control, steer_seq = original_read_control(self, run_id)
        return (Control.RUN if control is Control.STOP else control), steer_seq

    RunStore.is_stop_requested = wrapped_is_stop_requested  # type: ignore[method-assign]
    RunStore.read_control = wrapped_read_control  # type: ignore[method-assign]


def _install_control_read_error_after_interrupt(observer_path: Path) -> None:
    from romper.runs import RunError
    from romper.runs.store import RunStore
    from romper.runs.transitions import Control

    original = RunStore.read_control
    reads_after_interrupt: int | None = None
    fault = "control_read_error_after_interrupt"

    def wrapped(self: RunStore, run_id: str) -> tuple[Control, int | None]:
        nonlocal reads_after_interrupt
        if reads_after_interrupt is not None:
            reads_after_interrupt += 1
            if reads_after_interrupt == 1:
                _append_observer_line(observer_path, {"fault": fault, "failed": True})
                raise RunError(
                    SYNTHETIC_STORE_ERROR_CODE, "synthetic control read error"
                )
        control, steer_seq = original(self, run_id)
        if reads_after_interrupt == 2:
            _append_observer_line(observer_path, {"fault": fault, "retried": True})
        if reads_after_interrupt is None and control is Control.INTERRUPT:
            reads_after_interrupt = 0
        return control, steer_seq

    RunStore.read_control = wrapped  # type: ignore[method-assign]


def _install_hold_in_write_tx(observer_path: Path, release: Path) -> None:
    """Hold the first write transaction open after it has written, until the
    release file exists."""
    import time

    from romper.runs import store

    original_insert = store._insert_event
    held = False

    def wrapped_insert(conn: object, **kwargs: object) -> object:
        nonlocal held
        seq = original_insert(conn, **kwargs)  # type: ignore[arg-type]
        if not held:
            held = True
            _append_observer_line(
                observer_path,
                {
                    "fault": "hold_in_write_tx",
                    "run_id": kwargs.get("run_id"),
                    "event_type": kwargs.get("event_type"),
                },
            )
            deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        return seq

    store._insert_event = wrapped_insert


def _install_readonly_recovery(observer_path: Path) -> None:
    """Fail the first read-only open the way SQLite reports a WAL index only a
    writer can rebuild (#45)."""
    import sqlite3

    from romper.runs import store

    original_open = store._open_read_tx
    original_recover = store._recover_wal
    calls = 0

    def wrapped_open(database: Path, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        _append_observer_line(
            observer_path, {"fault": "readonly_recovery", "open_calls": calls}
        )
        if calls == 1:
            error = sqlite3.OperationalError("attempt to write a readonly database")
            error.sqlite_errorname = "SQLITE_READONLY_RECOVERY"
            raise error
        return original_open(database, **kwargs)

    def wrapped_recover(database: Path, **kwargs: object) -> None:
        _append_observer_line(
            observer_path, {"fault": "readonly_recovery", "recovered": True}
        )
        original_recover(database, **kwargs)

    store._open_read_tx = wrapped_open
    store._recover_wal = wrapped_recover


def _install_settle_before_create_returns(observer_path: Path) -> None:
    """Hold create after its run row commits until the run settles."""
    import time

    from romper.runs.store import ACTIVE_RUN_STATES, RunStore

    original_create = RunStore.create_run

    def wrapped_create(self: RunStore, *args: object, **kwargs: object) -> object:
        result = original_create(self, *args, **kwargs)
        run_id = str(kwargs["run_id"])
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while True:
            state = self.show_run(run_id)["state"]
            if state not in ACTIVE_RUN_STATES or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        _append_observer_line(
            observer_path,
            {"fault": "settle_before_create_returns", "run_id": run_id, "state": state},
        )
        return result

    RunStore.create_run = wrapped_create  # type: ignore[method-assign]


def _install_hold_before_reservation(observer_path: Path, release: Path) -> None:
    """Hold create after its daemon probe passed and before it reserves the
    run, until the release file exists."""
    import time

    from romper.runs.manager import LocalRunManager

    original_reserve = LocalRunManager._reserve_run

    def wrapped_reserve(self: object, **kwargs: object) -> object:
        _append_observer_line(observer_path, {"fault": "hold_before_reservation"})
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return original_reserve(self, **kwargs)  # type: ignore[arg-type]

    LocalRunManager._reserve_run = wrapped_reserve  # type: ignore[method-assign]


def _install_hold_after_reprobe(observer_path: Path, release: Path) -> None:
    """Hold create after the probe it makes inside the write that reserves the
    run, and before that write commits, until the release file exists."""
    import time

    from romper.runs.manager import LocalRunManager

    original_require = LocalRunManager._require_daemon
    calls = 0

    def wrapped_require(self: object) -> None:
        nonlocal calls
        calls += 1
        original_require(self)  # type: ignore[arg-type]
        if calls == 2:
            _append_observer_line(observer_path, {"fault": "hold_after_reprobe"})
            deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.02)

    LocalRunManager._require_daemon = wrapped_require  # type: ignore[method-assign]


def _install_thread_start_fails(observer_path: Path) -> None:
    """Make the daemon's first run thread fail to start, as when the process
    is out of threads."""
    import threading

    from romper.runs import daemon

    failed = False
    # The daemon's own threads, each named, are not the run thread this fault
    # is about: without the first the daemon reports no readiness at all, and
    # the second carries the deliveries.
    spared = {daemon.HTTP_THREAD_NAME, daemon.WEBHOOK_THREAD_NAME}

    class FailOnceThread(threading.Thread):
        def start(self) -> None:
            nonlocal failed
            if self.name in spared or failed:
                super().start()
                return
            failed = True
            _append_observer_line(observer_path, {"fault": "thread_start_fails"})
            raise RuntimeError("can't start new thread")

    class Threading:
        """The threading module the daemon uses, with one class replaced.
        Everything else is the real module's, so a later use of it here needs
        no change to this fault."""

        Thread = FailOnceThread

        def __getattr__(self, name: str) -> object:
            return getattr(threading, name)

    daemon.threading = Threading()  # type: ignore[assignment]


def _install_http_thread_dies(observer_path: Path) -> None:
    """Let the daemon report readiness, then end the run service's own thread.

    Nothing of the run service answers afterwards, which is the state the
    daemon must not keep serving in.
    """
    from romper.runs import daemon

    original = daemon.HttpService.start

    def wrapped(self: daemon.HttpService) -> None:
        original(self)
        _append_observer_line(observer_path, {"fault": "http_thread_dies"})
        assert self._server is not None
        self._server.should_exit = True

    daemon.HttpService.start = wrapped  # type: ignore[method-assign]


def _install_schema_race(observer_path: Path, local_root: Path) -> None:
    """Right after this process first reads user_version, let a second writer
    create the schema and commit before this process runs its next statement."""
    import sqlite3

    from romper.runs.layout import RunsLayout
    from romper.runs.store import RunStore

    original_connect = sqlite3.connect
    phase = "waiting"

    class RacingConnection(sqlite3.Connection):
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            nonlocal phase
            if phase == "armed":
                phase = "fired"
                layout = RunsLayout.local(local_root)
                RunStore(layout).prepare_store()
                other = original_connect(
                    f"{layout.database.as_uri()}?mode=ro", uri=True
                )
                try:
                    version = other.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    other.close()
                _append_observer_line(
                    observer_path,
                    {"fault": "schema_race", "committed_version": version},
                )
            cursor = super().execute(sql, *args)
            if phase == "waiting" and "user_version" in sql:
                phase = "armed"
            return cursor

    def racing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        return original_connect(*args, factory=RacingConnection, **kwargs)  # type: ignore[arg-type]

    sqlite3.connect = racing_connect  # type: ignore[assignment]


def _install_capture_create_fifo(observer_path: Path) -> None:
    from romper.runs import worktree as worktree_mod

    original_capture = worktree_mod.capture_snapshot
    signature = inspect.signature(original_capture)
    calls = 0

    def wrapped_capture(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        run_dir = Path(bound.arguments["run_dir"])
        worktree_dir = run_dir / "worktree"
        if not worktree_dir.is_dir() or worktree_dir.is_symlink():
            raise RuntimeError(f"expected private worktree directory at {worktree_dir}")
        fifo_path = worktree_dir / FIFO_FILENAME
        readme_exists = (worktree_dir / "README.md").is_file()
        fixture_output_exists = (worktree_dir / "fixture-output.txt").is_file()
        if calls == 1:
            os.mkfifo(fifo_path, 0o600)
        fifo_info = fifo_path.lstat()
        _append_observer_line(
            observer_path,
            {
                "fault": "capture_create_fifo",
                "calls": calls,
                "run_dir": str(run_dir),
                "worktree": str(worktree_dir),
                "fifo_path": str(fifo_path),
                "fifo_is_fifo": stat.S_ISFIFO(fifo_info.st_mode),
                "readme_exists_before_capture": readme_exists,
                "fixture_output_exists_before_capture": fixture_output_exists,
            },
        )
        return original_capture(*args, **kwargs)

    worktree_mod.capture_snapshot = wrapped_capture
    manager_mod = sys.modules.get("romper.runs.manager")
    if manager_mod is not None and hasattr(manager_mod, "capture_snapshot"):
        manager_mod.capture_snapshot = wrapped_capture


def _install_group_write_after(observer_path: Path, fault: str, target: Path) -> None:
    from romper.runs import worktree as worktree_mod

    hook = GROUP_WRITE_HOOKS[fault]
    original = getattr(worktree_mod, hook)
    fired = False

    def wrapped(*args: object, **kwargs: object) -> object:
        nonlocal fired
        result = original(*args, **kwargs)
        if not fired:
            fired = True
            target.chmod(stat.S_IMODE(target.lstat().st_mode) | stat.S_IWGRP)
            _append_observer_line(
                observer_path,
                {
                    "fault": fault,
                    "target": str(target),
                    "target_mode": stat.S_IMODE(target.lstat().st_mode),
                },
            )
        return result

    setattr(worktree_mod, hook, wrapped)
    manager_mod = sys.modules.get("romper.runs.manager")
    if manager_mod is not None and hasattr(manager_mod, hook):
        setattr(manager_mod, hook, wrapped)


def _install_kill_in_migration(observer_path: Path) -> None:
    """SIGKILL the daemon inside the schema migration, after its statements
    have run and before its transaction commits."""
    import signal

    from romper.runs import store

    original = store._migrate_store

    def wrapped(conn: object) -> None:
        original(conn)  # type: ignore[arg-type]
        _append_observer_line(observer_path, {"fault": "kill_in_migration"})
        os.kill(os.getpid(), signal.SIGKILL)

    store._migrate_store = wrapped


def _install_hold_before_migrate(observer_path: Path, release: Path) -> None:
    """Hold the daemon after it has taken the daemon lock and before it opens
    the store, so every command meets a store at a version it cannot read."""
    import time

    from romper.runs.store import RunStore

    original = RunStore.prepare_store

    def wrapped(self: object) -> None:
        _append_observer_line(observer_path, {"fault": "hold_before_migrate"})
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        original(self)  # type: ignore[arg-type]

    RunStore.prepare_store = wrapped  # type: ignore[method-assign]


def _install_hold_resume_check(observer_path: Path, release: Path) -> None:
    """Hold each check of a resumed checkout until the release file exists,
    then run the check."""
    import time

    from romper.runs import worktree as worktree_mod

    original_check = worktree_mod.check_resumed_worktree

    def wrapped_check(*args: object, **kwargs: object) -> None:
        _append_observer_line(observer_path, {"fault": "hold_resume_check"})
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        original_check(*args, **kwargs)

    worktree_mod.check_resumed_worktree = wrapped_check


def _install_kill_before_turn_start(observer_path: Path) -> None:
    """Kill this process once a worker has opened its thread and before the
    daemon sends it `turn/start`: the thread id exists in the worker and the
    turn never started."""
    import signal

    from romper.runs.adapters import codex as codex_mod

    original_send = codex_mod._send_frame

    def wrapped_send(proc: object, payload: dict[str, object]) -> None:
        if payload.get("method") == "turn/start":
            _append_observer_line(observer_path, {"fault": "kill_before_turn_start"})
            os.kill(os.getpid(), signal.SIGKILL)
        original_send(proc, payload)

    codex_mod._send_frame = wrapped_send


def _install_move_latest_before_publish(observer_path: Path) -> None:
    """Before a later turn publishes, move `latest` to the run's base, as a
    writer that is not this turn would, so the publish meets a `latest` other
    than the revision the turn read."""
    import subprocess

    from romper.runs import worktree as worktree_mod

    original_publish = worktree_mod.publish_snapshot_refs
    signature = inspect.signature(original_publish)

    def git(snapshots_git: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "--git-dir", str(snapshots_git), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    def wrapped_publish(*args: object, **kwargs: object) -> None:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        if int(bound.arguments["turn_seq"]) > 1:
            snapshots_git = Path(bound.arguments["run_dir"]) / "snapshots.git"
            base = git(snapshots_git, "rev-parse", "--verify", "refs/romper/base")
            git(snapshots_git, "update-ref", "refs/romper/latest", base)
            _append_observer_line(
                observer_path,
                {"fault": "move_latest_before_publish", "latest": base},
            )
        original_publish(*args, **kwargs)

    worktree_mod.publish_snapshot_refs = wrapped_publish


def _install_hold_after_checkpoint(observer_path: Path, release: Path) -> None:
    """Hold the scrub step once, after its first checkpoint that passed every
    frame and before it resets the flag, until the release file exists."""
    import time

    from romper.runs import store as store_mod

    original_truncate = store_mod._truncate_wal
    held = False

    def wrapped_truncate(database: Path) -> bool:
        nonlocal held
        passed = original_truncate(database)
        if not passed or held:
            return passed
        held = True
        _append_observer_line(observer_path, {"fault": "hold_after_checkpoint"})
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return passed

    store_mod._truncate_wal = wrapped_truncate


def _install_kill_after_mark_running(observer_path: Path) -> None:
    """Kill this process once a turn's start, and the prompt clear that goes
    with it, has committed: before any checkpoint can follow it."""
    import signal

    from romper.runs.store import RunStore

    original_mark = RunStore.mark_running

    def wrapped_mark(self: RunStore, **kwargs: object) -> object:
        result = original_mark(self, **kwargs)
        _append_observer_line(observer_path, {"fault": "kill_after_mark_running"})
        os.kill(os.getpid(), signal.SIGKILL)
        return result

    RunStore.mark_running = wrapped_mark  # type: ignore[method-assign]


def _install_hold_after_ready(observer_path: Path, release: Path) -> None:
    """Hold the daemon right after it reports READY=1, before its loop polls,
    until the release file exists."""
    import time

    from romper.runs import daemon as daemon_mod

    original_notify = daemon_mod._notify

    def wrapped_notify(message: str) -> None:
        original_notify(message)
        if message != "READY=1":
            return
        _append_observer_line(observer_path, {"fault": "hold_after_ready"})
        deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)

    daemon_mod._notify = wrapped_notify


def _hold_until(release: Path) -> None:
    import time

    deadline = time.monotonic() + HOLD_TIMEOUT_SECONDS
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def _install_hold_between_turns(observer_path: Path, release: Path) -> None:
    """Hold the run thread after a turn settles with another turn queued
    behind it, before the driver reads the run for the next launch."""
    from romper.runs.store import RunStore

    original_settle = RunStore.settle_background_run

    def wrapped_settle(self: RunStore, **kwargs: object) -> dict[str, object]:
        result = original_settle(self, **kwargs)
        if result.get("state") == "starting":
            _append_observer_line(
                observer_path,
                {"fault": "hold_between_turns", "run_id": kwargs.get("run_id")},
            )
            _hold_until(release)
        return result

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]


def _install_hold_before_spawn(observer_path: Path, release: Path) -> None:
    """Hold the launch of every turn after the first, after the driver's last
    read of the run and before it spawns the worker."""
    from romper.runs import driver as driver_mod

    original_start_scope = driver_mod.start_scope

    def wrapped_start_scope(*args: object, **kwargs: object) -> object:
        turn_seq = kwargs.get("turn_seq")
        if isinstance(turn_seq, int) and turn_seq > 1:
            _append_observer_line(
                observer_path,
                {
                    "fault": "hold_before_spawn",
                    "run_id": kwargs.get("run_id"),
                    "turn_seq": turn_seq,
                },
            )
            _hold_until(release)
        return original_start_scope(*args, **kwargs)

    driver_mod.start_scope = wrapped_start_scope


def _install_kill_after_queue_commit(observer_path: Path) -> None:
    """Kill this command once its queued turn has committed, before it can
    print or wait for anything."""
    import signal

    from romper.runs.store import RunStore

    original_queue = RunStore.queue_turn

    def wrapped_queue(self: RunStore, **kwargs: object) -> object:
        result = original_queue(self, **kwargs)
        _append_observer_line(observer_path, {"fault": "kill_after_queue_commit"})
        os.kill(os.getpid(), signal.SIGKILL)
        return result

    RunStore.queue_turn = wrapped_queue  # type: ignore[method-assign]


def _install_steer_claim_gate(
    observer_path: Path, fault: str, release: Path | None
) -> None:
    """Gate the driver's claim of a pending steer: hold before the claim, hold
    after it commits, or kill this process after it commits, before the
    steer's frame is written."""
    import signal

    from romper.runs.store import RunStore

    original_claim = RunStore.claim_steer

    def wrapped_claim(self: RunStore, **kwargs: object) -> object:
        if fault == "hold_before_steer_claim":
            _append_observer_line(observer_path, {"fault": fault})
            assert release is not None
            _hold_until(release)
        claimed = original_claim(self, **kwargs)  # type: ignore[arg-type]
        if claimed is None or fault == "hold_before_steer_claim":
            return claimed
        _append_observer_line(observer_path, {"fault": fault})
        if fault == "kill_after_steer_claim":
            os.kill(os.getpid(), signal.SIGKILL)
        assert release is not None
        _hold_until(release)
        return claimed

    RunStore.claim_steer = wrapped_claim  # type: ignore[method-assign]


def _install_kill_after_approval_record(observer_path: Path) -> None:
    """SIGKILL the daemon once an approval record has committed and before its
    reply is written (D8), so a test can see what the record is worth without
    the reply."""
    import signal

    from romper.runs.store import RunStore

    original_append = RunStore.append_event

    def wrapped_append(self: RunStore, **kwargs: object) -> object:
        appended = original_append(self, **kwargs)  # type: ignore[arg-type]
        if kwargs.get("event_type") == "approval.requested":
            _append_observer_line(
                observer_path,
                {
                    "fault": "kill_after_approval_record",
                    "run_id": kwargs.get("run_id"),
                },
            )
            os.kill(os.getpid(), signal.SIGKILL)
        return appended

    RunStore.append_event = wrapped_append  # type: ignore[method-assign]


def _install_log_worker_writes(observer_path: Path, release: Path) -> None:
    """Log every control read the driver makes and every frame it sends, with
    the bytes the worker has not accepted yet. A test reads them back to see
    that a pending write never stops the control poll (C19).

    Until `release` exists, the frame at the front of the queue keeps getting
    its write deadline back, and the grace an interrupt allows is long enough
    that it decides nothing. So the turn ends when the test says the commands
    it wanted read are in, not after however long the test took to commit
    them: whether a command was read in time is what the test reads from the
    lines above, and neither answer may depend on how loaded the host is.
    """
    import time

    from romper.runs.adapters import codex as codex_mod
    from romper.runs.adapters import stdio
    from romper.runs.store import RunStore

    codex_mod.CANCEL_GRACE_SECONDS = HELD_CANCEL_GRACE_SECONDS
    original_pump = stdio.FrameWriter.pump

    def wrapped_pump(self: object) -> bool:
        queue = self._queue  # type: ignore[attr-defined]
        if queue and not release.exists():
            data, _, on_written = queue[0]
            queue[0] = (
                data,
                time.monotonic() + stdio.WRITE_DEADLINE_SECONDS,
                on_written,
            )
        return bool(original_pump(self))

    stdio.FrameWriter.pump = wrapped_pump  # type: ignore[method-assign]

    original_control = RunStore.read_control

    def wrapped_control(self: RunStore, run_id: str) -> object:
        control, steer_seq = original_control(self, run_id)
        _append_observer_line(
            observer_path,
            {"fault": "log_worker_writes", "control": str(control), "at": time.time()},
        )
        return control, steer_seq

    RunStore.read_control = wrapped_control  # type: ignore[method-assign]

    original_send = codex_mod._send_frame

    def wrapped_send(writer: object, payload: dict[str, object]) -> None:
        original_send(writer, payload)
        _append_observer_line(
            observer_path,
            {
                "fault": "log_worker_writes",
                "method": payload.get("method"),
                "queued": getattr(writer, "pending_bytes", 0),
                "at": time.time(),
            },
        )

    codex_mod._send_frame = wrapped_send
    _append_observer_line(observer_path, {"fault": "log_worker_writes", "armed": True})


def _install_scale_output_limit(observer_path: Path) -> None:
    """Scale the bytes one turn may read from its worker down to 1 MiB, so a
    test crosses the byte bound in a second instead of in minutes."""
    from romper.runs.adapters import codex as codex_mod

    codex_mod.MAX_TURN_OUTPUT_BYTES = SCALED_TURN_OUTPUT_BYTES
    _append_observer_line(
        observer_path,
        {"fault": "scale_output_limit", "limit": SCALED_TURN_OUTPUT_BYTES},
    )


def _install_scale_event_cap(observer_path: Path) -> None:
    """Scale the events one turn may store down, so a test crosses the cap
    without paying for thousands of store writes."""
    from romper.runs import driver as driver_mod

    driver_mod.MAX_TURN_EVENTS = SCALED_TURN_EVENT_CAP
    _append_observer_line(
        observer_path, {"fault": "scale_event_cap", "cap": SCALED_TURN_EVENT_CAP}
    )


def _install_kill_after_ingest(observer_path: Path, killed: Path) -> None:
    """Log what the ledger answered for each record a delivery pass sends it,
    and SIGKILL this daemon the first time, after that ingest has committed
    and before the outbox row it came from is marked (C10). The marker file
    outlives the process, so the daemon a test starts next sends the same
    record again and lives to mark it."""
    import signal

    from romper.usage.store import Ledger

    original_ingest = Ledger.ingest

    def wrapped_ingest(self: Ledger, machine: str, batch: object) -> dict:
        outcome = original_ingest(self, machine, batch)  # type: ignore[arg-type]
        _append_observer_line(
            observer_path, {"fault": "kill_after_ingest", "outcome": outcome}
        )
        if not killed.exists():
            killed.write_text("killed\n", encoding="utf-8")
            _append_observer_line(
                observer_path, {"fault": "kill_after_ingest", "killed": True}
            )
            os.kill(os.getpid(), signal.SIGKILL)
        return outcome

    Ledger.ingest = wrapped_ingest  # type: ignore[method-assign]


def _install_kill_after_usage(observer_path: Path) -> None:
    """SIGKILL this daemon once a turn's first usage advance has committed to
    its row, so a test sees what a turn nobody settled is still worth."""
    import signal

    from romper.runs.store import RunStore

    original_record = RunStore.record_turn_usage

    def wrapped_record(self: RunStore, **kwargs: object) -> None:
        original_record(self, **kwargs)  # type: ignore[arg-type]
        _append_observer_line(
            observer_path,
            {"fault": "kill_after_usage", "state": kwargs.get("state")},
        )
        os.kill(os.getpid(), signal.SIGKILL)

    RunStore.record_turn_usage = wrapped_record  # type: ignore[method-assign]


def _install_kill_before_settle(observer_path: Path) -> None:
    """Scale the stored-event cap as `scale_event_cap` does, then SIGKILL this
    daemon as its turn settles, before that transaction writes anything. What
    the turn reported past the cap is then only on its row, which is what the
    next daemon has to settle from."""
    import signal

    from romper.runs import driver as driver_mod
    from romper.runs.store import RunStore

    driver_mod.MAX_TURN_EVENTS = SCALED_TURN_EVENT_CAP
    original_settle = RunStore.settle_background_run

    def wrapped_settle(self: RunStore, **kwargs: object) -> object:
        _append_observer_line(
            observer_path, {"fault": "kill_before_settle", "killed": True}
        )
        os.kill(os.getpid(), signal.SIGKILL)
        return original_settle(self, **kwargs)  # type: ignore[arg-type]

    RunStore.settle_background_run = wrapped_settle  # type: ignore[method-assign]
    _append_observer_line(
        observer_path,
        {
            "fault": "kill_before_settle",
            "armed": True,
            "cap": SCALED_TURN_EVENT_CAP,
        },
    )


def _install_record_maxrss(observer_path: Path) -> None:
    """Record this process's peak resident memory when it exits, with the unit
    the platform reports it in, so a test compares one run's peak with
    another's."""
    import atexit
    import resource

    def record() -> None:
        _append_observer_line(
            observer_path,
            {
                "fault": "record_maxrss",
                "ru_maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "unit": "bytes" if sys.platform == "darwin" else "KiB",
            },
        )

    atexit.register(record)
    _append_observer_line(observer_path, {"fault": "record_maxrss", "armed": True})


def _install_minute_scale(observer_path: Path) -> None:
    """Make a minute of `[runs] turn_timeout` one second, so no test waits a
    real minute (Q27)."""
    from romper.runs import driver as driver_mod

    driver_mod.SECONDS_PER_MINUTE = 1.0
    _append_observer_line(observer_path, {"fault": "minute_scale"})


def _install_hold_after_timeout_decided(observer_path: Path, release: Path) -> None:
    """Scale the minute as `minute_scale` does, then hold the run thread once
    the driver has decided a turn timed out, before it sends the interrupt."""
    from romper.runs.adapters import codex

    _install_minute_scale(observer_path)
    original = codex.turn_timed_out

    def wrapped(started: float, limit: float | None) -> bool:
        decided = original(started, limit)
        if decided:
            _append_observer_line(
                observer_path, {"fault": "hold_after_timeout_decided"}
            )
            _hold_until(release)
        return decided

    codex.turn_timed_out = wrapped


def _install_slow_sse_tick(observer_path: Path) -> None:
    """Move the event stream's backstop tick out of the way.

    With the tick this far out, a frame that arrives inside a test's own wait
    came from the wakeup a committed write rang in this process, which is what
    says the HTTP app runs in the daemon that drives the run.
    """
    from romper.runs import sse

    sse.SSE_TICK_SECONDS = SLOW_SSE_TICK_SECONDS
    _append_observer_line(
        observer_path, {"fault": "slow_sse_tick", "tick": SLOW_SSE_TICK_SECONDS}
    )


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("fault driver requires '--' before romper CLI arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    cli_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--fault",
        required=True,
        choices=(
            "settle_store_error",
            "capture_create_fifo",
            "settle_then_raise",
            "sigterm_after_settle",
            "plan_changes_mid_turn",
            "walker_dies_mid_stream",
            "walker_sends_file",
            "walker_stalls",
            "use_bundled_worker",
            "record_claims",
            "hold_claims",
            "hold_after_claim",
            "append_event_error",
            "publish_then_raise",
            "sigkill_after_publish",
            "hold_each_capture",
            "hold_capture_and_exit",
            "hold_capture_until_stop",
            "hold_capture_past_budget",
            "hold_after_recovery_audit",
            "expire_after_recovery_audit",
            "hold_audit_past_hard_stop",
            "clear_refs_fails",
            "settle_and_fail_error",
            "short_fixture_timeout",
            "ignore_stop",
            "hold_in_write_tx",
            "readonly_recovery",
            "settle_before_create_returns",
            "hold_before_reservation",
            "hold_after_reprobe",
            "thread_start_fails",
            "schema_race",
            "kill_in_migration",
            "hold_before_migrate",
            "hold_resume_check",
            "kill_before_turn_start",
            "move_latest_before_publish",
            "hold_after_checkpoint",
            "kill_after_mark_running",
            "hold_after_ready",
            "hold_between_turns",
            "hold_before_spawn",
            "kill_after_queue_commit",
            "hold_before_steer_claim",
            "hold_after_steer_claim",
            "kill_after_steer_claim",
            "minute_scale",
            "hold_after_timeout_decided",
            "kill_after_approval_record",
            "log_worker_writes",
            "control_read_error_after_interrupt",
            "scale_output_limit",
            "scale_event_cap",
            "record_maxrss",
            "kill_after_ingest",
            "kill_after_usage",
            "kill_before_settle",
            "slow_sse_tick",
            "http_thread_dies",
            *GROUP_WRITE_HOOKS,
        ),
    )
    parser.add_argument("--observer", type=Path, required=True)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parser.add_argument("--target", type=Path)
    parsed = parser.parse_args(driver_argv)

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    if parsed.fault == "settle_store_error":
        _install_settle_store_error(parsed.observer)
    elif parsed.fault == "capture_create_fifo":
        _install_capture_create_fifo(parsed.observer)
    elif parsed.fault == "settle_then_raise":
        _install_settle_then_raise(parsed.observer)
    elif parsed.fault == "sigterm_after_settle":
        _install_sigterm_after_settle(parsed.observer)
    elif parsed.fault == "plan_changes_mid_turn":
        if parsed.target is None:
            raise SystemExit(
                "--fault plan_changes_mid_turn requires --target CHANGED_FILE"
            )
        _install_plan_changes_mid_turn(parsed.observer, parsed.target)
    elif parsed.fault == "walker_dies_mid_stream":
        _install_walker_dies_mid_stream(parsed.observer)
    elif parsed.fault == "walker_sends_file":
        if parsed.target is None:
            raise SystemExit("--fault walker_sends_file requires --target STREAM_FILE")
        _install_walker_sends_file(parsed.observer, parsed.target)
    elif parsed.fault == "walker_stalls":
        _install_walker_stalls(parsed.observer)
    elif parsed.fault == "use_bundled_worker":
        from romper.runs import readiness

        readiness.require_pinned_binary = lambda *_args: None
    elif parsed.fault == "record_claims":
        _install_record_claims(parsed.observer, None)
    elif parsed.fault == "hold_claims":
        if parsed.target is None:
            raise SystemExit("--fault hold_claims requires --target RELEASE_FILE")
        _install_record_claims(parsed.observer, parsed.target)
    elif parsed.fault == "hold_after_claim":
        if parsed.target is None:
            raise SystemExit("--fault hold_after_claim requires --target RELEASE_FILE")
        _install_hold_after_claim(parsed.observer, parsed.target)
    elif parsed.fault == "append_event_error":
        _install_append_event_error(parsed.observer)
    elif parsed.fault == "publish_then_raise":
        _install_publish_then_raise(parsed.observer)
    elif parsed.fault == "sigkill_after_publish":
        _install_sigkill_after_publish(parsed.observer)
    elif parsed.fault == "hold_each_capture":
        if parsed.target is None:
            raise SystemExit("--fault hold_each_capture requires --target RELEASE_FILE")
        _install_hold_each_capture(parsed.observer, parsed.target)
    elif parsed.fault == "hold_capture_and_exit":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_capture_and_exit requires --target RELEASE_FILE"
            )
        _install_hold_capture_and_exit(parsed.observer, parsed.target)
    elif parsed.fault == "hold_capture_until_stop":
        _install_hold_capture_until_stop(parsed.observer)
    elif parsed.fault == "hold_capture_past_budget":
        _install_hold_capture_past_budget(parsed.observer)
    elif parsed.fault == "hold_after_recovery_audit":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_after_recovery_audit requires --target RELEASE_FILE"
            )
        _install_hold_after_recovery_audit(parsed.observer, parsed.target)
    elif parsed.fault == "expire_after_recovery_audit":
        if parsed.target is None:
            raise SystemExit(
                "--fault expire_after_recovery_audit requires --target RELEASE_FILE"
            )
        _install_expire_after_recovery_audit(parsed.observer, parsed.target)
    elif parsed.fault == "hold_audit_past_hard_stop":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_audit_past_hard_stop requires --target RELEASE_FILE"
            )
        _install_hold_audit_past_hard_stop(parsed.observer, parsed.target)
    elif parsed.fault == "clear_refs_fails":
        _install_clear_refs_fails(parsed.observer)
    elif parsed.fault == "settle_and_fail_error":
        _install_settle_and_fail_error(parsed.observer)
    elif parsed.fault == "short_fixture_timeout":
        _install_short_fixture_timeout(parsed.observer)
    elif parsed.fault == "ignore_stop":
        _install_ignore_stop(parsed.observer)
    elif parsed.fault == "hold_in_write_tx":
        if parsed.target is None:
            raise SystemExit("--fault hold_in_write_tx requires --target RELEASE_FILE")
        _install_hold_in_write_tx(parsed.observer, parsed.target)
    elif parsed.fault == "readonly_recovery":
        _install_readonly_recovery(parsed.observer)
    elif parsed.fault == "settle_before_create_returns":
        _install_settle_before_create_returns(parsed.observer)
    elif parsed.fault == "hold_before_reservation":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_before_reservation requires --target RELEASE_FILE"
            )
        _install_hold_before_reservation(parsed.observer, parsed.target)
    elif parsed.fault == "hold_after_reprobe":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_after_reprobe requires --target RELEASE_FILE"
            )
        _install_hold_after_reprobe(parsed.observer, parsed.target)
    elif parsed.fault == "thread_start_fails":
        _install_thread_start_fails(parsed.observer)
    elif parsed.fault == "schema_race":
        if parsed.target is None:
            raise SystemExit("--fault schema_race requires --target LOCAL_ROOT")
        _install_schema_race(parsed.observer, parsed.target)
    elif parsed.fault == "kill_in_migration":
        _install_kill_in_migration(parsed.observer)
    elif parsed.fault == "hold_before_migrate":
        if parsed.target is None:
            raise SystemExit(
                "--fault hold_before_migrate requires --target RELEASE_FILE"
            )
        _install_hold_before_migrate(parsed.observer, parsed.target)
    elif parsed.fault == "hold_resume_check":
        if parsed.target is None:
            raise SystemExit("--fault hold_resume_check requires --target RELEASE_FILE")
        _install_hold_resume_check(parsed.observer, parsed.target)
    elif parsed.fault == "kill_before_turn_start":
        _install_kill_before_turn_start(parsed.observer)
    elif parsed.fault == "move_latest_before_publish":
        _install_move_latest_before_publish(parsed.observer)
    elif parsed.fault == "hold_after_checkpoint":
        if parsed.target is None:
            raise SystemExit("--fault hold_after_checkpoint requires --target RELEASE")
        _install_hold_after_checkpoint(parsed.observer, parsed.target)
    elif parsed.fault == "kill_after_mark_running":
        _install_kill_after_mark_running(parsed.observer)
    elif parsed.fault == "hold_after_ready":
        if parsed.target is None:
            raise SystemExit("--fault hold_after_ready requires --target RELEASE")
        _install_hold_after_ready(parsed.observer, parsed.target)
    elif parsed.fault in ("hold_between_turns", "hold_before_spawn"):
        if parsed.target is None:
            raise SystemExit(f"--fault {parsed.fault} requires --target RELEASE")
        install = (
            _install_hold_between_turns
            if parsed.fault == "hold_between_turns"
            else _install_hold_before_spawn
        )
        install(parsed.observer, parsed.target)
    elif parsed.fault == "kill_after_queue_commit":
        _install_kill_after_queue_commit(parsed.observer)
    elif parsed.fault in (
        "hold_before_steer_claim",
        "hold_after_steer_claim",
        "kill_after_steer_claim",
    ):
        if parsed.fault != "kill_after_steer_claim" and parsed.target is None:
            raise SystemExit(f"--fault {parsed.fault} requires --target RELEASE")
        _install_steer_claim_gate(parsed.observer, parsed.fault, parsed.target)
    elif parsed.fault == "kill_after_approval_record":
        _install_kill_after_approval_record(parsed.observer)
    elif parsed.fault == "log_worker_writes":
        if parsed.target is None:
            raise SystemExit("--fault log_worker_writes requires --target RELEASE")
        _install_log_worker_writes(parsed.observer, parsed.target)
    elif parsed.fault == "control_read_error_after_interrupt":
        _install_control_read_error_after_interrupt(parsed.observer)
    elif parsed.fault == "scale_output_limit":
        _install_scale_output_limit(parsed.observer)
    elif parsed.fault == "scale_event_cap":
        _install_scale_event_cap(parsed.observer)
    elif parsed.fault == "record_maxrss":
        _install_record_maxrss(parsed.observer)
    elif parsed.fault == "kill_after_ingest":
        if parsed.target is None:
            raise SystemExit("--fault kill_after_ingest requires --target MARKER")
        _install_kill_after_ingest(parsed.observer, parsed.target)
    elif parsed.fault == "kill_after_usage":
        _install_kill_after_usage(parsed.observer)
    elif parsed.fault == "kill_before_settle":
        _install_kill_before_settle(parsed.observer)
    elif parsed.fault == "slow_sse_tick":
        _install_slow_sse_tick(parsed.observer)
    elif parsed.fault == "http_thread_dies":
        _install_http_thread_dies(parsed.observer)
    elif parsed.fault == "minute_scale":
        _install_minute_scale(parsed.observer)
    elif parsed.fault == "hold_after_timeout_decided":
        if parsed.target is None:
            raise SystemExit(f"--fault {parsed.fault} requires --target RELEASE")
        _install_hold_after_timeout_decided(parsed.observer, parsed.target)
    else:
        if parsed.target is None:
            raise SystemExit(f"--fault {parsed.fault} requires --target")
        _install_group_write_after(parsed.observer, parsed.fault, parsed.target)

    sys.argv = [str(parsed.romper_bin), *cli_argv]
    runpy.run_path(str(parsed.romper_bin), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
