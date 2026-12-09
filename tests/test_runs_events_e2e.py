import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _create_scratch_run,
    _file_tree_state,
    _run_id_args,
    _seed_scratch_repo,
    _write_runs_config,
)

MAX_CURSOR = 2**63 - 1
SQLITE_INDEX_FILES = {"state", "state/runs.sqlite3-shm", "state/runs.sqlite3-wal"}


@pytest.fixture
def runs_env(tmp_path: Path) -> LocalRunsEnv:
    local_root = tmp_path.resolve() / "local-root"
    local_root.mkdir(mode=0o700)
    local_root.chmod(0o700)
    scratch_repo = local_root / "repos" / "scratch"
    base_sha = _seed_scratch_repo(scratch_repo, ceiling=local_root)
    config_path = _write_runs_config(
        local_root / "romper.toml", {"scratch": scratch_repo}
    )
    return LocalRunsEnv(
        local_root=local_root,
        config_path=config_path,
        scratch_repo=scratch_repo,
        base_sha=base_sha,
    )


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


def _read_only_state(runs_env: LocalRunsEnv) -> dict[str, tuple[object, ...]]:
    """The local root's files, minus the index a SQLite reader may leave."""
    return {
        name: entry
        for name, entry in _file_tree_state(runs_env.local_root).items()
        if name not in SQLITE_INDEX_FILES
    }


def test_events_pages_in_seq_order_with_cursor(runs_env: LocalRunsEnv) -> None:
    # Contract: `events --json` prints {"run_id", "events", "next_cursor",
    # "has_more"}. events holds show's events with seq > --after-seq, in seq
    # order, at most --limit of them. next_cursor is the last seq on the page,
    # or --after-seq when the page is empty. has_more says whether a later
    # event exists. events reads only, so it writes no audit record and
    # changes no file.
    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-PAGES")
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
    runs_env: LocalRunsEnv,
) -> None:
    # Contract: a bad --after-seq exits 1 with invalid_cursor, a --limit
    # outside 1 to 1000 with invalid_limit, and an unknown run with
    # run_not_found. No refusal prints events or writes a file: an empty root
    # gets no database, and a used root keeps its audit log byte for byte.
    unknown_run = "0123456789abcdef"
    empty = _events(runs_env, unknown_run)
    assert empty.returncode == 1, _cli_output(empty)
    assert json.loads(empty.stdout)["error"] == "run_not_found", empty.stdout
    assert not runs_env.state_dir.exists()

    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-REFUSALS")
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
    # The fixture writes fewer than 100 events, so the test appends
    # synthetic ones to reach past one default page.
    run_id = _completed_run(runs_env, "SYNTHETIC-EVENTS-DEFAULT")
    stored = len(_shown_events(runs_env, run_id))
    total = 150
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
