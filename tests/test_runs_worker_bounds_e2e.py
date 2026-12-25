"""What a worker sends in one turn is bounded, whatever it does.

A line longer than the limit is refused, the bytes of a turn are capped, a
worker cannot keep more items open or store more events than the bounds allow,
and a frame the worker will not accept fails the turn instead of stopping the
driver from reading. Every bound is a module attribute, so the fault driver
scales it down and no test waits a real minute.
"""

import json
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from itertools import pairwise
from pathlib import Path

import pytest
from _runs_cli_fault_driver import SCALED_TURN_EVENT_CAP
from test_runs_approval_e2e import _approval_records, _failed_with, _seed_approval
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _cli_output,
    _end_cli_if_running,
    _fault_launcher,
    _finish_cli,
    _observer_lines,
    _read_events_for_run,
    _run_git,
    _spawn_cli,
    _start_background_run,
    _wait_for_observer_line,
    _wait_for_run_state,
)
from test_runs_interrupt_e2e import _interrupt, _spawn_interrupt
from test_runs_queue_e2e import (
    RUNNING,
    _finished,
    _gated_run,
    _queue,
    _seed_gate,
    _spawn_stop,
    _start,
    _turn_states,
    _worktree,
)
from test_runs_resume_e2e import _shown, _turn_rows
from test_runs_steer_e2e import _steer_args, _steer_rows

import romper.runs

pytest_plugins = ["test_runs_core_e2e"]

FIXTURE = Path(romper.runs.__file__).with_name("_codex_fixture.py")
FLOOD_MARKER = "fixture-flood.json"
FLOOD_REPORT = "fixture-flood-report.json"
FLOOD_WRITES = "fixture-flood-writes.jsonl"
DEAF_MARKER = "fixture-deaf.txt"
DEAF_REPORT = "fixture-deaf.json"
THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
# The fixture writes an unterminated line this many bytes at a time.
FLOOD_WRITE_BYTES = 64 * 1024
ONE_PAGE_BYTES = 4096
FRAME_TIMEOUT_SECONDS = 15.0
P1 = "SYNTHETIC-BOUNDS-FIRST-PROMPT"
P2 = "SYNTHETIC-BOUNDS-SECOND-PROMPT"
# The bounds this file checks, as the plan sets them.
ONE_MIB = 1024 * 1024
MAX_ITEM_OUTPUT_BYTES = 16 * 1024
MAX_OPEN_ITEMS = 64
WRITE_DEADLINE_SECONDS = 5.0
# The events a turn of this fixture writes of its own, after any flood: two
# file changes and one assistant message.
TURN_OWN_EVENTS = 3
# What the worker itself decides to send, so the cap counts them.
WORKER_EVENT_TYPES = frozenset({"message.assistant", "file.changed", "command.output"})
# The margin the plan's thresholds allow for a loaded 4-core host.
MARGIN_SECONDS = 3.0
WAIT_SECONDS = 60.0
# Enough steers to overfill a one-page stdin pipe, and how long one of them
# may take to reach the store.
MAX_DEAF_STEERS = 24
# Why a steer is refused once the turn it would steer is over. Every other
# refusal is a run that broke, which is a failure of the test's own premise.
TURN_OVER_CODES = frozenset({"steer_unavailable", "run_stopping", "run_not_active"})
STEER_STORE_SECONDS = 10.0
# What a gate run waits before each operator command it commits while a write
# waits. A loaded host pays as much in process start-up alone, so this puts
# that cost inside the window the bound is read in, and no test has to load
# the machine every other test shares to prove the bound holds there.
COMMIT_DELAY_SECONDS = float(os.environ.get("ROMPER_TEST_COMMIT_DELAY", "0"))


