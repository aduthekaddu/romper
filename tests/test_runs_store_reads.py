"""What the store writes in an event payload, and what it reads for a page.

These tests drive the real store in a private local root, as
`tests/test_runs_transitions.py` does, and read back the events a run holds
and the statements one read runs.
"""

import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from test_runs_transitions import AT, PROMPT, _create, _store

from romper.runs import AgentConfig, RunError, RunsConfig, daemon, driver, usage
from romper.runs import store as store_module
from romper.runs.adapters import ADAPTERS
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.store import RunStore
from romper.runs.transitions import Action, Control

SECOND_PROMPT = "SYNTHETIC-STORE-SECOND-PROMPT"


def test_an_idle_daemon_opens_one_connection_per_poll(tmp_path: Path, monkeypatch):
    layout, runs = _store(tmp_path)
    shutdown = daemon.Shutdown(60.0)
    original_connect = sqlite3.connect
    connections = 0
    poll_totals: list[int] = []

    def connect(*args, **kwargs):
        nonlocal connections
        connections += 1
        return original_connect(*args, **kwargs)

    def sleep(_seconds: float) -> None:
        poll_totals.append(connections)
        if len(poll_totals) == 2:
            shutdown.requested = True

    class Serving:
        def serving(self) -> bool:
            return True

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(daemon.time, "sleep", sleep)
    monkeypatch.setattr(daemon, "_notify", lambda _: None)
    try:
        daemon._claim_until_stopped(
            layout,
            runs,
            RunsAudit(layout),
            RunsConfig({}, None),
            {},
            shutdown,
            Serving(),
        )
    finally:
        layout.close()

    before, after = poll_totals
    assert after - before == 1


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


def test_one_held_worker_pass_stops_at_its_own_budget(
    tmp_path: Path, monkeypatch
) -> None:
    """One pass of the held-worker proofs is bounded as a whole.

    Each proof is bounded on its own, but the number of them is not: the
    upgrade to v5 marks every run an older store settled without proving its
    worker gone, all at once. The pass runs in the claim loop ahead of every
    claim and inside the stop's own budget, so a pass with no bound of its own
    holds both up for as many rows as there are. What one pass does not reach
    keeps its slot, which is the safe side, and the next pass a second later
    goes on from there.
    """
    layout, _ = _store(tmp_path)
    # A limit of its own: every run here holds its slot at once, which the
    # two-slot store these tests share would refuse to claim past the second.
    runs = RunStore(
        layout,
        scheduler=RunsConfig(
            repos={},
            sandbox=None,
            agents={"codex": AgentConfig("codex", max_concurrent=8)},
            max_concurrent=8,
        ),
    )
    asked: list[str] = []

    def slow_proof(
        _layout: object,
        held: store_module.HeldWorker,
        _live: set[str],
        **_kwargs: object,
    ) -> bool:
        asked.append(held.run_id)
        time.sleep(0.1)
        return True

    try:
        for index in range(6):
            run_id = f"storeheld{index}"
            turn_id = _running(runs, layout, run_id)
            runs.fail_run(
                run_id=run_id,
                turn_id=turn_id,
                reason=driver.SCOPE_UNDRAINED,
                finished_at=AT,
                worker_held=True,
            )
        held = runs.held_workers()
        assert len(held) == 6
        monkeypatch.setattr(daemon, "_worker_proven_gone", slow_proof)

        stopped_at = daemon._release_proven_workers(
            layout, runs, held, set(), seconds=0.25
        )

        assert 0 < len(asked) < len(held), asked
        # Every row the budget turned away still holds its agent's slot, and
        # the first of them is where the next pass starts.
        assert len(runs.held_workers()) == len(held) - len(asked)
        assert stopped_at == held[len(asked)].run_id
    finally:
        layout.close()


