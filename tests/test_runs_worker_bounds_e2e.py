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
from pathlib import Path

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
    try:
        fixture.start_turn(P1)
        fixture.until({"method": "turn/started"})
        while True:
            frame = fixture.frame()
            if frame.get("method") == "turn/completed":
                break
            params = frame.get("params")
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
    assert {entry[2] for entry in completed_commands} == {"o" * 32}, seen
    assert _flood_report(worktree) | {"pid": 0} == {
        "frames": 9,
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
