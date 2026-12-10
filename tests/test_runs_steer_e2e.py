"""`romper run steer` sends more input to the turn that is running.

The command stores a pending steer and waits. The run's driver claims it,
which clears its text, and only then writes `turn/steer` to the same worker
process; the worker's reply settles it delivered or rejected. A steer the
turn ends without answering is rejected when the turn settles.
"""

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

import pytest

import romper.runs
from romper.runs.audit import digest_text

P1 = "SYNTHETIC-STEER-FIRST-PROMPT"
P2 = "SYNTHETIC-STEER-SECOND-PROMPT"
FIXTURE = Path(romper.runs.__file__).with_name("_codex_fixture.py")
GATE_MARKER = "fixture-gate.txt"
GATE_RELEASE = "fixture-release.txt"
STEERS_LOG = "fixture-steers.jsonl"
STEER_REJECT = "fixture-steer-reject.txt"
STEER_SILENT = "fixture-steer-silent.txt"
FRAME_TIMEOUT_SECONDS = 10.0


class _Fixture:
    """The fixture worker driven by hand over its stdin and stdout."""

    def __init__(self, worktree: Path, home: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(FIXTURE)],
            cwd=worktree,
            env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert self.proc.stdout is not None
        self._selector = selectors.DefaultSelector()
        self._selector.register(self.proc.stdout, selectors.EVENT_READ)
        self._buf = b""

    def send(self, frame: dict[str, object]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def read(self, timeout: float = FRAME_TIMEOUT_SECONDS) -> dict[str, object] | None:
        """The next frame, or None when none arrives in time."""
        assert self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._selector.select(remaining):
                return None
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                return None
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        frame: dict[str, object] = json.loads(line)
        return frame

    def until(self, match: dict[str, object]) -> dict[str, object]:
        """Read frames until one carries every field of `match`."""
        while True:
            frame = self.read()
            assert frame is not None, f"no frame matched {match}"
            if match.items() <= frame.items():
                return frame

    def close(self) -> int:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=FRAME_TIMEOUT_SECONDS)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self._selector.close()
            assert self.proc.stdout is not None
            self.proc.stdout.close()


def _request(req_id: int, method: str, params: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def _text(prompt: str) -> list[dict[str, object]]:
    return [{"type": "text", "text": f"sha256:{digest_text(prompt)['sha256']}"}]


@pytest.mark.parametrize("mode", ("answer", "reject", "silent"))
def test_fixture_answers_steers_of_a_gated_turn(tmp_path: Path, mode: str) -> None:
    """The fixture's steer modes: while a gated turn waits, each turn/steer is
    logged with its digest and the worker's pid, then answered with the turn
    id, refused as a turn mismatch, or left without a reply."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / GATE_MARKER).write_text("gate\n", encoding="utf-8")
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    if mode == "reject":
        (worktree / STEER_REJECT).write_text("1\n", encoding="utf-8")
    if mode == "silent":
        (worktree / STEER_SILENT).write_text("1\n", encoding="utf-8")
    fixture = _Fixture(worktree, home)
    try:
        fixture.send(_request(1, "initialize", {"clientInfo": {"name": "t"}}))
        fixture.until({"id": 1})
        fixture.send({"jsonrpc": "2.0", "method": "initialized"})
        fixture.send(_request(2, "thread/start", {}))
        thread = fixture.until({"id": 2})["result"]["thread"]["id"]
        fixture.send(
            _request(3, "turn/start", {"threadId": thread, "input": _text(P1)})
        )
        started = fixture.until({"method": "turn/started"})
        turn_id = started["params"]["turn"]["id"]
        fixture.until({"method": "item/completed"})

        fixture.send(
            _request(
                10,
                "turn/steer",
                {"threadId": thread, "expectedTurnId": turn_id, "input": _text(P2)},
            )
        )
        if mode == "silent":
            assert fixture.read(timeout=0.5) is None
        else:
            reply = fixture.until({"id": 10})
            if mode == "answer":
                assert reply["result"] == {"turnId": turn_id}, reply
            else:
                assert reply["error"]["code"] == -32600, reply
        [logged] = [
            json.loads(line)
            for line in (worktree / STEERS_LOG).read_text("utf-8").splitlines()
        ]
        assert logged == {
            "expected_turn_id": turn_id,
            "input_sha256": digest_text(P2)["sha256"],
            "pid": fixture.proc.pid,
        }, logged

        (worktree / GATE_RELEASE).write_text("go\n", encoding="utf-8")
        completed = fixture.until({"method": "turn/completed"})
        assert completed["params"]["turn"]["status"] == "completed", completed
        fixture.until({"id": 3})
    finally:
        returncode = fixture.close()
    assert returncode == 0
