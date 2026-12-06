import json
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from romper.usage.model import Counts
from romper.usage.parsers import claude, codex, collect, cursor, grok, hermes, opencode
from romper.usage.store import Ledger

FIXTURES = Path(__file__).parent / "fixtures/usage"
NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)


def put(home, relative, fixture):
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / fixture, path)
    return path


def totals(records):
    return tuple(sum(record.counts.values()[i] for record in records) for i in range(4))


def test_claude_stream_duplicates_and_copied_transcripts_use_one_event(tmp_path):
    put(tmp_path, ".claude/projects/project/session.jsonl", "claude.jsonl")
    put(tmp_path, ".claude/projects/project/subagents/copy.jsonl", "claude.jsonl")
    records, status = claude.scan(tmp_path, NOW)
    assert status.status == "complete"
    assert len(records) == 2
    assert totals(records) == (150, 23, 20, 5)
    sonnet = next(record for record in records if record.model == "claude-sonnet-4-6")
    assert sonnet.timestamp == datetime(2026, 10, 28, 10, 59, 59, tzinfo=UTC)
    assert sonnet.counts == Counts(100, 15, 20, 5)


def test_claude_partial_tail_and_invalid_counts_keep_valid_data(tmp_path):
    path = put(tmp_path, ".claude/projects/project/session.jsonl", "claude.jsonl")
    with path.open("a") as handle:
        handle.write('{"type":"assistant"')
    records, status = claude.scan(tmp_path, NOW)
    assert totals(records) == (150, 23, 20, 5)
    assert status.status == "partial"
    item = json.loads((FIXTURES / "claude.jsonl").read_text().splitlines()[0])
    item["message"]["usage"]["input_tokens"] = True
    path.write_text(json.dumps(item))
    records, status = claude.scan(tmp_path, NOW)
    assert records == ()
    assert status.status == "partial"


def test_codex_repeated_totals_model_change_copy_fork_and_archive(tmp_path):
    put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    put(tmp_path, ".codex/archived_sessions/parent-copy.jsonl", "codex.jsonl")
    put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert status.status == "complete"
    assert len(records) == 3
    assert totals(records) == (190, 40, 60, 0)
    assert {record.model for record in records} == {"gpt-5.2-codex", "gpt-5.4"}


def test_codex_unresolved_fork_and_unsupported_records_are_partial(tmp_path):
    put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert totals(records) == (0, 0, 0, 0)
    assert status.status == "partial"
    path = tmp_path / ".codex/sessions/unsupported.jsonl.zst"
    path.write_bytes(b"unsupported-compressed-source")
    assert codex.scan(tmp_path, NOW)[1].status == "partial"
    path.unlink()
    tail = tmp_path / ".codex/sessions/new.jsonl"
    tail.write_text(
        json.dumps(
            {
                "type": "token_usage_record",
                "payload": {
                    "response_id": "response",
                    "usage": {"input_tokens": 20, "output_tokens": 2},
                },
            }
        )
    )
    assert codex.scan(tmp_path, NOW)[1].status == "partial"


def test_grok_cache_categories_and_reasoning_are_disjoint(tmp_path):
    put(tmp_path, ".grok/sessions/project/session/usage.json", "grok.json")
    put(tmp_path, ".grok/sessions/copy/session/usage.json", "grok.json")
    records, status = grok.scan(tmp_path, NOW)
    assert status.status == "complete"
    assert totals(records) == (105, 11, 30, 5)


def test_opencode_prefers_live_wal_database_to_legacy_export(tmp_path):
    legacy = put(
        tmp_path,
        ".local/share/opencode/storage/message/session/message.json",
        "opencode.json",
    )
    database = tmp_path / ".local/share/opencode/opencode.db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE message(id TEXT, data TEXT)")
    item = json.loads(legacy.read_text())
    item["tokens"]["input"] = 95
    connection.execute(
        "INSERT INTO message VALUES (?,?)", (item["id"], json.dumps(item))
    )
    connection.commit()
    before = database.stat().st_mtime_ns
    try:
        records, status = opencode.scan(tmp_path, NOW)
        assert totals(records) == (95, 16, 30, 6)
        assert status.status == "complete"
        assert database.stat().st_mtime_ns == before
    finally:
        connection.close()


