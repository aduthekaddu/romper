import json
import sqlite3
import subprocess

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _create_scratch_run,
    _file_tree_state,
    _run_id_args,
)

from romper.runs import RunError
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore

pytest_plugins = ["test_runs_core_e2e"]

MAX_CURSOR = 2**63 - 1
SQLITE_INDEX_FILES = {"state", "state/runs.sqlite3-shm", "state/runs.sqlite3-wal"}


def _events(
    runs_env: LocalRunsEnv, run_id: str, *extra: str, as_json: bool = True
) -> subprocess.CompletedProcess[str]:
    args = ["run", "events", run_id, *extra, "--local-root", str(runs_env.local_root)]
    return runs_env.run_cli(*args, *(["--json"] if as_json else []))


def _completed_run(runs_env: LocalRunsEnv, prompt: str) -> str:
    created = _create_scratch_run(runs_env, prompt)
    assert created.returncode == 0, _cli_output(created)
    return json.loads(created.stdout)["run_id"]


def _shown_events(runs_env: LocalRunsEnv, run_id: str) -> list[dict[str, object]]:
    shown = runs_env.run_cli(*_run_id_args(runs_env, "show", run_id))
    assert shown.returncode == 0, _cli_output(shown)
    return json.loads(shown.stdout)["events"]


def _append_synthetic_events(runs_env: LocalRunsEnv, run_id: str, total: int) -> None:
    """Append events to a run until its last seq is total. The fixture writes
    only a few events, so tests that need more add them here."""
    stored = len(_shown_events(runs_env, run_id))
    conn = sqlite3.connect(runs_env.state_dir / "runs.sqlite3")
    try:
        conn.executemany(
            "INSERT INTO events (run_id, seq, turn_id, type, created_at, "
            "payload_json) VALUES (?, ?, 1, 'command.output', "
            "'2026-01-01T00:00:00+00:00', '{\"text\": \"synthetic\"}')",
            [(run_id, seq) for seq in range(stored + 1, total + 1)],
        )
        conn.commit()
    finally:
        conn.close()


