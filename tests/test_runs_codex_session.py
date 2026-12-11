"""One turn read from a scripted worker, frame by frame.

These tests drive `CodexFixtureSession.run_turn` against a worker whose every
frame and pause the test writes, so a read bound, a poll and a malformed frame
are checked without a daemon, a store or a repository. The worker is a plain
script in its own session, as the launcher starts the bundled fixture, so the
reaping this session does reaches that worker's group alone.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from romper.runs import RunError
from romper.runs.audit import digest_text
from romper.runs.codex import (
    TURN_START_ID,
    CodexFixtureSession,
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


def _completed(status: str = "completed") -> list[dict[str, object]]:
    """The two frames that end a turn: the worker's notification and the reply
    to the request romper sent."""
    turn = {"id": TURN_ID, "status": status, "items": []}
    return [
        {
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"threadId": THREAD_ID, "turn": turn},
        },
        {"jsonrpc": "2.0", "id": TURN_START_ID, "result": {"turn": turn}},
    ]


def _sleep(seconds: float) -> dict[str, object]:
    return {"sleep": seconds}


def _send(frame: dict[str, object], *, flush: bool = True) -> dict[str, object]:
    return {"frame": frame, "flush": flush}


class _ScriptedWorker:
    """A worker process whose whole turn the test wrote, wrapped in the
    session that reads it."""

    def __init__(self, tmp_path: Path, steps: list[dict[str, object]]) -> None:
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
        self.session = CodexFixtureSession(
            proc=self.proc,
            reader=_FrameReader(self.proc.stdout.fileno()),
            writer=_FrameWriter(self.proc.stdin),
            thread_id=THREAD_ID,
        )

    def close(self) -> None:
        self.session.close()
        self._stderr.close()


@pytest.fixture
def scripted_worker(tmp_path: Path):
    workers: list[_ScriptedWorker] = []

    def start(steps: list[dict[str, object]]) -> _ScriptedWorker:
        directory = tmp_path / f"worker-{len(workers)}"
        directory.mkdir()
        worker = _ScriptedWorker(directory, steps)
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
    idle_timeout: float = 0.5,
    turn_timeout: float | None = 30.0,
    check_egress=None,
) -> TurnOutcome:
    def on_event(event_type: str, payload: dict[str, object]) -> None:
        if events is not None:
            events.append((event_type, payload))

    return worker.session.run_turn(
        prompt_digest=digest_text("scripted prompt"),
        on_event=on_event,
        check_egress=check_egress,
        idle_timeout=idle_timeout,
        turn_timeout=turn_timeout,
    )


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
