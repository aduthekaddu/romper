"""What the store writes in an event payload, and what it reads for a page.

These tests drive the real store in a private local root, as
`tests/test_runs_transitions.py` does, and read back the events a run holds
and the statements one read runs.
"""

import sqlite3
from pathlib import Path

import pytest
from test_runs_transitions import AT, PROMPT, _create, _store

from romper.runs import RunError
from romper.runs import store as store_module
from romper.runs.audit import digest_text
from romper.runs.store import RunStore
from romper.runs.transitions import Action

SECOND_PROMPT = "SYNTHETIC-STORE-SECOND-PROMPT"


def _running(runs: RunStore, layout, run_id: str) -> int:
    """A run with its first turn running, which is what a second turn queues
    behind."""
    turn_id = _create(runs, layout, run_id)
    assert runs.claim_run(run_id) is not None
    runs.mark_worktree_ready(run_id)
    runs.mark_running(
        run_id=run_id,
        turn_id=turn_id,
        turn_seq=1,
        delivery="initial",
        started_at=AT,
        base_sha="0" * 40,
        message_at=AT,
        prompt_digest=digest_text(PROMPT),
    )
    return turn_id


def _payloads(runs: RunStore, run_id: str, event_type: str) -> list[dict[str, object]]:
    return [
        dict(event["payload"])
        for event in runs.show_run(run_id)["events"]
        if event["type"] == event_type
    ]


def test_every_queued_event_names_its_turn(tmp_path: Path) -> None:
    """Every event payload carries the seq of the turn it belongs to, so a
    client can map an event to a turn it has read. The event row names a turn
    id, which no reply exposes (3C-A2-3)."""
    layout, runs = _store(tmp_path)
    run_id = "storequeuedturnseq"

    turn_id = _running(runs, layout, run_id)
    runs.settle_background_run(
        run_id=run_id,
        turn_id=turn_id,
        revision_sha="1" * 40,
        tree_sha="2" * 40,
        finished_at=AT,
    )
    runs.queue_turn(
        run_id=run_id,
        action=Action.RESUME,
        prompt=SECOND_PROMPT,
        prompt_digest=digest_text(SECOND_PROMPT),
        created_at=AT,
    )

    assert [
        payload.get("turn_seq") for payload in _payloads(runs, run_id, "run.queued")
    ] == [1, 2]


def _statements(monkeypatch, call) -> list[str]:
    """Every SQL statement the store's read connections run during `call`."""
    seen: list[str] = []
    original = store_module._open_committed_read_tx

    def traced(path: Path) -> sqlite3.Connection:
        conn = original(path)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(store_module, "_open_committed_read_tx", traced)
    try:
        call()
    finally:
        monkeypatch.undo()
    return seen


def test_an_events_page_reads_no_turn(tmp_path: Path, monkeypatch) -> None:
    """An events page reads events alone. A stream asks for a page on every
    tick, so reading every turn and every steer of the run for it is a cost
    that repeats per tick per stream (3C-A2-4). `show` reads them, because its
    reply carries them."""
    layout, runs = _store(tmp_path)
    run_id = "storeeventspagereads"
    _running(runs, layout, run_id)

    page = _statements(monkeypatch, lambda: runs.events_page(run_id, limit=1))
    shown = _statements(monkeypatch, lambda: runs.show_run(run_id))

    assert [statement for statement in page if "FROM turns" in statement] == []
    assert [statement for statement in page if "FROM steers" in statement] == []
    assert [statement for statement in page if "FROM events" in statement] != []
    assert [statement for statement in shown if "FROM turns" in statement] != []
    assert [statement for statement in shown if "FROM steers" in statement] != []


def test_usage_is_refused_after_the_turn_settled(tmp_path: Path) -> None:
    """The settle queues this turn's counts for the outbox, so counts written
    after it would never be sent. The write is refused and the row keeps what
    the turn reported while it ran (3C-A2-2)."""
    layout, runs = _store(tmp_path)
    run_id = "storeusageafterthesettle"
    turn_id = _running(runs, layout, run_id)
    runs.record_turn_usage(
        run_id=run_id,
        turn_id=turn_id,
        state="counting",
        model="fixture",
        counts=(1, 2, 3, 4),
        created_at=AT,
        event=None,
    )
    runs.settle_background_run(
        run_id=run_id,
        turn_id=turn_id,
        revision_sha="1" * 40,
        tree_sha="2" * 40,
        finished_at=AT,
    )

    with pytest.raises(RunError) as refusal:
        runs.record_turn_usage(
            run_id=run_id,
            turn_id=turn_id,
            state="counting",
            model="fixture",
            counts=(9, 9, 9, 9),
            created_at=AT,
            event=None,
        )

    assert refusal.value.code == "store_unavailable"
    [turn] = runs.show_run(run_id)["turns"]
    assert turn["usage"]["input"] == 1, turn
