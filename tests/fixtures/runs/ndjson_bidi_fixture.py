#!/usr/bin/python3
import hashlib
import json
import select
import signal
import sys
import time
from pathlib import Path


def emit(kind, **data):
    print(json.dumps({"type": kind, **data}), flush=True)


def record(frame):
    assert frame["type"] == "user"
    assert frame["message"]["role"] == "user"
    text = frame["message"]["content"]
    with Path("ndjson-stdin.jsonl").open("a", encoding="utf-8") as stream:
        print(
            json.dumps({"sha256": hashlib.sha256(text.encode()).hexdigest()}),
            file=stream,
        )
    return text


def interrupted(_signal, _frame):
    Path("ndjson-sigint.txt").write_text("SIGINT\n")
    emit("done", outcome="interrupted")
    raise SystemExit(0)


def main():
    signal.signal(signal.SIGINT, interrupted)
    prompt = record(json.loads(sys.stdin.readline()))
    emit("session", id="ndjson-bidi-session")
    if prompt == "finish before reading":
        # More than a pipe holds, so romper is still writing when this turn ends.
        select.select([sys.stdin], [], [], 40)
        emit("done", outcome="completed")
        # Longer than the wait for a worker with no more input to exit.
        time.sleep(3)
        record(json.loads(sys.stdin.readline()))
        emit("session", id="ndjson-bidi-session")
        emit("message", text="second answer")
        emit("done", outcome="completed")
        return
    if prompt == "report a failure":
        Path("failed.txt").write_text("FAILED\n")
        emit("done", outcome="failed")
        return
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if Path("fixture-release.txt").exists():
            emit("done", outcome="completed")
            return
        if prompt == "deaf":
            time.sleep(0.05)
            continue
        if select.select([sys.stdin], [], [], 0.05)[0]:
            line = sys.stdin.readline()
            if not line:
                return
            text = record(json.loads(line))
            emit("message", text="steer received")
            if text.startswith("second turn"):
                # What Claude Code does with a message it reads during its last
                # model call: it ends the turn it was in, then opens another.
                emit("done", outcome="completed")
                # Long enough for the wait for this worker's exit to begin.
                time.sleep(0.5)
                emit("session", id="ndjson-bidi-session")
                time.sleep(4)
                emit("message", text="second answer")
                if text == "second turn":
                    emit("done", outcome="completed")
                    # A worker needs a moment to exit, and has it once a turn.
                    time.sleep(0.5)
                return


if __name__ == "__main__":
    main()