class _RawFixture:
    """The fixture worker driven by hand, read as bytes.

    The bounds here are byte counts and line lengths, so this reads the
    worker's stdout as the bytes it really wrote, not as parsed frames.
    """

    def __init__(self, worktree: Path, home: Path, stderr: Path) -> None:
        self.stderr_path = stderr
        self._stderr = stderr.open("wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(FIXTURE)],
            cwd=worktree,
            env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
        )
        assert self.proc.stdout is not None and self.proc.stdin is not None
        self._selector = selectors.DefaultSelector()
        self._selector.register(self.proc.stdout, selectors.EVENT_READ)
        self._buf = bytearray()

    def send(self, frame: dict[str, object]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _fill(self, timeout: float) -> bool:
        """Read one chunk into the buffer. False when nothing came in time."""
        assert self.proc.stdout is not None
        if not self._selector.select(timeout):
            return False
        chunk = os.read(self.proc.stdout.fileno(), FLOOD_WRITE_BYTES)
        if not chunk:
            return False
        self._buf.extend(chunk)
        return True

    def line(self, *, timeout: float = FRAME_TIMEOUT_SECONDS) -> bytes:
        """The next line the worker wrote, without its newline."""
        deadline = time.monotonic() + timeout
        while (newline := self._buf.find(b"\n")) == -1:
            remaining = deadline - time.monotonic()
            assert remaining > 0 and self._fill(remaining), "the worker sent no line"
        line = bytes(self._buf[:newline])
        del self._buf[: newline + 1]
        return line

    def frame(self, *, timeout: float = FRAME_TIMEOUT_SECONDS) -> dict[str, object]:
        frame: dict[str, object] = json.loads(self.line(timeout=timeout))
        return frame

    def until(self, match: dict[str, object]) -> dict[str, object]:
        while True:
            frame = self.frame()
            if match.items() <= frame.items():
                return frame

    def rest(self, *, timeout: float = FRAME_TIMEOUT_SECONDS) -> bytes:
        """Every byte the worker writes from here until it stops."""
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0 and self._fill(remaining):
            pass
        return bytes(self._buf)

    def start_turn(self, prompt: str) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "t", "version": "0"}},
            }
        )
        self.until({"id": 1})
        self.send({"jsonrpc": "2.0", "method": "initialized"})
        self.send({"jsonrpc": "2.0", "id": 2, "method": "thread/start", "params": {}})
        opened = self.until({"id": 2})
        result = opened["result"]
        assert isinstance(result, dict)
        assert result["thread"]["id"] == THREAD_ID, opened  # type: ignore[index]
        self.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": THREAD_ID,
                    "input": [{"type": "text", "text": f"sha256:{prompt}"}],
                },
            }
        )

    def close(self) -> None:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=FRAME_TIMEOUT_SECONDS)
        self._selector.close()
        self.proc.stdin.close()
        self.proc.stdout.close()
        self._stderr.close()


def _flood_worktree(tmp_path: Path, marker: dict[str, object]) -> tuple[Path, Path]:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / FLOOD_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    return worktree, home


def _flood_report(worktree: Path) -> dict[str, object]:
    report: dict[str, object] = json.loads((worktree / FLOOD_REPORT).read_text("utf-8"))
    return report


def test_fixture_flood_emits_the_items_and_frames_it_names(tmp_path: Path) -> None:
    """The fixture's flood mode: it sends exactly the messages, command items
    and open items the marker names, and reports the counts it sent."""
    worktree, home = _flood_worktree(
        tmp_path,
        {
            "messages": 3,
            "items": 2,
            "open_items": 2,
            "command_output_bytes": 32,
            "pad_bytes": 300,
        },
    )
    fixture = _RawFixture(worktree, home, tmp_path / "stderr.log")
    seen: list[tuple[object, object, object]] = []
    deltas = []
    try:
        fixture.start_turn(P1)
        fixture.until({"method": "turn/started"})
        while True:
            frame = fixture.frame()
            if frame.get("method") == "turn/completed":
                break
            params = frame.get("params")
            if frame.get("method") == "item/commandExecution/outputDelta":
                assert isinstance(params, dict)
                deltas.append(params["delta"])
            if not isinstance(params, dict) or "item" not in params:
                continue
            item = params["item"]
            assert isinstance(item, dict)
            seen.append((frame["method"], item["type"], item.get("aggregatedOutput")))
    finally:
        fixture.close()

    starts = [entry for entry in seen if entry[0] == "item/started"]
    messages = [entry for entry in seen if entry[1] == "agentMessage"]
    completed_commands = [
        entry
        for entry in seen
        if entry[0] == "item/completed" and entry[1] == "commandExecution"
    ]
    assert len(starts) == 4, seen
    assert len(messages) == 4, seen
    assert len(completed_commands) == 2, seen
    assert {entry[2] for entry in completed_commands} == {None}, seen
    assert deltas == ["o" * 32] * 2
    assert _flood_report(worktree) | {"pid": 0} == {
        "frames": 11,
        "items": 2,
        "messages": 3,
        "open_items": 2,
        "pid": 0,
    }


