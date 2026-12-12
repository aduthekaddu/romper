"""One turn read from a scripted worker, frame by frame.

These tests drive `CodexSession.run_turn` against a worker whose every
frame and pause the test writes, so a read bound, a poll and a malformed frame
are checked without a daemon, a store or a repository. The worker is a plain
script in its own session, as the launcher starts the bundled fixture, so the
reaping this session does reaches that worker's group alone.
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_runs_store_reads import _running
from test_runs_transitions import _store

from romper.runs import RunError
from romper.runs.adapters import stdio
from romper.runs.adapters.codex import (
    TURN_START_ID,
    CodexSession,
    _FrameReader,
    _FrameWriter,
)
from romper.runs.transitions import TurnOutcome

THREAD_ID = "scripted-thread-1"
TURN_ID = "scripted-turn-1"
# What a scripted worker may say in one turn, so a test that scripts a loop
# cannot leave this host writing frames.
MAX_SCRIPT_FRAMES = 4096
WORKER_SCRIPT = '''
"""A worker that answers one `turn/start` with the frames its plan names."""

import json
import sys
import time

plan = json.loads(sys.argv[1])
for line in sys.stdin:
    frame = json.loads(line)
    if frame.get("method") != "turn/start":
        continue
    for step in plan:
        if "sleep" in step:
            time.sleep(step["sleep"])
            continue
        if "raw" in step:
            # A line json.dumps could not write, given as its own bytes.
            sys.stdout.write(step["raw"] + "\\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps(step["frame"], separators=(",", ":")) + "\\n")
        if step.get("flush", True):
            sys.stdout.flush()
    sys.stdout.flush()
    break
for line in sys.stdin:
    pass
'''


def _started(turn_id: str = TURN_ID) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "turn/started",
        "params": {"threadId": THREAD_ID, "turn": {"id": turn_id}},
    }


def _message(index: int) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {
            "threadId": THREAD_ID,
            "item": {
                "type": "agentMessage",
                "id": f"scripted-item-{index}",
                "text": f"scripted {index}",
            },
        },
    }


def _item(item: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {"threadId": THREAD_ID, "item": item},
    }


def _file_change(*paths: str, status: str = "completed") -> dict[str, object]:
    return _item(
        {
            "type": "fileChange",
            "id": "scripted-patch",
            "status": status,
            "changes": [
                {"path": path, "kind": {"type": "add"}, "diff": "+a\n"}
                for path in paths
            ],
        }
    )


def _completed(
    status: str = "completed", turn_id: str = TURN_ID
) -> list[dict[str, object]]:
    """The two frames that end a turn: the worker's notification and the reply
    to the request romper sent."""
    turn = {"id": turn_id, "status": status, "items": []}
    return [
        {
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"threadId": THREAD_ID, "turn": turn},
        },
        {"jsonrpc": "2.0", "id": TURN_START_ID, "result": {"turn": turn}},
    ]


def _one_turn(*frames: dict[str, object]) -> list[dict[str, object]]:
    """A whole turn the worker writes at once: it starts, says what the test
    names, and completes."""
    return [
        _send(_started(), flush=False),
        *(_send(frame, flush=False) for frame in frames),
        *(_send(frame, flush=False) for frame in _completed()),
    ]


def _sleep(seconds: float) -> dict[str, object]:
    return {"sleep": seconds}


def _send(frame: dict[str, object], *, flush: bool = True) -> dict[str, object]:
    return {"frame": frame, "flush": flush}


class _ScriptedWorker:
    """A worker process whose whole turn the test wrote, wrapped in the
    session that reads it."""

    def __init__(
        self, tmp_path: Path, steps: list[dict[str, object]], *, sandboxed_codex: bool
    ) -> None:
        assert len(steps) <= MAX_SCRIPT_FRAMES
        script = tmp_path / "scripted_worker.py"
        script.write_text(WORKER_SCRIPT, encoding="utf-8")
        self.stderr_path = tmp_path / "scripted_worker.err"
        self._stderr = self.stderr_path.open("wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(script), json.dumps(steps)],
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            # Its own session, so the group this session signals holds this
            # worker alone and never the test runner.
            start_new_session=True,
        )
        assert self.proc.stdout is not None and self.proc.stdin is not None
        self.session = CodexSession(
            proc=self.proc,
            reader=_FrameReader(self.proc.stdout.fileno()),
            writer=_FrameWriter(self.proc.stdin),
            thread_id=THREAD_ID,
            sandboxed_codex=sandboxed_codex,
        )

    def close(self) -> None:
        self.session.close()
        self._stderr.close()


@pytest.fixture
def scripted_worker(tmp_path: Path):
    workers: list[_ScriptedWorker] = []

    def start(
        steps: list[dict[str, object]], *, sandboxed_codex: bool = False
    ) -> _ScriptedWorker:
        directory = tmp_path / f"worker-{len(workers)}"
        directory.mkdir()
        worker = _ScriptedWorker(directory, steps, sandboxed_codex=sandboxed_codex)
        workers.append(worker)
        return worker

    try:
        yield start
    finally:
        for worker in workers:
            worker.close()


def _run(
    worker: _ScriptedWorker,
    *,
    events: list[tuple[str, dict[str, object]]] | None = None,
    requests: list[dict[str, object]] | None = None,
    idle_timeout: float = 0.5,
    turn_timeout: float | None = 30.0,
    check_egress=None,
) -> TurnOutcome:
    def on_event(event_type: str, payload: dict[str, object]) -> None:
        if events is not None:
            events.append((event_type, payload))

    def on_request(payload: dict[str, object]) -> None:
        if requests is not None:
            requests.append(payload)

    return worker.session.run_turn(
        prompt="scripted prompt",
        on_event=on_event,
        on_request=on_request,
        check_egress=check_egress,
        idle_timeout=idle_timeout,
        turn_timeout=turn_timeout,
    )


def test_a_held_worker_polls_every_100_ms(monkeypatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(stdio, "time", SimpleNamespace(monotonic=lambda: clock.now))
    read_fd, write_fd = os.pipe()
    reader = _FrameReader(read_fd)
    polls: list[float] = []

    def wait(timeout: float) -> list:
        clock.now += timeout
        return []

    def poll() -> bool:
        polls.append(clock.now)
        return len(polls) == 3

    try:
        monkeypatch.setattr(reader._selector, "select", wait)
        assert reader.read_frame(1.0, on_poll=poll) is None
    finally:
        reader.close()
        os.close(read_fd)
        os.close(write_fd)
    assert polls == pytest.approx([0.1, 0.2, 0.3])


def test_a_held_turn_opens_one_store_connection_per_poll(
    scripted_worker, tmp_path: Path, monkeypatch
) -> None:
    worker = scripted_worker(
        [_send(_started()), _sleep(0.6), *(_send(frame) for frame in _completed())]
    )
    layout, runs = _store(tmp_path)
    run_id = "heldworkerpoll"
    original_connect = sqlite3.connect
    original_read_frame = worker.session.reader.read_frame
    connections = 0
    connections_per_poll: list[int] = []

    def connect(*args, **kwargs):
        nonlocal connections
        connections += 1
        return original_connect(*args, **kwargs)

    def read_frame(deadline, *, on_poll):
        def count_poll():
            before = connections
            result = on_poll()
            connections_per_poll.append(connections - before)
            return result

        return original_read_frame(deadline, on_poll=count_poll)

    try:
        _running(runs, layout, run_id)
        monkeypatch.setattr(sqlite3, "connect", connect)
        monkeypatch.setattr(worker.session.reader, "read_frame", read_frame)
        outcome = worker.session.run_turn(
            prompt="scripted prompt",
            on_event=lambda *_: None,
            read_control=lambda: runs.read_control(run_id),
            claim_steer=lambda seq: runs.claim_steer(run_id=run_id, seq=seq),
        )
    finally:
        layout.close()

    assert outcome is TurnOutcome.COMPLETED
    assert len(connections_per_poll) >= 2
    assert set(connections_per_poll) == {1}, connections_per_poll


def test_a_reporting_worker_runs_past_the_idle_bound(scripted_worker) -> None:
    """The read bound is how long the worker may say nothing, not how long the
    turn may run: `[runs] turn_timeout` is the turn's own bound, and a worker
    that keeps reporting runs until it (3C-B-8).

    The scripted worker reports four times, each pause inside the idle bound
    and the whole turn well past it.
    """
    steps = [_send(_started())]
    for index in range(4):
        steps.extend([_sleep(0.3), _send(_message(index))])
    steps.extend(_send(frame) for frame in _completed())
    worker = scripted_worker(steps)
    events: list[tuple[str, dict[str, object]]] = []

    started = time.monotonic()
    outcome = _run(worker, events=events, idle_timeout=0.5, turn_timeout=30.0)

    assert outcome is TurnOutcome.COMPLETED
    assert time.monotonic() - started > 1.0
    assert [event for event, _ in events] == ["message.assistant"] * 4


def test_a_silent_worker_fails_at_the_idle_bound(scripted_worker) -> None:
    """The idle bound still holds: a worker that says nothing for longer than
    it fails the turn, whatever `[runs] turn_timeout` allows."""
    worker = scripted_worker([_send(_started()), _sleep(5.0)])

    with pytest.raises(RunError) as failure:
        _run(worker, idle_timeout=0.3, turn_timeout=30.0)

    assert failure.value.code == "worker_timeout"


@pytest.mark.parametrize(
    ("item", "code"),
    [
        (
            {
                "type": "commandExecution",
                "id": "scripted-command",
                "command": "true",
                "status": [],
                "aggregatedOutput": "out",
            },
            "worker_protocol_error",
        ),
        (
            {
                "type": "fileChange",
                "id": "scripted-patch",
                "status": {},
                "changes": [
                    {"path": "a.txt", "kind": {"type": "add"}, "diff": "+a\n"},
                ],
            },
            "worker_failed",
        ),
    ],
    ids=["command", "patch"],
)
def test_an_items_status_that_is_no_string_fails_the_turn(
    scripted_worker, item, code
) -> None:
    """An item's status is read where it enters, so a list or an object there
    ends the turn with the code that path reports, instead of raising a
    TypeError the driver reads as a failed run (3C-B-10)."""
    worker = scripted_worker(_one_turn(_item(item)))

    with pytest.raises(RunError) as failure:
        _run(worker)

    assert failure.value.code == code


@pytest.mark.parametrize(
    "body",
    [
        '{"n":' + "1" * 5000 + "}",
        "[" * 15_000 + "]" * 15_000,
    ],
    ids=["a number past the parser", "nesting past the parser"],
)
def test_a_line_the_json_parser_cannot_read_fails_the_turn(
    scripted_worker, body: str
) -> None:
    """A frame's bytes are the worker's own, and inside the line bound they can
    still be JSON no parser builds a value from: a number of thousands of
    digits, or nesting deeper than the parser walks. Both end the turn
    `worker_protocol_error`, where an uncaught ValueError or RecursionError
    would reach the daemon as a failed run and a traceback (3C-B-10)."""
    worker = scripted_worker(
        [
            _send(_started(), flush=False),
            {"raw": body},
            *(_send(frame, flush=False) for frame in _completed()),
        ]
    )

    with pytest.raises(RunError) as failure:
        _run(worker)

    assert failure.value.code == "worker_protocol_error"


def test_a_second_turn_started_fails_the_turn(scripted_worker) -> None:
    """One turn has one id. A worker that reports a second start would move
    the turn romper's interrupt names, so it ends the turn
    `worker_protocol_error` (3C-B-6)."""
    other = "scripted-turn-2"
    worker = scripted_worker(
        [
            _send(_started(), flush=False),
            _send(_started(other), flush=False),
            *(_send(frame, flush=False) for frame in _completed(turn_id=other)),
        ]
    )

    with pytest.raises(RunError) as failure:
        _run(worker)

    assert failure.value.code == "worker_protocol_error"


def test_the_egress_rules_are_checked_while_frames_keep_arriving(
    scripted_worker,
) -> None:
    """The check that this worker's traffic is still judged by romper's own
    rules runs from the frame loop, so a worker that leaves the reader no idle
    moment cannot postpone it (3C-B-7)."""
    worker = scripted_worker(_one_turn(*(_message(index) for index in range(50))))
    events: list[tuple[str, dict[str, object]]] = []
    checks = 0

    def check_egress() -> None:
        nonlocal checks
        checks += 1
        raise RunError("egress_changed", "the rules are not the ones romper wrote")

    with pytest.raises(RunError) as failure:
        _run(worker, events=events, check_egress=check_egress)

    assert (failure.value.code, checks) == ("egress_changed", 1)
    assert events == []


@pytest.mark.parametrize(
    "method",
    ["x" * 2000, "SYNTHETIC-SECRET sk-0123456789 in a method"],
    ids=["long", "text"],
)
def test_a_request_record_keeps_no_text_of_the_workers_own(
    scripted_worker, method
) -> None:
    """A worker names the method of every request it sends, and romper records
    it. Only a method-shaped name is kept, so that key cannot carry a frame of
    the worker's own text into the event store (3C-B-3), and the error that
    ends the turn keeps no more of it than the record does (FC-5)."""
    worker = scripted_worker(
        [
            _send(_started(), flush=False),
            _send({"jsonrpc": "2.0", "id": 7, "method": method, "params": {}}),
        ]
    )
    requests: list[dict[str, object]] = []

    with pytest.raises(RunError) as failure:
        _run(worker, requests=requests)

    assert failure.value.code == "approval_refused"
    assert method not in str(failure.value)
    assert [record["method"] for record in requests] == ["unknown"]


@pytest.mark.parametrize(
    ("path", "reported"),
    [
        ("/work/./x", "x"),
        ("/work/sub/../x", "x"),
        ("/work/../tmp/x", None),
        ("/work/x", "x"),
        ("/workx/y", None),
        ("/work/../etc/passwd", None),
        ("/tmp/x", None),
        ("//work/x", "x"),
    ],
)
def test_sandboxed_patch_reports_checkout_paths_and_counts_skips(
    scripted_worker, path, reported
):
    worker = scripted_worker(_one_turn(_file_change(path)), sandboxed_codex=True)
    events: list[tuple[str, dict[str, object]]] = []

    assert _run(worker, events=events) is TurnOutcome.COMPLETED

    expected = (
        []
        if reported is None
        else [("file.changed", {"path": reported, "status": "added"})]
    )
    assert events == expected
    assert worker.session.paths_skipped == (1 if reported is None else 0)


@pytest.mark.parametrize("status", ["failed", "declined"])
def test_a_patch_that_was_not_applied_counts_no_skipped_path(scripted_worker, status):
    """The skip count says how many paths of applied patches fell outside the
    checkout. A patch that failed or was declined changed nothing, so its
    paths are neither events nor skips."""
    worker = scripted_worker(
        _one_turn(_file_change("/tmp/x", status=status)), sandboxed_codex=True
    )
    events: list[tuple[str, dict[str, object]]] = []

    assert _run(worker, events=events) is TurnOutcome.COMPLETED

    assert events == []
    assert worker.session.paths_skipped == 0


def test_a_refused_patch_counts_no_skipped_path(scripted_worker):
    """A patch with one path romper refuses ends the turn, and the paths
    before it in the same patch count for nothing either."""
    worker = scripted_worker(
        _one_turn(_file_change("/tmp/x", "/work/.git/config")), sandboxed_codex=True
    )

    with pytest.raises(RunError, match="invalid fileChange path"):
        _run(worker)

    assert worker.session.paths_skipped == 0


@pytest.mark.parametrize("path", ["/work", "/work/"])
def test_sandboxed_patch_refuses_checkout_root(scripted_worker, path):
    worker = scripted_worker(_one_turn(_file_change(path)), sandboxed_codex=True)

    with pytest.raises(
        RunError, match="^codex worker emitted invalid fileChange path$"
    ) as failure:
        _run(worker)

    assert failure.value.code == "worker_failed"


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("a\x00b", id="nul"),
        pytest.param("/work/a\nb", id="newline"),
        pytest.param("/work/a\x1fb", id="unit-separator"),
        pytest.param("/work/a\x7fb", id="del"),
        pytest.param("/work/a\x00/../x", id="control-in-collapsed-component"),
        pytest.param("/tmp/a\x7fb", id="control-outside-checkout"),
        pytest.param("é" * 2048 + "x", id="over-4096-utf8-bytes"),
        pytest.param("/work/" + "é" * 2045 + "x", id="over-4096-absolute-path-bytes"),
        pytest.param("/work/a\ud800b", id="not-utf8"),
        pytest.param("/work/.git/config", id="git-dir"),
        pytest.param("/work/sub/.GIT/x", id="git-dir-any-case"),
    ],
)
def test_patch_refuses_invalid_path_text(scripted_worker, path):
    worker = scripted_worker(_one_turn(_file_change(path)), sandboxed_codex=True)
    events: list[tuple[str, dict[str, object]]] = []

    with pytest.raises(RunError, match="invalid fileChange path") as failure:
        _run(worker, events=events)

    assert failure.value.code == "worker_failed"
    assert events == []


def test_sandboxed_patch_accepts_a_path_of_4096_utf8_bytes(scripted_worker):
    path = "é" * 2045
    worker = scripted_worker(
        _one_turn(_file_change(f"/work/{path}")), sandboxed_codex=True
    )
    events: list[tuple[str, dict[str, object]]] = []

    assert _run(worker, events=events) is TurnOutcome.COMPLETED
    assert events == [("file.changed", {"path": path, "status": "added"})]