def test_the_write_that_frees_a_slot_waits_no_longer_than_the_pass_has_left(
    tmp_path: Path,
) -> None:
    """The pass's budget bounds the write that frees a slot as well.

    The write waited for the store's lock on the store's own terms, ten
    seconds, so one row whose proof was in could carry a pass that far past
    its budget while another writer held the store, and the claim loop and a
    stop's own budget waited with it. The write gets what is left of the pass
    instead, and a write that cannot finish in it leaves the slot held for the
    next pass, which is the side the pass already takes for a proof it could
    not finish.
    """
    layout, runs = _store(tmp_path)
    blocker = None
    try:
        turn_id = _running(runs, layout, "storeheldwrite")
        runs.fail_run(
            run_id="storeheldwrite",
            turn_id=turn_id,
            reason=driver.SCOPE_UNDRAINED,
            finished_at=AT,
            worker_held=True,
        )
        held = runs.held_workers()
        assert [row.run_id for row in held] == ["storeheldwrite"]
        blocker = sqlite3.connect(layout.database, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")

        started = time.monotonic()
        daemon._release_proven_workers(layout, runs, held, set(), seconds=0.5)
        took = time.monotonic() - started

        assert took < 3.0, f"the pass ran {took:.1f} s on a 0.5 s budget"
        blocker.execute("ROLLBACK")
        assert [row.run_id for row in runs.held_workers()] == ["storeheldwrite"]

        daemon._release_proven_workers(layout, runs, held, set(), seconds=0.5)
        assert runs.held_workers() == [], "with the store free the slot is freed"
    finally:
        if blocker is not None:
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")
            blocker.close()
        layout.close()


def test_clearing_a_held_runs_display_waits_no_longer_than_the_pass_has_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with a screen writes twice: the row forgets the display, then
    gives back the slot. Both writes get what is left of the pass, and one
    that cannot finish leaves the row as it was for the next pass."""
    layout, runs = _store(tmp_path)
    blocker = None
    try:
        turn_id = _running(runs, layout, "storehelddisplay")
        runs.fail_run(
            run_id="storehelddisplay",
            turn_id=turn_id,
            reason=driver.SCOPE_UNDRAINED,
            finished_at=AT,
            worker_held=True,
        )
        with sqlite3.connect(layout.database) as conn:
            conn.execute(
                "UPDATE runs SET gui = 1, display = 81, display_generation = ?",
                ("a" * 32,),
            )
        monkeypatch.setattr(driver, "display_manager", lambda: None)
        monkeypatch.setattr(driver, "_stop_display", lambda *_args, **_kwargs: True)
        held = runs.held_workers()
        blocker = sqlite3.connect(layout.database, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")

        started = time.monotonic()
        daemon._release_proven_workers(layout, runs, held, set(), seconds=0.5)
        took = time.monotonic() - started

        assert took < 3.0, f"the pass ran {took:.1f} s on a 0.5 s budget"
        blocker.execute("ROLLBACK")
        assert runs.held_workers() == held, "the row still names its display"

        daemon._release_proven_workers(layout, runs, held, set(), seconds=0.5)
        assert runs.held_workers() == []
        assert runs.named_displays() == set()
    finally:
        if blocker is not None:
            if blocker.in_transaction:
                blocker.execute("ROLLBACK")
            blocker.close()
        layout.close()


def test_a_claim_records_when_it_took_the_slot(tmp_path: Path) -> None:
    """A run holds its slot from the claim, well before its worker answers.

    Each claimed turn keeps the time of its own claim, so a later turn of the
    same run does not write over it, and a claim put back in the queue holds
    no slot and keeps no time.
    """
    layout, runs = _store(tmp_path)

    def claimed() -> list[str | None]:
        with closing(sqlite3.connect(layout.database)) as conn:
            rows = conn.execute("SELECT claimed_at FROM turns ORDER BY turn_id")
            return [row[0] for row in rows]

    try:
        _create(runs, layout, "storeclaim")
        assert claimed() == [None]
        before = datetime.now().astimezone()

        assert runs.claim_run("storeclaim") is not None

        [at] = claimed()
        assert at is not None
        assert before <= datetime.fromisoformat(at) <= datetime.now().astimezone()

        assert runs.release_claim("storeclaim")
        assert claimed() == [None]
    finally:
        layout.close()


def test_a_queued_run_that_still_names_a_display_waits_and_blocks_nobody(
    tmp_path: Path,
) -> None:
    """A run whose last display would not stop is not claimed until it does.

    A run can name one display, so a launch would fail at its acquire and leave
    the run failed with nothing to resume. It waits instead, and as with a held
    slot, no run queued behind it waits for it (3E-T-2)."""
    layout, runs = _store(tmp_path)
    with closing(layout):
        _create(runs, layout, "storedisplayleft")
        _create(runs, layout, "storebehindit")
        with closing(sqlite3.connect(layout.database)) as conn, conn:
            conn.execute(
                "UPDATE runs SET gui = 1, display = 81, display_generation = ? "
                "WHERE run_id = 'storedisplayleft'",
                ("a" * 32,),
            )

        assert runs.claim_run("storedisplayleft") is None
        assert runs.claim_run("storebehindit") is not None

        assert runs.clear_display(
            run_id="storedisplayleft", display=81, generation="a" * 32
        )
        assert runs.claim_run("storedisplayleft") is not None


def test_a_turn_never_ends_before_it_was_claimed(tmp_path: Path) -> None:
    """A clock that steps back while a launch fails writes no end before the
    claim. The claim leaves no event and no start time, so nothing the run held
    said how late it was, and a slot held from ten to eight is one a count over
    the rows' own times never sees (3E-S-2)."""
    layout, runs = _store(tmp_path)
    with closing(layout):
        turn_id = _create(runs, layout, "storeclockback")
        assert runs.claim_run("storeclockback") is not None

        # The run was created at AT and claimed now, months later.
        runs.fail_run(
            run_id="storeclockback",
            turn_id=turn_id,
            reason="worker_failed",
            finished_at=AT,
            worker_held=False,
        )

        with closing(sqlite3.connect(layout.database)) as conn:
            [(claimed, finished)] = conn.execute(
                "SELECT claimed_at, finished_at FROM turns"
            ).fetchall()
    assert datetime.fromisoformat(finished) >= datetime.fromisoformat(claimed)


def test_no_time_of_a_run_goes_back_when_the_clock_does(tmp_path: Path) -> None:
    """Every time a run's rows hold is no earlier than the ones written before
    it, whichever writer came last and whatever the clock said (3E-T-1).

    Each late time below is written with no event, so the run's last event
    does not say how late the run has got. After each one the clock is back at
    AT, months before the claim, and another writer runs.
    """
    layout, runs = _store(tmp_path)
    run_id = "storetimesorder"
    times = {
        "runs": ("created_at", "started_at", "finished_at"),
        "turns": ("created_at", "claimed_at", "started_at", "finished_at"),
        "steers": ("created_at", "settled_at"),
        "artifacts": ("created_at", "finished_at"),
        "events": ("created_at",),
    }

    def held() -> dict[tuple[str, int, str], datetime]:
        with closing(sqlite3.connect(layout.database)) as conn:
            return {
                (table, row[0], column): datetime.fromisoformat(value)
                for table, columns in times.items()
                for row in conn.execute(
                    f"SELECT rowid, {', '.join(columns)} FROM {table}"
                )
                for column, value in zip(columns, row[1:], strict=True)
                if value is not None
            }

    def recording(artifact_id: str, at: str) -> None:
        runs.insert_artifact(
            artifact_id=artifact_id,
            run_id=run_id,
            turn_id=turn_id,
            kind="recording",
            name=f"{artifact_id}.mp4",
            media_type="video/mp4",
            unit=f"romper-run-record-{artifact_id}.service",
            display=81,
            display_generation="a" * 32,
            created_at=at,
        )

    def recorded(artifact_id: str, at: str, event: dict[str, object] | None) -> None:
        assert runs.settle_artifact(
            run_id=run_id,
            artifact_id=artifact_id,
            state="failed",
            size=None,
            sha256=None,
            reason="recorder_failed",
            finished_at=at,
            event=event,
        )

    def said(at: str) -> None:
        runs.append_event(
            run_id=run_id,
            turn_id=turn_id,
            event_type="message.assistant",
            created_at=at,
            payload={},
        )

    def message(at: str) -> None:
        runs.queue_turn(
            run_id=run_id,
            action=Action.MESSAGE,
            prompt=SECOND_PROMPT,
            prompt_digest=digest_text(SECOND_PROMPT),
            created_at=at,
        )

    def steer(at: str) -> None:
        runs.request_steer(
            run_id=run_id,
            prompt=SECOND_PROMPT,
            prompt_digest=digest_text(SECOND_PROMPT),
            created_at=at,
        )

    def used(at: str) -> None:
        runs.record_turn_usage(
            run_id=run_id,
            turn_id=turn_id,
            state=usage.UsageState.COUNTING,
            model="synthetic",
            counts=(1, 1, 1, 1),
            created_at=at,
            event={},
        )

    def refused_steer(at: str) -> None:
        assert runs.claim_steer(run_id=run_id, seq=1) is not None
        runs.settle_steer(run_id=run_id, seq=1, code="steer_refused", settled_at=at)

    def settled(at: str) -> None:
        runs.settle_background_run(
            run_id=run_id,
            turn_id=turn_id,
            revision_sha="1" * 40,
            tree_sha="2" * 40,
            finished_at=at,
        )

    def late(month: int) -> str:
        return f"2099-{month:02}-01T00:00:00+00:00"

    with closing(layout):
        turn_id = _create(runs, layout, run_id)
        with closing(sqlite3.connect(layout.database)) as conn, conn:
            conn.execute("UPDATE runs SET gui = 1")
        assert runs.claim_run(run_id) is not None
        runs.mark_worktree_ready(run_id)
        steps = (
            ("an event after the claim", AT, said),
            ("the turn starts", AT, lambda at: _start(runs, run_id, turn_id, at)),
            ("a turn is queued", late(1), message),
            ("an event after the queued turn", AT, said),
            ("a steer is stored", late(2), steer),
            ("usage after the steer", AT, used),
            ("a recording is named", late(3), lambda at: recording("first", at)),
            ("an event after the recording", AT, said),
            ("a recording settles", late(4), lambda at: recorded("first", at, None)),
            ("a recording after it", AT, lambda at: recording("second", at)),
            ("a steer is refused", late(5), refused_steer),
            ("a recording's event", AT, lambda at: recorded("second", at, {})),
            (
                "a stop ends the queued turn",
                late(6),
                lambda at: _stop(runs, run_id, at),
            ),
            ("the run settles", AT, settled),
        )
        before = held()
        for name, at, step in steps:
            step(at)
            after = held()
            written = {
                key: value for key, value in after.items() if before.get(key) != value
            }
            assert written, f"{name}: no time was written"
            assert min(written.values()) >= max(before.values()), name
            before = after


def _start(runs: RunStore, run_id: str, turn_id: int, at: str) -> None:
    runs.mark_running(
        run_id=run_id,
        turn_id=turn_id,
        turn_seq=1,
        delivery="initial",
        started_at=at,
        base_sha="0" * 40,
        message_at=at,
        prompt_digest=digest_text(PROMPT),
    )


def _stop(runs: RunStore, run_id: str, at: str) -> None:
    assert runs.request_stop(run_id=run_id, requested_at=at).needs_wait


def test_each_held_worker_pass_goes_on_from_where_the_last_stopped(
    tmp_path: Path, monkeypatch
) -> None:
    """One slow proof cannot keep every later row's slot.

    The rows are read in one order, oldest first. A pass that always started at
    the top would spend its whole budget on the same first rows, so a row whose
    proof is slow, or whose scope this host cannot read, would leave every row
    behind it held for as long as it stayed slow, however long its own worker
    had been gone. Each pass goes on from where the last one stopped and wraps
    around, so every held row is visited within one pass per row.
    """
    layout, _ = _store(tmp_path)
    runs = RunStore(
        layout,
        scheduler=RunsConfig(
            repos={},
            sandbox=None,
            agents={"codex": AgentConfig("codex", max_concurrent=8)},
            max_concurrent=8,
        ),
    )
    asked: list[str] = []

    def slow_proof(
        _layout: object,
        held: store_module.HeldWorker,
        _live: set[str],
        **_kwargs: object,
    ) -> bool:
        asked.append(held.run_id)
        time.sleep(0.1)
        # Nothing is proved, so every row stays held and every pass reads the
        # same rows in the same order.
        return False

    try:
        for index in range(6):
            run_id = f"storerotate{index}"
            turn_id = _running(runs, layout, run_id)
            runs.fail_run(
                run_id=run_id,
                turn_id=turn_id,
                reason=driver.SCOPE_UNDRAINED,
                finished_at=AT,
                worker_held=True,
            )
        held = runs.held_workers()
        assert len(held) == 6
        monkeypatch.setattr(daemon, "_worker_proven_gone", slow_proof)

        cursor: str | None = None
        for _ in range(len(held)):
            cursor = daemon._release_proven_workers(
                layout, runs, runs.held_workers(), set(), start_at=cursor, seconds=0.25
            )

        assert len(runs.held_workers()) == 6, "no proof came in, so none is freed"
        assert {one.run_id for one in held} == set(asked)
    finally:
        layout.close()


def test_a_proof_the_pass_cut_short_is_the_first_of_the_next_pass(
    tmp_path: Path, monkeypatch
) -> None:
    """A row that got only what the rows before it left is asked again first.

    A first row that spends almost the whole budget on every pass left the last
    row a proof too short to end. The pass had then visited every row, so the
    next one started at the top, and the last row's slot stayed held for as
    long as the first one stayed slow (3E-V-1)."""
    layout, runs = _store(tmp_path)

    def proof(
        _layout: object,
        held: store_module.HeldWorker,
        _live: set[str],
        *,
        deadline: float,
    ) -> bool:
        if held.run_id == "storecutfirst":
            time.sleep(0.2)
            return False
        left = deadline - time.monotonic()
        time.sleep(max(0.0, min(0.15, left)))
        return left >= 0.15

    try:
        for run_id in ("storecutfirst", "storecutlast"):
            turn_id = _running(runs, layout, run_id)
            runs.fail_run(
                run_id=run_id,
                turn_id=turn_id,
                reason=driver.SCOPE_UNDRAINED,
                finished_at=AT,
                worker_held=True,
            )
        monkeypatch.setattr(daemon, "_worker_proven_gone", proof)

        cursor: str | None = None
        for _ in range(3):
            cursor = daemon._release_proven_workers(
                layout, runs, runs.held_workers(), set(), start_at=cursor, seconds=0.25
            )

        assert [held.run_id for held in runs.held_workers()] == ["storecutfirst"]
    finally:
        layout.close()


def test_a_display_stop_the_pass_cut_short_is_the_first_of_the_next_pass(
    tmp_path: Path, monkeypatch
) -> None:
    """A row whose worker is gone and whose display got only what the rows
    before it left is asked again first. It was read as done, so a first row
    that stayed slow left its display running on every pass (3E-W-8)."""
    layout, runs = _store(tmp_path)

    def proof(
        _layout: object,
        held: store_module.HeldWorker,
        _live: set[str],
        *,
        deadline: float,
    ) -> bool:
        if held.run_id == "storeshowfirst":
            time.sleep(0.2)
            return False
        return True

    def stop(_manager: object, *, deadline: float, **_named: object) -> bool:
        left = deadline - time.monotonic()
        time.sleep(max(0.0, min(0.15, left)))
        return left >= 0.15

    try:
        for number, run_id in ((81, "storeshowfirst"), (82, "storeshowlast")):
            turn_id = _running(runs, layout, run_id)
            with closing(sqlite3.connect(layout.database)) as conn, conn:
                conn.execute("UPDATE runs SET gui = 1 WHERE run_id = ?", (run_id,))
            runs.record_display(run_id=run_id, display=number, generation="a" * 32)
            runs.fail_run(
                run_id=run_id,
                turn_id=turn_id,
                reason=driver.SCOPE_UNDRAINED,
                finished_at=AT,
                worker_held=True,
            )
        monkeypatch.setattr(daemon, "_worker_proven_gone", proof)
        monkeypatch.setattr(driver, "_stop_display", stop)

        cursor: str | None = None
        for _ in range(3):
            cursor = daemon._release_proven_workers(
                layout,
                runs,
                runs.read_daemon_work().held_workers,
                set(),
                start_at=cursor,
                seconds=0.25,
            )

        assert runs.named_displays() == {(81, "a" * 32)}
    finally:
        layout.close()


def test_recordings_of_one_time_are_listed_in_the_order_of_their_turns(
    tmp_path: Path,
) -> None:
    """A clock set back gives two recordings of a run the same time. The list
    is oldest first by the turn each one belongs to then, and not by its random
    id (3E-V-5)."""
    layout, runs = _store(tmp_path)
    run_id = "storesametime"
    try:
        first = _running(runs, layout, run_id)
        second = runs.queue_turn(
            run_id=run_id,
            action=Action.MESSAGE,
            prompt=SECOND_PROMPT,
            prompt_digest=digest_text(SECOND_PROMPT),
            created_at=AT,
        )
        assert second is not None
        with closing(sqlite3.connect(layout.database)) as conn:
            [last] = conn.execute("SELECT MAX(turn_id) FROM turns").fetchone()
            conn.execute("UPDATE runs SET gui = 1")
            conn.commit()
        assert last != first
        for artifact_id, turn_id in (("b" * 32, first), ("a" * 32, last)):
            runs.insert_artifact(
                artifact_id=artifact_id,
                run_id=run_id,
                turn_id=turn_id,
                kind="recording",
                name=f"{artifact_id}.mp4",
                media_type="video/mp4",
                unit=f"romper-run-record-{artifact_id}",
                display=81,
                display_generation="a" * 32,
                created_at=AT,
            )

        listed = runs.list_artifacts(run_id)

        assert len({one["created_at"] for one in listed}) == 1, listed
        assert [one["artifact_id"] for one in listed] == ["b" * 32, "a" * 32]
    finally:
        layout.close()


def test_daemon_only_sees_pending_usage_when_due(tmp_path: Path, monkeypatch) -> None:
    now = datetime.fromisoformat(AT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(store_module, "datetime", Clock)
    layout, runs = _store(tmp_path)
    run_id = "storeusageretry"
    try:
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
        assert runs.read_daemon_work().usage_pending

        event_id = usage.event_id(run_id, 1)
        runs.start_usage_attempt(event_id=event_id, at=AT)
        assert not runs.read_daemon_work().usage_pending

        now = datetime.fromisoformat(usage.next_attempt(AT, 1))
        assert runs.read_daemon_work().usage_pending
        runs.mark_usage_delivered(event_id=event_id, at=usage.at(now))
        assert not runs.read_daemon_work().usage_pending
    finally:
        layout.close()


def test_one_control_read_finds_the_oldest_pending_steer(tmp_path: Path, monkeypatch):
    layout, runs = _store(tmp_path)
    run_id = "storepolledcontrol"
    try:
        _running(runs, layout, run_id)
        for prompt in (PROMPT, SECOND_PROMPT):
            runs.request_steer(
                run_id=run_id,
                prompt=prompt,
                prompt_digest=digest_text(prompt),
                created_at=AT,
            )

        original_connect = sqlite3.connect
        connections = 0

        def connect(*args, **kwargs):
            nonlocal connections
            connections += 1
            return original_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect)
        assert runs.read_control(run_id) == (Control.RUN, 1)
        assert connections == 1
    finally:
        layout.close()


def test_a_running_turn_with_an_unregistered_worker_refuses_steer(
    tmp_path, monkeypatch
):
    layout, runs = _store(tmp_path)
    run_id = "storeunknownworker"
    with closing(layout):
        _running(runs, layout, run_id)
        monkeypatch.delitem(ADAPTERS, "fixture")
        with pytest.raises(RunError) as refused:
            runs.request_steer(
                run_id=run_id,
                prompt=SECOND_PROMPT,
                prompt_digest=digest_text(SECOND_PROMPT),
                created_at=AT,
            )
        assert refused.value.code == "steer_unsupported"
        with closing(sqlite3.connect(layout.database)) as conn:
            assert conn.execute("SELECT seq FROM steers").fetchall() == []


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


def test_a_stop_writes_when_it_ended_what_waited(tmp_path: Path) -> None:
    """A stop of a running run ends the turns queued behind the active one and
    the steer its worker was never sent, and each keeps the time it ended. A
    settled row with no time reads as one whose end nobody knows, which is what
    the count of slots held at once refuses to count (3E-S-3)."""
    layout, runs = _store(tmp_path)
    run_id = "storestopstamps"

    with closing(layout):
        _running(runs, layout, run_id)
        runs.queue_turn(
            run_id=run_id,
            action=Action.MESSAGE,
            prompt=SECOND_PROMPT,
            prompt_digest=digest_text(SECOND_PROMPT),
            created_at=AT,
        )
        runs.request_steer(
            run_id=run_id,
            prompt=SECOND_PROMPT,
            prompt_digest=digest_text(SECOND_PROMPT),
            created_at=AT,
        )

        assert runs.request_stop(run_id=run_id, requested_at=AT).needs_wait

        with closing(sqlite3.connect(layout.database)) as conn:
            turns = conn.execute(
                "SELECT state, finished_at IS NOT NULL FROM turns ORDER BY seq"
            ).fetchall()
            steers = conn.execute(
                "SELECT state, settled_at IS NOT NULL FROM steers"
            ).fetchall()
    # The active turn ends when its driver settles it, not here.
    assert turns == [("running", 0), ("stopped", 1)]
    assert steers == [("rejected", 1)]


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


# Another process's write that bumps the scrub counter and closes, as a CLI
# command does. With "hold" it stays connected until its stdin closes.
_BUMP = (
    "import sqlite3, sys\n"
    "conn = sqlite3.connect(sys.argv[1], timeout=10, isolation_level=None)\n"
    "conn.execute('UPDATE store_scrub SET pending = pending + 1 WHERE id = 1')\n"
    "if sys.argv[2:] == ['hold']:\n"
    "    print('written', flush=True)\n"
    "    sys.stdin.read()\n"
    "conn.close()\n"
)


@pytest.mark.parametrize(
    "check",
    [
        pytest.param(lambda layout, runs: runs.read_daemon_work(), id="read"),
        pytest.param(
            lambda layout, runs: _create(runs, layout, "storecheckwrite"), id="write"
        ),
        pytest.param(lambda layout, runs: runs.prepare_store(), id="prepare"),
    ],
)
def test_a_store_check_keeps_the_lock_a_live_read_holds(tmp_path: Path, check) -> None:
    """The daemon's threads share one store, so one thread's store call checks
    the database file while another thread's connection reads it. Closing a
    descriptor on the file would drop every lock this process holds on it,
    and the next connection elsewhere to close would believe it was the last
    and delete the log and its index under the live read. Reads in this
    process would then use the deleted index: stale rows, or "database disk
    image is malformed" (#77)."""
    layout, runs = _store(tmp_path)
    database = layout.database
    shm = Path(f"{database}-shm")

    with runs._read_conn() as held:
        held.execute("SELECT pending FROM store_scrub WHERE id = 1").fetchone()
        shm_inode = shm.stat().st_ino
        check(layout, runs)
        subprocess.run([sys.executable, "-c", _BUMP, str(database)], check=True)

        assert Path(f"{database}-wal").exists()
        assert shm.exists() and shm.stat().st_ino == shm_inode

        writer = subprocess.Popen(
            [sys.executable, "-c", _BUMP, str(database), "hold"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert writer.stdout.readline() == "written\n"
            with runs._read_conn() as conn:
                read = conn.execute(
                    "SELECT pending FROM store_scrub WHERE id = 1"
                ).fetchone()["pending"]
        finally:
            writer.stdin.close()
            writer.wait(timeout=30)

    with runs._read_conn() as conn:
        committed = conn.execute(
            "SELECT pending FROM store_scrub WHERE id = 1"
        ).fetchone()["pending"]
    assert read == committed