def test_fixture_flood_writes_the_bytes_it_names(tmp_path: Path) -> None:
    """The flood's byte settings: one whole line of the length the marker
    names, then an unterminated line written 64 KiB at a time with each
    accepted count logged, and bytes to stderr nobody reads."""
    line_bytes = 70_000
    unterminated = 200_000
    worktree, home = _flood_worktree(
        tmp_path,
        {
            "line_bytes": line_bytes,
            "unterminated_bytes": unterminated,
            "stderr_bytes": 4096,
        },
    )
    fixture = _RawFixture(worktree, home, tmp_path / "stderr.log")
    try:
        fixture.start_turn(P1)
        fixture.until({"method": "turn/started"})
        flooded = fixture.line(timeout=FRAME_TIMEOUT_SECONDS)
        assert len(flooded) == line_bytes
        assert json.loads(flooded)["method"] == "item/started"
        assert _flood_report(worktree)["frames"] == 0
        tail = fixture.rest(timeout=5.0)
    finally:
        fixture.close()

    assert len(tail) == unterminated, len(tail)
    assert b"\n" not in tail
    assert fixture.stderr_path.stat().st_size == 4096
    accepted = [
        json.loads(line)["accepted"]
        for line in (worktree / FLOOD_WRITES).read_text("utf-8").splitlines()
    ]
    assert accepted == [65536, 131072, 196608, 200000], accepted


def test_fixture_deaf_stops_reading_its_stdin(tmp_path: Path) -> None:
    """The fixture's deaf mode: it asks for the approvals the marker names,
    shrinks its own stdin pipe to one page and then reads nothing at all, so
    whatever is written to it waits."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / DEAF_MARKER).write_text("requests=3\n", encoding="utf-8")
    fixture = _RawFixture(worktree, home, tmp_path / "stderr.log")
    try:
        fixture.start_turn(P1)
        fixture.until({"method": "turn/started"})
        asked = [fixture.frame() for _ in range(3)]
        assert [frame["method"] for frame in asked] == [COMMAND_APPROVAL] * 3
        assert [frame["id"] for frame in asked] == [1, 2, 3], asked
        report = json.loads((worktree / DEAF_REPORT).read_text("utf-8"))
        assert report["pipe_bytes"] == ONE_PAGE_BYTES, report
        assert report["requests"] == 3, report

        assert fixture.proc.stdin is not None
        stdin_fd = fixture.proc.stdin.fileno()
        os.set_blocking(stdin_fd, False)
        accepted = 0
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                accepted += os.write(stdin_fd, b"x" * 1024)
            except BlockingIOError:
                break
        else:
            raise AssertionError(f"the worker kept reading: {accepted} bytes accepted")
        assert accepted <= ONE_PAGE_BYTES, accepted
        assert fixture.proc.poll() is None
    finally:
        fixture.close()


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts and stops its own daemons."""
    return unserved_runs_env


def _seed_marker(runs_env: LocalRunsEnv, name: str, content: str) -> None:
    """Every run made from here on meets this marker in its checkout."""
    (runs_env.scratch_repo / name).write_text(content, encoding="utf-8")
    for args in (("add", name), ("commit", "--quiet", "-m", f"Seed {name}")):
        _run_git(runs_env.scratch_repo, *args, ceiling=runs_env.local_root)


def _unseed_marker(runs_env: LocalRunsEnv, name: str) -> None:
    """Runs made from here on do not: a run already running keeps its own."""
    for args in (("rm", "--quiet", name), ("commit", "--quiet", "-m", f"Drop {name}")):
        _run_git(runs_env.scratch_repo, *args, ceiling=runs_env.local_root)


def _seed_flood(runs_env: LocalRunsEnv, **marker: object) -> None:
    _seed_marker(runs_env, FLOOD_MARKER, json.dumps(marker))


def _seed_deaf(runs_env: LocalRunsEnv, *, requests: int) -> None:
    _seed_marker(runs_env, DEAF_MARKER, f"requests={requests}\n")


def _flood_sent(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object] | None:
    """What the worker reported it flooded, or None when the driver stopped it
    before it finished."""
    path = _worktree(runs_env, run_id) / FLOOD_REPORT
    if not path.exists():
        return None
    report: dict[str, object] = json.loads(path.read_text("utf-8"))
    return report


