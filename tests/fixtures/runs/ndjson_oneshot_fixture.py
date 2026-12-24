#!/usr/bin/python3
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path


def emit(kind, **data):
    print(json.dumps({"type": kind, **data}), flush=True)


def read_regular(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    parent = os.open("/", flags | os.O_DIRECTORY)
    try:
        parts = Path(path).parts[1:]
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        with os.fdopen(os.open(parts[-1], flags, dir_fd=parent), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("expected a regular file")
            return stream.read(262144)
    finally:
        os.close(parent)


def inspect_worker(pid, prompt_file):
    marker = sys.stdin.buffer.read()
    paths = (f"/proc/{pid}/cmdline", f"/proc/{pid}/environ", prompt_file)
    print(json.dumps([marker in read_regular(path) for path in paths]))


def main():
    prompt_file, session = sys.argv[1:3]
    prompt = Path(prompt_file).read_bytes()
    if prompt == b"silent":
        # A worker that did some work and never wrote a frame.
        Path("silent.txt").write_text("SILENT\n")
        time.sleep(60)
        return
    if prompt != b"late session":
        emit(
            "session",
            id="different-id"
            if prompt == b"different session"
            else session or "ndjson-session-42",
        )
    if prompt == b"malformed":
        print("{not valid JSON}", flush=True)
        return

    record = {
        "prompt_sha256": hashlib.sha256(prompt).hexdigest(),
        "session_arg": session,
        "process": [
            os.stat("/proc/self/ns/pid").st_ino,
            read_regular(f"/proc/{os.getpid()}/stat")
            .rsplit(b")", 1)[1]
            .split()[19]
            .decode(),
        ],
    }
    if prompt.startswith(b"SYNTHETIC-ARGV"):
        inspected = subprocess.run(
            [sys.executable, __file__, "--inspect", str(os.getpid()), prompt_file],
            input=prompt,
            capture_output=True,
            check=True,
            timeout=5,
        )
        record["prompt_locations"] = json.loads(inspected.stdout)
    with Path("ndjson-turns.jsonl").open("a", encoding="utf-8") as output:
        print(json.dumps(record), file=output)
    if prompt == b"hold":
        deadline = time.monotonic() + 20
        while not Path("fixture-release.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    Path("answer.txt").write_text("NDJSON snapshot\n")
    emit("message", text="NDJSON answer")
    if prompt == b"late session":
        emit("session", id="ndjson-session-42")
    emit("done", outcome="completed")


if __name__ == "__main__":
    if sys.argv[1] == "--inspect":
        inspect_worker(*sys.argv[2:])
    else:
        main()