def test_opencode_legacy_record_charges_reasoning_as_output(tmp_path):
    put(
        tmp_path,
        ".local/share/opencode/storage/message/session/message.json",
        "opencode.json",
    )
    records, status = opencode.scan(tmp_path, NOW)
    assert totals(records) == (90, 16, 30, 6)
    assert status.status == "complete"


def test_hermes_retains_per_model_counters_without_fake_hour(tmp_path):
    path = tmp_path / ".hermes/state.db"
    path.parent.mkdir()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE session_model_usage(session_id TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, billing_provider TEXT, task TEXT)"
        )
        connection.executemany(
            "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?)",
            [
                ("session", "gpt-5.4", 120, 8, 40, 2, "openai", ""),
                ("session", "gpt-5.4", 20, 2, 0, 0, "openai", "summary"),
            ],
        )
    records, status = hermes.scan(tmp_path, NOW)
    assert totals(records) == (140, 10, 40, 2)
    assert len(records) == 2
    assert all(record.timestamp is None for record in records)
    assert status.status == "unallocated"


@pytest.mark.parametrize("parser", [claude, codex, grok, opencode, hermes])
def test_missing_native_records_are_unavailable(tmp_path, parser):
    records, status, *_ = parser.scan(tmp_path, NOW)
    assert records == ()
    assert status.status == "unavailable"


def test_cursor_does_not_infer_tokens_from_local_text(tmp_path):
    path = tmp_path / ".cursor/chats/workspace/session/store.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"a transcript is not a usage counter")
    records, status = cursor.scan(tmp_path, NOW)
    assert records == ()
    assert status.status == "unknown"


def test_agy_uses_recorded_counts_and_refresh_does_not_double_them(tmp_path):
    source = (
        tmp_path
        / ".gemini/antigravity-cli/brain/session/.system_generated/logs/transcript.jsonl"
    )
    source.parent.mkdir(parents=True)
    response = {
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "created_at": "2026-10-28T10:59:59Z",
        "input_tokens": 12,
        "output_tokens": 3,
        "cache_read_tokens": 40,
        "content": "Synthetic response",
    }
    source.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in ({"type": "USER_INPUT"}, response, response)
        )
    )

    first = collect(tmp_path, now=NOW)
    assert len(first.records) == 1
    record = first.records[0]
    assert record.agent == "agy"
    assert record.model == "unknown"
    assert record.timestamp == datetime(2026, 10, 28, 10, 59, 59, tzinfo=UTC)
    assert record.counts == Counts(12, 3, 40, 0)
    statuses = {item.agent: item.status for item in first.coverage}
    assert statuses["agy"] == "complete"
    assert statuses["cursor-agent"] == "unknown"
    assert statuses["cursor"] == "unknown"

    ledger = Ledger(tmp_path / "usage.sqlite3")
    ledger.ingest("host", first)
    ledger.ingest("host", collect(tmp_path, now=NOW))
    report = ledger.report(now=NOW)
    assert report["totals"]["input"] == 12
    assert report["totals"]["cache_read"] == 40


@pytest.mark.parametrize("has_transcript", [False, True])
def test_agy_usage_without_recorded_counts_is_unknown(tmp_path, has_transcript):
    if has_transcript:
        source = (
            tmp_path
            / ".gemini/antigravity-cli/brain/session/.system_generated/logs/transcript.jsonl"
        )
        source.parent.mkdir(parents=True)
        source.write_text(
            '{"type":"PLANNER_RESPONSE","step_index":1,'
            '"created_at":"2026-10-28T10:59:59Z","content":"Synthetic response"}\n'
        )

    batch = collect(tmp_path, now=NOW)
    assert batch.records == ()
    coverage = {item.agent: item.status for item in batch.coverage}
    assert coverage["agy"] == "unknown"


def test_codex_cumulative_baseline_and_missing_events_are_not_exact(tmp_path):
    path = put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    items = [json.loads(line) for line in path.read_text().splitlines()]
    items[2]["payload"]["info"]["total_token_usage"]["input_tokens"] = 240
    path.write_text("\n".join(json.dumps(item) for item in items[:3]) + "\n")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert totals(records) == (100, 10, 40, 0)
    assert status.status == "partial"
    del items[2]["payload"]["info"]["last_token_usage"]
    path.write_text("\n".join(json.dumps(item) for item in items[:3]) + "\n")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert records == ()
    assert status.status == "partial"


