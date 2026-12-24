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
            record(json.loads(line))
            emit("message", text="steer received")


if __name__ == "__main__":
    main()