def _quiet_completed_run(runs_env: LocalRunsEnv, run_daemon, prompt: str) -> str:
    """One completed daemon run, with its daemon stopped afterwards, so the
    local root stops changing before a read-only check. The WAL the daemon
    leaves may still hold frames, which only a writer empties (#90), so the
    checks here leave SQLite's sidecars out of what they compare."""
    daemon = run_daemon(runs_env.local_root, runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()
    run_id = _completed_run(runs_env, prompt)
    daemon.stop()
    return run_id


def _read_only_state(runs_env: LocalRunsEnv) -> dict[str, tuple[object, ...]]:
    """The local root's files, minus the index a SQLite reader may leave."""
    return {
        name: entry
        for name, entry in _file_tree_state(runs_env.local_root).items()
        if name not in SQLITE_INDEX_FILES
    }


def test_events_pages_in_seq_order_with_cursor(
    unserved_runs_env: LocalRunsEnv, run_daemon
) -> None:
    runs_env = unserved_runs_env
    # Contract: `events --json` prints {"run_id", "events", "next_cursor",
    # "has_more"}. events holds show's events with seq > --after-seq, in seq
    # order, at most --limit of them. next_cursor is the last seq on the page,
    # or --after-seq when the page is empty. has_more says whether a later
    # event exists. events reads only, so it writes no audit record and
    # changes no file.
    run_id = _quiet_completed_run(runs_env, run_daemon, "SYNTHETIC-EVENTS-PAGES")
    shown = _shown_events(runs_env, run_id)
    total = len(shown)
    assert [event["seq"] for event in shown] == list(range(1, total + 1)), shown
    assert shown[0]["type"] == "run.queued", shown
    assert shown[-1]["type"] == "run.finished", shown
    assert total >= 3, shown
    page_size = (total + 1) // 2
    audit_before = runs_env.audit_log.read_bytes()
    files_before = _read_only_state(runs_env)

    first = _events(runs_env, run_id, "--limit", str(page_size))
    assert first.returncode == 0, _cli_output(first)
    first_page = json.loads(first.stdout)
    assert first_page == {
        "run_id": run_id,
        "events": shown[:page_size],
        "next_cursor": page_size,
        "has_more": True,
    }

    second = _events(
        runs_env,
        run_id,
        "--after-seq",
        str(first_page["next_cursor"]),
        "--limit",
        str(page_size),
    )
    assert second.returncode == 0, _cli_output(second)
    second_page = json.loads(second.stdout)
    assert second_page == {
        "run_id": run_id,
        "events": shown[page_size:],
        "next_cursor": total,
        "has_more": False,
    }
    assert first_page["events"] + second_page["events"] == shown

    past_end = _events(runs_env, run_id, "--after-seq", str(total))
    assert past_end.returncode == 0, _cli_output(past_end)
    assert json.loads(past_end.stdout) == {
        "run_id": run_id,
        "events": [],
        "next_cursor": total,
        "has_more": False,
    }

    one = _events(runs_env, run_id, "--limit", "1")
    exact = _events(runs_env, run_id, "--limit", str(total))
    largest = _events(runs_env, run_id, "--limit", "1000")
    default = _events(runs_env, run_id)
    for result in (one, exact, largest, default):
        assert result.returncode == 0, _cli_output(result)
    assert json.loads(one.stdout) == {
        "run_id": run_id,
        "events": shown[:1],
        "next_cursor": 1,
        "has_more": True,
    }
    everything = {
        "run_id": run_id,
        "events": shown,
        "next_cursor": total,
        "has_more": False,
    }
    assert json.loads(exact.stdout) == everything
    assert json.loads(largest.stdout) == everything
    assert json.loads(default.stdout) == everything

    text = _events(runs_env, run_id, "--limit", str(page_size), as_json=False)
    assert text.returncode == 0, _cli_output(text)
    assert text.stdout.splitlines() == [
        f"{event['seq']} {event['created_at']} {event['type']} "
        f"{json.dumps(event['payload'])}"
        for event in shown[:page_size]
    ]
    assert text.stderr == (
        f"romper: more events follow; pass --after-seq {page_size}\n"
    )
    last_text = _events(runs_env, run_id, "--after-seq", str(page_size), as_json=False)
    assert last_text.returncode == 0, _cli_output(last_text)
    assert len(last_text.stdout.splitlines()) == total - page_size
    assert last_text.stderr == ""

    assert runs_env.audit_log.read_bytes() == audit_before
    assert _read_only_state(runs_env) == files_before


def test_events_refuses_bad_cursor_limit_and_unknown_run(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
) -> None:
    runs_env = unserved_runs_env
    # Contract: a bad --after-seq exits 1 with invalid_cursor, a --limit
    # outside 1 to 1000 with invalid_limit, and an unknown run with
    # run_not_found. A root whose daemon has not built the store yet has no
    # run to report, so it refuses with store_unavailable. No refusal prints
    # events or writes a file: an empty root gets no database, and a used root
    # keeps its audit log byte for byte.
    unknown_run = "0123456789abcdef"
    empty = _events(runs_env, unknown_run)
    assert empty.returncode == 1, _cli_output(empty)
    assert json.loads(empty.stdout)["error"] == "store_unavailable", empty.stdout
    assert not runs_env.state_dir.exists()

    run_id = _quiet_completed_run(runs_env, run_daemon, "SYNTHETIC-EVENTS-REFUSALS")
    audit_before = runs_env.audit_log.read_bytes()
    files_before = _read_only_state(runs_env)

    refusals = [
        (run_id, ["--after-seq", "-1"], "invalid_cursor"),
        (run_id, ["--after-seq", "abc"], "invalid_cursor"),
        (run_id, ["--after-seq", "1.5"], "invalid_cursor"),
        (run_id, ["--after-seq", str(MAX_CURSOR + 1)], "invalid_cursor"),
        (run_id, ["--limit", "0"], "invalid_limit"),
        (run_id, ["--limit", "1001"], "invalid_limit"),
        (run_id, ["--limit", "ten"], "invalid_limit"),
        (unknown_run, [], "run_not_found"),
        ("../escape", [], "invalid_run_id"),
    ]
    for refused_id, extra, code in refusals:
        refused = _events(runs_env, refused_id, *extra)
        assert refused.returncode == 1, (extra, _cli_output(refused))
        payload = json.loads(refused.stdout)
        assert payload["error"] == code, (extra, payload)
        assert "events" not in payload, payload

    # Control: the largest cursor SQLite can hold is accepted.
    largest = _events(runs_env, run_id, "--after-seq", str(MAX_CURSOR))
    assert largest.returncode == 0, _cli_output(largest)
    assert json.loads(largest.stdout) == {
        "run_id": run_id,
        "events": [],
        "next_cursor": MAX_CURSOR,
        "has_more": False,
    }

    assert runs_env.audit_log.read_bytes() == audit_before
    assert _read_only_state(runs_env) == files_before


def test_events_default_page_holds_100_events(runs_env: LocalRunsEnv) -> None:
    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-DEFAULT")
    total = 150
    _append_synthetic_events(runs_env, run_id, total)
    shown = _shown_events(runs_env, run_id)
    assert [event["seq"] for event in shown] == list(range(1, total + 1))

    first = _events(runs_env, run_id)
    assert first.returncode == 0, _cli_output(first)
    assert json.loads(first.stdout) == {
        "run_id": run_id,
        "events": shown[:100],
        "next_cursor": 100,
        "has_more": True,
    }
    rest = _events(runs_env, run_id, "--after-seq", "100")
    assert rest.returncode == 0, _cli_output(rest)
    assert json.loads(rest.stdout) == {
        "run_id": run_id,
        "events": shown[100:],
        "next_cursor": total,
        "has_more": False,
    }


def test_events_reads_only_the_requested_run(runs_env: LocalRunsEnv) -> None:
    # Contract: events pages one run's events. Another run in the same root,
    # with more events of its own, changes neither the page nor has_more nor
    # next_cursor.
    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-ONE-RUN")
    alone = _shown_events(runs_env, run_id)
    total = len(alone)
    other_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-OTHER-RUN")
    other_total = total + 3
    _append_synthetic_events(runs_env, other_id, other_total)

    page = _events(runs_env, run_id, "--limit", str(total))
    assert page.returncode == 0, _cli_output(page)
    assert json.loads(page.stdout) == {
        "run_id": run_id,
        "events": alone,
        "next_cursor": total,
        "has_more": False,
    }
    past_end = _events(runs_env, run_id, "--after-seq", str(total))
    assert past_end.returncode == 0, _cli_output(past_end)
    assert json.loads(past_end.stdout) == {
        "run_id": run_id,
        "events": [],
        "next_cursor": total,
        "has_more": False,
    }

    # Control: the other run's later events are there to leak.
    assert _shown_events(runs_env, run_id) == alone
    other = _shown_events(runs_env, other_id)
    assert [event["seq"] for event in other] == list(range(1, other_total + 1))
    other_page = _events(runs_env, other_id, "--after-seq", str(total))
    assert other_page.returncode == 0, _cli_output(other_page)
    assert json.loads(other_page.stdout) == {
        "run_id": other_id,
        "events": other[total:],
        "next_cursor": other_total,
        "has_more": False,
    }


def test_events_page_holds_the_cursor_and_limit_rules(runs_env: LocalRunsEnv) -> None:
    # Contract: RunStore.events_page enforces the paging rules itself, so a
    # caller other than the CLI gets them too. after_seq is a whole number from
    # 0 to 2**63 - 1 and defaults to 0. limit is a whole number from 1 to 1000
    # and defaults to 100.
    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-STORE-RULES")
    total = 150
    _append_synthetic_events(runs_env, run_id, total)
    shown = _shown_events(runs_env, run_id)
    layout = RunsLayout.local(runs_env.local_root)
    try:
        store = RunStore(layout)
        refusals = [
            (-1, 100, "invalid_cursor"),
            (MAX_CURSOR + 1, 100, "invalid_cursor"),
            (1.5, 100, "invalid_cursor"),
            (True, 100, "invalid_cursor"),
            (0, 0, "invalid_limit"),
            (0, -2, "invalid_limit"),
            (0, 1001, "invalid_limit"),
            (0, True, "invalid_limit"),
        ]
        for after_seq, limit, code in refusals:
            with pytest.raises(RunError) as refused:
                store.events_page(run_id, after_seq=after_seq, limit=limit)
            assert refused.value.code == code, (after_seq, limit)

        # Controls: each bound is accepted, and the defaults page from the start.
        assert store.events_page(run_id, after_seq=0, limit=1) == {
            "run_id": run_id,
            "events": shown[:1],
            "next_cursor": 1,
            "has_more": True,
        }
        assert store.events_page(run_id, after_seq=0, limit=1000) == {
            "run_id": run_id,
            "events": shown,
            "next_cursor": total,
            "has_more": False,
        }
        assert store.events_page(run_id, after_seq=MAX_CURSOR, limit=1) == {
            "run_id": run_id,
            "events": [],
            "next_cursor": MAX_CURSOR,
            "has_more": False,
        }
        assert store.events_page(run_id) == {
            "run_id": run_id,
            "events": shown[:100],
            "next_cursor": 100,
            "has_more": True,
        }
    finally:
        layout.close()