def test_codex_replayed_prefix_with_rewritten_timestamps_is_not_new_usage(tmp_path):
    put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    path = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    items = [json.loads(line) for line in path.read_text().splitlines()]
    inherited = [
        item for item in items if item.get("payload", {}).get("type") == "token_count"
    ][:2]
    for i, item in enumerate(inherited):
        item["timestamp"] = f"2026-10-28T11:00:00.00{i + 1}Z"
    path.write_text("\n".join(json.dumps(item) for item in items) + "\n")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert totals(records) == (190, 40, 60, 0)
    assert status.status == "complete"


def test_codex_fork_keeps_own_request_with_same_counts_as_later_parent_request(
    tmp_path,
):
    parent = put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    child = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    parent_items = [json.loads(line) for line in parent.read_text().splitlines()]
    child_items = [json.loads(line) for line in child.read_text().splitlines()]
    child_items = child_items[:3] + child_items[5:]
    child_items[-1]["payload"]["info"] = parent_items[-1]["payload"]["info"]
    child.write_text("\n".join(json.dumps(item) for item in child_items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert len(records) == 3
    assert totals(records) == (200, 50, 60, 0)
    assert status.status == "complete"


def test_codex_fork_does_not_match_inherited_counts_under_another_model(tmp_path):
    put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    child = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    items = [json.loads(line) for line in child.read_text().splitlines()]
    items[1]["payload"]["model"] = "gpt-5.4"
    child.write_text("\n".join(json.dumps(item) for item in items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert totals(records) == (190, 40, 60, 0)
    assert status.status == "partial"


def test_codex_fork_without_a_replayed_prefix_keeps_its_own_first_request(tmp_path):
    parent = put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    child = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    parent_items = [json.loads(line) for line in parent.read_text().splitlines()]
    child_items = [json.loads(line) for line in child.read_text().splitlines()]
    own_items = [child_items[0], child_items[-2], child_items[-1]]
    own_items[1]["payload"]["model"] = "gpt-5.2-codex"
    own_items[-1]["payload"]["info"] = parent_items[2]["payload"]["info"]
    child.write_text("\n".join(json.dumps(item) for item in own_items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert len(records) == 3
    assert totals(records) == (250, 40, 90, 0)
    assert status.status == "complete"


def test_codex_fork_uses_preserved_turn_ids_when_context_times_are_rewritten(
    tmp_path,
):
    parent = put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    child = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    for path in (parent, child):
        items = [json.loads(line) for line in path.read_text().splitlines()]
        contexts = [item for item in items if item["type"] == "turn_context"]
        for index, item in enumerate(contexts):
            item["payload"]["turn_id"] = f"turn-{index}"
        if path == child:
            for item in items[1:5]:
                item["timestamp"] = "2026-10-28T11:00:00.001Z"
        path.write_text("\n".join(json.dumps(item) for item in items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert len(records) == 3
    assert totals(records) == (190, 40, 60, 0)
    assert status.status == "complete"


def test_codex_fork_with_fully_rewritten_contexts_is_explicitly_partial(tmp_path):
    put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    child = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    items = [json.loads(line) for line in child.read_text().splitlines()]
    for item in items[1:5]:
        item["timestamp"] = items[0]["timestamp"]
    child.write_text("\n".join(json.dumps(item) for item in items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert totals(records) == (190, 40, 60, 0)
    assert status.status == "partial"


def test_codex_invalid_turn_identity_is_partial_without_stale_model_usage(tmp_path):
    path = put(tmp_path, ".codex/sessions/parent.jsonl", "codex.jsonl")
    items = [json.loads(line) for line in path.read_text().splitlines()]
    for item in items:
        if item["type"] == "turn_context":
            item["payload"]["turn_id"] = ["invalid-turn"]
    path.write_text("\n".join(json.dumps(item) for item in items) + "\n")

    records, status, _ = codex.scan(tmp_path, NOW)

    assert records == ()
    assert status.status == "partial"


def test_codex_unknown_subagent_lineage_excludes_ambiguous_source(tmp_path):
    path = put(tmp_path, ".codex/sessions/child.jsonl", "codex-fork.jsonl")
    items = [json.loads(line) for line in path.read_text().splitlines()]
    items[0]["payload"].pop("forked_from_id")
    items[0]["payload"]["source"] = {
        "subagent": {"thread_spawn": {"parent_thread_id": "parent-session"}}
    }
    path.write_text("\n".join(json.dumps(item) for item in items) + "\n")
    records, status, _ = codex.scan(tmp_path, NOW)
    assert records == ()
    assert status.status == "partial"
