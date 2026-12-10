"""One transition table owns every run and turn state change.

A turn starts only on a run whose worktree the check verified, and starting a
turn never sets that flag itself. This test drives the real store, so it says
what a caller sees rather than what a table holds.
"""

from pathlib import Path

from romper.runs import RunError
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout
from romper.runs.store import RunStore

PROMPT = "SYNTHETIC-TRANSITION-PROMPT"
AT = "2026-01-01T00:00:00+00:00"


def _store(tmp_path: Path) -> tuple[RunsLayout, RunStore]:
    root = tmp_path.resolve() / "local"
    root.mkdir()
    layout = RunsLayout.local(root)
    return layout, RunStore(layout)


def _create(runs: RunStore, layout: RunsLayout, run_id: str) -> int:
    result = runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / WORKTREE),
        base_sha="0" * 40,
        created_at=AT,
        prompt_digest=digest_text(PROMPT),
    )
    assert result.turn_id is not None
    return result.turn_id


def test_turn_started_needs_a_ready_worktree(tmp_path: Path) -> None:
    """A turn never starts on a run whose worktree was not verified, and the
    start of a turn never sets that flag itself. The paired case follows: once
    the worktree check has run, the same call starts the turn."""
    layout, runs = _store(tmp_path)
    try:
        outcomes: dict[str, object] = {}

        run_id = "transitionsnoworktree"
        turn_id = _create(runs, layout, run_id)
        claim = runs.claim_run(run_id)
        assert claim is not None
        try:
            runs.mark_running(
                run_id=run_id,
                turn_id=turn_id,
                started_at=AT,
                base_sha="0" * 40,
                message_at=AT,
                prompt_digest=digest_text(PROMPT),
            )
        except RunError as error:
            outcomes["refused"] = error.code
        else:
            outcomes["refused"] = None
        run = runs.show_run(run_id)
        outcomes["state"] = run["state"]
        outcomes["events"] = [event["type"] for event in run["events"]]

        ready_id = "transitionsreadyworktree"
        ready_turn = _create(runs, layout, ready_id)
        assert runs.claim_run(ready_id) is not None
        runs.mark_worktree_ready(ready_id)
        runs.mark_running(
            run_id=ready_id,
            turn_id=ready_turn,
            started_at=AT,
            base_sha="0" * 40,
            message_at=AT,
            prompt_digest=digest_text(PROMPT),
        )
        outcomes["ready state"] = runs.show_run(ready_id)["state"]

        assert outcomes == {
            "refused": "invalid_transition",
            "state": "starting",
            "events": ["run.queued"],
            "ready state": "running",
        }
    finally:
        layout.close()