def _stored_events(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    return _read_events_for_run(runs_env.state_dir / "runs.sqlite3", run_id)


def _worker_events(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    """The events the worker's own output wrote, which the cap counts."""
    return [
        event
        for event in _stored_events(runs_env, run_id)
        if event["type"] in WORKER_EVENT_TYPES
    ]


def _turn_seconds(runs_env: LocalRunsEnv, run_id: str, seq: int = 1) -> float:
    """How long the store says this turn ran, from its own two timestamps."""
    [row] = [turn for turn in _turn_rows(runs_env, run_id) if turn["seq"] == seq]
    started = datetime.fromisoformat(str(row["started_at"]))
    finished = datetime.fromisoformat(str(row["finished_at"]))
    return (finished - started).total_seconds()


def _maxrss_kib(observer: Path) -> int:
    """The daemon's peak resident memory at exit, in KiB."""
    [line] = [
        entry
        for entry in _observer_lines(observer)
        if entry.get("fault") == "record_maxrss" and "ru_maxrss" in entry
    ]
    peak = int(str(line["ru_maxrss"]))
    return peak // 1024 if line["unit"] == "bytes" else peak


def _completed(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    shown = _wait_for_run_state(
        runs_env, run_id, frozenset({"completed"}), timeout=WAIT_SECONDS
    )
    return shown


def test_long_turn_with_many_frames_completes(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker may send as many frames as it likes: 10,000 of them finish the
    turn, with no frame count to run into and nothing dropped."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, items=5_000)
    run_id = _start_background_run(runs_env, P1)

    _completed(runs_env, run_id)
    assert _flood_sent(runs_env, run_id) == {
        "frames": 10_000,
        "items": 5_000,
        "messages": 0,
        "open_items": 0,
        "pid": _flood_sent(runs_env, run_id)["pid"],  # type: ignore[index]
    }
    assert _finished(runs_env, run_id)["events_dropped"] == 0
    # The reasoning items exercise the frame reader without writing events.
    assert [event["type"] for event in _worker_events(runs_env, run_id)] == [
        "file.changed",
        "file.changed",
        "message.assistant",
    ]


def test_floods_keep_the_daemon_memory_bounded(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """Neither a flood of frames nor a flood of command output grows what the
    daemon holds: romper reads in fixed chunks and keeps a bounded part of
    each item, so its peak memory stays near a plain run's."""
    peaks: dict[str, int] = {}
    for label, marker in (
        ("control", None),
        ("frames", {"items": 50_000}),
        ("output", {"items": 14, "command_output_bytes": 768 * 1024}),
    ):
        observer = tmp_path / f"maxrss-{label}.jsonl"
        if marker is not None:
            _seed_flood(runs_env, **marker)
        daemon = _start(
            run_daemon, runs_env, launcher=_fault_launcher("record_maxrss", observer)
        )
        run_id = _start_background_run(runs_env, P1)
        _completed(runs_env, run_id)
        assert daemon.stop() == 0, daemon.output()
        peaks[label] = _maxrss_kib(observer)

    assert peaks["frames"] - peaks["control"] <= 32 * 1024, peaks
    assert peaks["output"] - peaks["control"] <= 16 * 1024, peaks


def test_unterminated_line_is_refused_after_a_bounded_read(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that never ends its line is refused after a bounded read: the
    turn fails, and the worker's own log shows romper accepted little more
    than the line limit of its 64 MiB."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, unterminated_bytes=64 * 1024 * 1024)
    run_id = _start_background_run(runs_env, P1)

    _failed_with(runs_env, run_id, "worker_protocol_error")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "worker_protocol_error")
    ]
    accepted = [
        json.loads(line)["accepted"]
        for line in (_worktree(runs_env, run_id) / FLOOD_WRITES)
        .read_text("utf-8")
        .splitlines()
    ]
    assert accepted, "the worker logged no write"
    assert accepted[-1] < ONE_MIB + ONE_MIB // 4, accepted[-1]


@pytest.mark.parametrize(
    ("line_bytes", "state"),
    (
        (ONE_MIB, "completed"),
        (ONE_MIB + 64 * 1024, "failed"),
        (ONE_MIB + 32 * 1024, "failed"),
        (ONE_MIB + 64 * 1024 - 1, "failed"),
    ),
)
def test_line_over_one_mib_is_refused_whichever_chunk_ends_it(
    runs_env: LocalRunsEnv, run_daemon, line_bytes: int, state: str
) -> None:
    """The line limit holds wherever the newline falls in the 64 KiB chunk
    that carries it: these three lengths put it near the start, the middle and
    the end of a chunk. A line of exactly the limit is still read."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, line_bytes=line_bytes)
    run_id = _start_background_run(runs_env, P1)

    if state == "completed":
        _completed(runs_env, run_id)
        return
    _failed_with(runs_env, run_id, "worker_protocol_error")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "worker_protocol_error")
    ]


def test_output_byte_limit_fails_the_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A turn that reads past its byte bound fails at once: the worker is
    stopped partway through its flood, so it never finishes reporting it."""
    observer = tmp_path / "scale-output-limit.jsonl"
    _start(
        run_daemon, runs_env, launcher=_fault_launcher("scale_output_limit", observer)
    )
    _wait_for_observer_line(observer, {"fault": "scale_output_limit"})
    _seed_flood(runs_env, items=200, pad_bytes=60_000)
    run_id = _start_background_run(runs_env, P1)

    _failed_with(runs_env, run_id, "worker_output_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "worker_output_limit")
    ]
    assert _flood_sent(runs_env, run_id) is None
    # The bound is 1 MiB here and the worker offered 24 MiB, so the turn ended
    # within the plan's 2 s of crossing it, plus its snapshot and its settle.
    assert _turn_seconds(runs_env, run_id) < 2.0 + MARGIN_SECONDS


def test_byte_limit_after_an_operator_interrupt_cancels_the_queue(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A worker that floods bytes while romper is already ending its turn
    still fails the turn for the bound, which outranks the operator's
    interrupt, so the queue is cancelled and `interrupt` says why."""
    observer = tmp_path / "scale-output-limit.jsonl"
    _start(
        run_daemon, runs_env, launcher=_fault_launcher("scale_output_limit", observer)
    )
    _wait_for_observer_line(observer, {"fault": "scale_output_limit"})
    _seed_gate(runs_env)
    _seed_flood(runs_env, when="after-interrupt", items=200, pad_bytes=60_000)
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    code, payload = _interrupt(runs_env, run_id)
    assert (code, payload["error"]) == (1, "worker_output_limit"), payload
    _failed_with(runs_env, run_id, "worker_output_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "worker_output_limit"),
        (2, "stopped", "worker_output_limit"),
    ]


def test_stored_events_are_capped_per_turn(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A worker cannot fill the run's event log: the turn stores the cap and
    no more, counts the rest, and `run.finished` says how many it dropped."""
    observer = tmp_path / "scale-event-cap.jsonl"
    _start(run_daemon, runs_env, launcher=_fault_launcher("scale_event_cap", observer))
    _wait_for_observer_line(observer, {"fault": "scale_event_cap"})
    messages = SCALED_TURN_EVENT_CAP * 2 + 100
    _seed_flood(runs_env, messages=messages)
    run_id = _start_background_run(runs_env, P1)

    _completed(runs_env, run_id)
    stored = _worker_events(runs_env, run_id)
    assert len(stored) == SCALED_TURN_EVENT_CAP, len(stored)
    assert {event["type"] for event in stored} == {"message.assistant"}
    dropped = messages + TURN_OWN_EVENTS - SCALED_TURN_EVENT_CAP
    assert _finished(runs_env, run_id)["events_dropped"] == dropped


def test_approval_record_survives_the_event_cap(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The cap counts what the worker chose to send, never a denial romper
    owes a record: a command approval after the cap is still recorded, and the
    dropped count names only the worker's own events."""
    observer = tmp_path / "scale-event-cap.jsonl"
    _start(run_daemon, runs_env, launcher=_fault_launcher("scale_event_cap", observer))
    _wait_for_observer_line(observer, {"fault": "scale_event_cap"})
    _seed_flood(runs_env, messages=SCALED_TURN_EVENT_CAP)
    _seed_approval(runs_env, when="in-turn", methods=(COMMAND_APPROVAL,))
    run_id = _start_background_run(runs_env, P1)

    _completed(runs_env, run_id)
    assert len(_worker_events(runs_env, run_id)) == SCALED_TURN_EVENT_CAP
    [record] = _approval_records(runs_env, run_id)
    assert (record["method"], record["decision"]) == (COMMAND_APPROVAL, "declined")
    assert _finished(runs_env, run_id)["events_dropped"] == TURN_OWN_EVENTS


def test_command_output_is_one_bounded_event_per_item(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A command item's output reaches the run as one event per item, bounded
    to the part romper keeps, with the whole length counted beside it."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, items=2, command_output_bytes=768 * 1024)
    run_id = _start_background_run(runs_env, P1)

    _completed(runs_env, run_id)
    outputs = [
        json.loads(str(event["payload_json"]))
        for event in _stored_events(runs_env, run_id)
        if event["type"] == "command.output"
    ]
    assert len(outputs) == 2, outputs
    for payload in outputs:
        assert len(payload["text"]) == MAX_ITEM_OUTPUT_BYTES, len(payload["text"])
        assert payload["truncated"] is True, payload
        assert payload["length"] == 768 * 1024, payload


@pytest.mark.parametrize("open_items", (MAX_OPEN_ITEMS, MAX_OPEN_ITEMS + 1))
def test_too_many_open_items_fail_the_turn(
    runs_env: LocalRunsEnv, run_daemon, open_items: int
) -> None:
    """A worker may keep the bound's worth of items open at once; the item
    past it fails the turn."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, open_items=open_items)
    run_id = _start_background_run(runs_env, P1)

    if open_items == MAX_OPEN_ITEMS:
        _completed(runs_env, run_id)
        return
    _failed_with(runs_env, run_id, "worker_output_limit")
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "worker_output_limit")
    ]


def test_stderr_flood_does_not_block_the_turn(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker's stderr goes to /dev/null and romper never reads it, so 100
    MiB of it neither blocks the worker nor delays the turn."""
    _start(run_daemon, runs_env)
    _seed_flood(runs_env, stderr_bytes=100 * 1024 * 1024)
    run_id = _start_background_run(runs_env, P1)

    _completed(runs_env, run_id)
    assert _turn_seconds(runs_env, run_id) < 10.0


def _deaf_report(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """What the deaf worker wrote down before it stopped reading."""
    path = _worktree(runs_env, run_id) / DEAF_REPORT
    deadline = time.monotonic() + WAIT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, "the worker never went deaf"
        time.sleep(0.05)
    report: dict[str, object] = json.loads(path.read_text("utf-8"))
    assert report["pipe_bytes"] == ONE_PAGE_BYTES, report
    return report


def _steer_the_deaf_worker(
    runs_env: LocalRunsEnv,
    run_id: str,
    *,
    count: int = MAX_DEAF_STEERS,
    until: Callable[[], bool] | None = None,
) -> int:
    """Give the driver more frames than the deaf worker's stdin can hold.

    A steer command waits for an answer that will never come, so each one is
    ended as soon as the store holds its row: the driver claims the rows and
    writes them to a pipe nobody drains, and no command is left polling the
    store the driver reads. One at a time for the same reason. Stops early
    once `until` says the driver already holds a frame, and returns how many
    steers the store took.
    """
    _deaf_report(runs_env, run_id)
    stored = len(_steer_rows(runs_env, run_id))
    for index in range(count):
        if until is not None and until():
            break
        steer = _spawn_cli(runs_env, _steer_args(runs_env, run_id, f"{P2}-{index}"))
        deadline = time.monotonic() + STEER_STORE_SECONDS
        try:
            while True:
                # Whether it has exited is read before the rows: the other
                # order could miss a row this command wrote on its way out.
                ended = steer.poll() is not None
                if len(_steer_rows(runs_env, run_id)) > stored:
                    break
                # A turn that has ended takes no more steers, so that is
                # where this stops, and the test asserts how it ended. Any
                # other refusal means the run broke for a reason this test is
                # not about, and the command's own words say which.
                if ended or time.monotonic() >= deadline:
                    assert ended, (
                        f"steer {index} neither stored a row nor ended in "
                        f"{STEER_STORE_SECONDS} s"
                    )
                    said = _finish_cli(steer)
                    assert json.loads(said.stdout).get("error") in TURN_OVER_CODES, (
                        _cli_output(said)
                    )
                    return stored
                time.sleep(0.02)
        finally:
            _end_cli_if_running(steer)
        stored += 1
    return stored


def _queued_write(observer: Path) -> float | None:
    """When the driver first held a frame the worker had not accepted."""
    for line in _observer_lines(observer):
        if int(str(line.get("queued", 0))) > 0:
            return float(str(line["at"]))
    return None


def _control_reads(observer: Path) -> list[tuple[float, str]]:
    return [
        (float(str(line["at"])), str(line["control"]))
        for line in _observer_lines(observer)
        if "control" in line
    ]


def test_worker_that_stops_reading_fails_unresponsive(
    runs_env: LocalRunsEnv, run_daemon
) -> None:
    """A worker that stops reading its stdin fails its own turn and nothing
    else: a second run of the same daemon completes while the first waits."""
    _start(run_daemon, runs_env)
    _seed_deaf(runs_env, requests=20)
    deaf = _start_background_run(runs_env, P1)
    _wait_for_run_state(runs_env, deaf, RUNNING)
    _unseed_marker(runs_env, DEAF_MARKER)
    second = _start_background_run(runs_env, P2)

    assert _steer_the_deaf_worker(runs_env, deaf) > 0
    _completed(runs_env, second)
    _failed_with(runs_env, deaf, "worker_unresponsive")
    assert _turn_states(_shown(runs_env, deaf)) == [
        (1, "failed", "worker_unresponsive")
    ]


def test_pending_write_never_stops_the_control_poll(
    runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A frame waiting for a deaf worker never stops the driver from reading
    what the operator asked for: an interrupt and a stop committed while the
    write waits are each read within 200 ms, the reads keep coming, and the turn
    ends on the write deadline with both commands saying so.

    The driver holds that deadline until this test releases it, so the write
    waits for as long as committing two commands takes here and the turn ends
    on the release. Reading a command late is then the one thing that fails
    this, whatever else the host is running."""
    observer = tmp_path / "log-worker-writes.jsonl"
    release = tmp_path / "release-write-deadline"
    _start(
        run_daemon,
        runs_env,
        launcher=_fault_launcher("log_worker_writes", observer, release),
    )
    _seed_deaf(runs_env, requests=20)
    run_id = _start_background_run(runs_env, P1)
    shown = _wait_for_run_state(runs_env, run_id, RUNNING | TERMINAL_RUN_STATES)
    assert shown["state"] == "running", _turn_states(shown)

    _steer_the_deaf_worker(
        runs_env, run_id, until=lambda: _queued_write(observer) is not None
    )
    blocked = _queued_write(observer)
    assert blocked is not None, "no write ever waited for the worker"

    time.sleep(COMMIT_DELAY_SECONDS)
    interrupt = _spawn_interrupt(runs_env, run_id)
    interrupt_committed = time.time()
    try:
        time.sleep(COMMIT_DELAY_SECONDS)
        stop = _spawn_stop(runs_env, run_id)
        stop_committed = time.time()
        try:
            # Both commands are in, so the frame may run out its deadline.
            release.write_text("go\n", encoding="utf-8")
            released = time.time()
            _failed_with(runs_env, run_id, "worker_unresponsive")
            settled = time.time()
            stopped = _finish_cli(stop)
        finally:
            _end_cli_if_running(stop)
        interrupted = _finish_cli(interrupt)
    finally:
        _end_cli_if_running(interrupt)

    assert stopped.returncode == 1, _cli_output(stopped)
    assert json.loads(stopped.stdout)["error"] == "worker_unresponsive", stopped.stdout
    assert interrupted.returncode == 1, _cli_output(interrupted)
    assert json.loads(interrupted.stdout)["error"] == "worker_unresponsive", (
        interrupted.stdout
    )
    assert settled - released < (WRITE_DEADLINE_SECONDS + 1.0 + MARGIN_SECONDS), (
        settled - released
    )

    reads = _control_reads(observer)
    interrupts = [at for at, control in reads if control == "interrupt"]
    stops = [at for at, control in reads if control == "stop"]
    assert interrupts and min(interrupts) <= interrupt_committed + 0.2, (
        interrupt_committed,
        interrupts,
    )
    assert stops and min(stops) <= stop_committed + 0.2, (stop_committed, stops)
    waiting = [at for at, _ in reads if blocked <= at <= min(stops)]
    gaps = [later - earlier for earlier, later in pairwise(waiting)]
    assert waiting and max(gaps, default=0.0) <= 1.0, gaps
