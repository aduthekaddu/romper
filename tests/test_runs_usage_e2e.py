"""What a turn cost reaches the usage ledger once, through the run's outbox.

The worker reports its running token totals; romper accepts an advance only
while the totals grow, keeps this turn's share on the turn row, and queues one
outbox row when the turn settles. Delivery sends that row to the ledger and
marks it delivered, so a crash in between resends the same bytes and the
ledger answers that nothing changed. Counts romper cannot trust, and a fixture
worker on a host, are skipped and never retried.
"""

import json
from pathlib import Path

from test_runs_worker_bounds_e2e import P1, _RawFixture

pytest_plugins = ["test_runs_core_e2e"]

USAGE_MARKER = "fixture-usage.json"
USAGE_REPORT = "fixture-usage-report.json"
THREAD_ID = "fixture-thread-1"
TURN_ID = "fixture-turn-1"
USAGE_METHOD = "thread/tokenUsage/updated"
# A model name the marker names, to tell it from the fixture's default.
NAMED_MODEL = "fixture-usage-model"


def _usage_worktree(tmp_path: Path, marker: dict[str, object]) -> tuple[Path, Path]:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir(mode=0o700)
    (worktree / "README.md").write_text("scratch\n", encoding="utf-8")
    (worktree / USAGE_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    return worktree, home


def _breakdown(
    *, input: int, output: int = 0, cached: int = 0, cache_write: int = 0
) -> dict[str, object]:
    """One `TokenUsageBreakdown` as the pinned protocol shapes it. `input`
    holds the cached and written parts too, as Codex's own counters do."""
    return {
        "inputTokens": input,
        "outputTokens": output,
        "cachedInputTokens": cached,
        "cacheWriteInputTokens": cache_write,
        "reasoningOutputTokens": 0,
        "totalTokens": input + output,
    }


def _open_usage_thread(fixture: _RawFixture) -> dict[str, object]:
    """Hand-drive the handshake and return the thread reply, which carries the
    model every count of the turn is recorded under."""
    fixture.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "t", "version": "0"}},
        }
    )
    fixture.until({"id": 1})
    fixture.send({"jsonrpc": "2.0", "method": "initialized"})
    fixture.send({"jsonrpc": "2.0", "id": 2, "method": "thread/start", "params": {}})
    opened = fixture.until({"id": 2})
    result = opened["result"]
    assert isinstance(result, dict), opened
    return result


def _usage_frames(fixture: _RawFixture) -> list[dict[str, object]]:
    """Every usage notification the worker sends in one turn."""
    frames = []
    while True:
        frame = fixture.frame()
        if frame.get("method") == "turn/completed":
            return frames
        if frame.get("method") == USAGE_METHOD:
            params = frame.get("params")
            assert isinstance(params, dict), frame
            frames.append(params)


def test_fixture_usage_emits_the_steps_it_names(tmp_path: Path) -> None:
    """The fixture's usage mode: one notification per step, the model the
    marker names, a repeat that sends the same totals again, a step sent as
    many times as it asks, a total the marker overrides, and a report of what
    it sent."""
    worktree, home = _usage_worktree(
        tmp_path,
        {
            "model": NAMED_MODEL,
            "steps": [
                {"last": {"input": 170, "output": 20, "cached": 40, "cache_write": 10}},
                {"last": {"input": 5, "output": 1}, "repeat": True},
                {"last": {"input": 2}, "count": 3},
                {"last": {"input": 1}, "total": {"input": 4}},
            ],
        },
    )
    fixture = _RawFixture(worktree, home, tmp_path / "stderr.log")
    try:
        opened = _open_usage_thread(fixture)
        assert opened["model"] == NAMED_MODEL, opened
        fixture.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "turn/start",
                "params": {
                    "threadId": THREAD_ID,
                    "input": [{"type": "text", "text": f"sha256:{P1}"}],
                },
            }
        )
        fixture.until({"method": "turn/started"})
        frames = _usage_frames(fixture)
    finally:
        fixture.close()

    assert [params["threadId"] for params in frames] == [THREAD_ID] * 7, frames
    assert [params["turnId"] for params in frames] == [TURN_ID] * 7, frames
    usage = [params["tokenUsage"] for params in frames]
    assert [entry["last"] for entry in usage] == [
        _breakdown(input=170, output=20, cached=40, cache_write=10),
        _breakdown(input=5, output=1),
        _breakdown(input=5, output=1),
        _breakdown(input=2),
        _breakdown(input=2),
        _breakdown(input=2),
        _breakdown(input=1),
    ], usage
    assert [entry["total"] for entry in usage] == [
        _breakdown(input=170, output=20, cached=40, cache_write=10),
        _breakdown(input=175, output=21, cached=40, cache_write=10),
        _breakdown(input=175, output=21, cached=40, cache_write=10),
        _breakdown(input=177, output=21, cached=40, cache_write=10),
        _breakdown(input=179, output=21, cached=40, cache_write=10),
        _breakdown(input=181, output=21, cached=40, cache_write=10),
        _breakdown(input=4),
    ], usage
    assert json.loads((worktree / USAGE_REPORT).read_text("utf-8")) == {
        "frames": 7,
        "total": {"input": 4, "output": 0, "cached": 0, "cache_write": 0},
    }
