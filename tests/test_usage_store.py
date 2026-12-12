import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from romper.usage.model import (
    AGENTS,
    Batch,
    Counts,
    Coverage,
    Quota,
    QuotaWindow,
    Record,
    identity,
)
from romper.usage.prices import PriceTable
from romper.usage.store import Ledger

NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)
DEFAULT_COUNTS = Counts(100, 10, 20, 5)


def record(
    key="event",
    *,
    agent="claude",
    model="claude-sonnet-4-6",
    at=NOW,
    counts=DEFAULT_COUNTS,
    observed=NOW,
):
    return Record(agent, identity(key), model, at, counts, observed)


def batch(*records, now=NOW, status="complete", agent="claude", quotas=()):
    return Batch(tuple(records), (Coverage(agent, status, "", now),), quotas, now)


def report(ledger, **kwargs):
    return ledger.report(now=NOW, agent="claude", **kwargs)


def test_repeated_and_older_import_do_not_double_count_or_shrink(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    first = batch(record())
    assert ledger.ingest("host", first) == {"inserted": 1, "updated": 0, "unchanged": 0}
    assert ledger.ingest("host", first) == {"inserted": 0, "updated": 0, "unchanged": 1}
    later = NOW + timedelta(minutes=1)
    ledger.ingest(
        "host", batch(record(counts=Counts(100, 15, 20, 5), observed=later), now=later)
    )
    ledger.ingest("host", first)
    assert report(ledger)["totals"] == {
        "input": 100,
        "output": 15,
        "cache_read": 20,
        "cache_write": 5,
        "priced_usd": "0.00054975",
        "cost_usd": "0.00054975",
        "unpriced": False,
    }


@pytest.mark.parametrize("replay_older", [False, True])
def test_identical_newer_observation_blocks_delayed_higher_counts(
    tmp_path, replay_older
):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record(counts=Counts(100))))
    latest = NOW + timedelta(minutes=20)
    assert ledger.ingest(
        "host", batch(record(counts=Counts(100), observed=latest), now=latest)
    ) == {"inserted": 0, "updated": 0, "unchanged": 1}
    if replay_older:
        older = NOW + timedelta(minutes=5)
        ledger.ingest(
            "host", batch(record(counts=Counts(100), observed=older), now=older)
        )
    delayed = NOW + timedelta(minutes=10)
    ledger.ingest(
        "host", batch(record(counts=Counts(200), observed=delayed), now=delayed)
    )
    assert report(ledger)["totals"]["input"] == 100


def test_source_disappearance_preserves_observed_history(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    ledger.ingest("host", batch(now=NOW + timedelta(minutes=1), status="unavailable"))
    result = report(ledger)
    assert result["totals"]["input"] == 100
    assert result["totals"]["cost_usd"] is None
    assert result["coverage"][0]["status"] == "unavailable"


def test_retained_source_uses_current_prices_without_reimport(tmp_path, monkeypatch):
    home = tmp_path / "home"
    source = home / ".claude/projects/example/session.jsonl"
    source.parent.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures/usage/claude.jsonl"
    source.write_text(fixture.read_text().splitlines()[0] + "\n")
    ledger = Ledger(tmp_path / "usage.db")
    ledger.refresh(home, now=NOW)
    ledger.set_plan("claude", Decimal(20))
    assert report(ledger)["totals"]["cost_usd"] == "0.00047475"
    source.unlink()

    prices = PriceTable()
    prices.revision = "test-updated-prices"
    prices.models["claude-sonnet-4-6"] = {
        "input_cost_per_token": Decimal(1),
        "output_cost_per_token": Decimal(2),
        "cache_read_input_token_cost": Decimal(3),
        "cache_creation_input_token_cost": Decimal(4),
    }
    monkeypatch.setattr("romper.usage.store.PriceTable", lambda: prices)
    result = report(Ledger(ledger.path, read_only=True))

    assert result["price_revision"] == "test-updated-prices"
    assert result["totals"]["input"] == 100
    assert Decimal(result["totals"]["cost_usd"]) == Decimal(200)
    assert Decimal(result["buckets"][0]["cost_usd"]) == Decimal(200)
    assert Decimal(result["value"][0]["api_equivalent_usd"]) == Decimal(200)
    assert Decimal(result["value"][0]["ratio"]) == Decimal(10)


def test_retained_model_becomes_unpriced_when_price_is_removed(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    ledger.set_plan("claude", Decimal(20))
    prices = PriceTable()
    prices.models.pop("claude-sonnet-4-6")
    prices.revision = "test-removed-price"
    monkeypatch.setattr("romper.usage.store.PriceTable", lambda: prices)

    result = report(Ledger(ledger.path, read_only=True))

    assert result["price_revision"] == "test-removed-price"
    assert result["totals"]["input"] == 100
    assert result["totals"]["unpriced"] is True
    assert result["totals"]["cost_usd"] is None
    assert result["totals"]["priced_usd"] == "0"
    assert result["buckets"][0]["cost_usd"] is None
    assert result["value"][0]["api_equivalent_usd"] is None
    assert result["value"][0]["ratio"] is None


def test_report_prices_native_requests_before_grouping(tmp_path, monkeypatch):
    prices = PriceTable()
    prices.models["usage-proof-context"] = {
        "input_cost_per_token": Decimal("0.000001"),
        "input_cost_per_token_above_272k_tokens": Decimal("0.000002"),
    }
    monkeypatch.setattr("romper.usage.store.PriceTable", lambda: prices)
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "host",
        batch(
            record("a", model="usage-proof-context", counts=Counts(200000)),
            record("b", model="usage-proof-context", counts=Counts(200000)),
        ),
    )

    result = report(ledger)

    assert len(result["buckets"]) == 1
    assert result["totals"]["input"] == 400000
    assert Decimal(result["totals"]["cost_usd"]) == Decimal("0.4")
    assert Decimal(result["value"][0]["api_equivalent_usd"]) == Decimal("0.4")


def test_narrow_report_skips_old_pricing_but_preserves_lifetime_and_monthly_values(
    tmp_path, monkeypatch
):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "host",
        batch(
            record("old", model="history-sentinel", at=NOW.replace(month=9)),
            record("selected", counts=Counts(100)),
            record("other-hour", at=NOW + timedelta(hours=1), counts=Counts(100)),
        ),
    )
    ledger.ingest(
        "host",
        batch(
            record("untimed", agent="hermes", at=None, counts=Counts(7)),
            agent="hermes",
            status="unallocated",
        ),
    )
    ledger.ingest("sync-other", batch(record("other-machine", counts=Counts(300))))
    ledger.ingest(
        "sync-other",
        batch(
            record("other-untimed", agent="hermes", at=None, counts=Counts(13)),
            agent="hermes",
            status="unallocated",
        ),
    )
    ledger.set_plan("claude", Decimal(20))
    price = ledger.prices.price

    def selected_price(model, counts):
        assert model != "history-sentinel", "old history must not be priced"
        return price(model, counts)

    monkeypatch.setattr(ledger.prices, "price", selected_price)
    selection = {
        "period": "hour",
        "start": NOW.isoformat(),
        "end": (NOW + timedelta(hours=1)).isoformat(),
        "machine": "host",
        "now": NOW,
    }
    result = ledger.report(**selection)
    assert len(result["buckets"]) == 1
    assert result["totals"]["input"] == 100
    assert [(row["machine"], row["input"]) for row in result["unallocated"]] == [
        ("host", 7)
    ]
    value = next(row for row in result["value"] if row["agent"] == "claude")
    assert Decimal(value["api_equivalent_usd"]) == Decimal("0.0015")
    assert Decimal(value["ratio"]) == Decimal("0.000075")
    filtered = ledger.report(**selection, agent="claude", model="claude-sonnet-4-6")
    assert filtered["totals"]["input"] == 100
    assert filtered["unallocated"] == []


def test_historical_only_machine_without_coverage_remains_visible(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "sync-history",
        Batch((record(at=NOW.replace(month=9)),), (), (), NOW),
    )
    result = report(
        ledger, start=NOW.isoformat(), end=(NOW + timedelta(hours=1)).isoformat()
    )
    assert result["buckets"] == []
    assert [(row["machine"], row["status"]) for row in result["coverage"]] == [
        ("sync-history", "unavailable")
    ]
    assert [(row["machine"], row["status"]) for row in result["quotas"]] == [
        ("sync-history", "unknown")
    ]


def test_machines_and_models_are_independent_and_utc_buckets_regroup(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "host",
        batch(
            record("a", at=NOW.replace(hour=0)),
            record("b", at=NOW.replace(hour=1), model="claude-opus-4-6"),
        ),
    )
    ledger.ingest("sync-mac", batch(record("a", at=NOW.replace(day=27))))
    assert len(report(ledger, period="hour")["buckets"]) == 3
    assert len(report(ledger, period="day")["buckets"]) == 3
    assert len(report(ledger, period="month")["buckets"]) == 3
    assert report(ledger, machine="sync-mac")["totals"]["input"] == 100
    assert report(ledger, model="claude-opus-4-6")["totals"]["input"] == 100
    assert (
        report(ledger, start="2026-10-28", end="2026-10-29")["totals"]["input"] == 200
    )
    assert (
        report(ledger, start="2026-10-27", end="2026-10-28")["totals"]["input"] == 100
    )


def test_same_model_hours_collapse_by_day_and_month(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "host",
        batch(record("a", at=NOW.replace(hour=0)), record("b", at=NOW.replace(hour=1))),
    )
    assert len(report(ledger, period="hour")["buckets"]) == 2
    day = report(ledger, period="day")
    assert len(day["buckets"]) == 1
    assert day["buckets"][0]["input"] == 200
    assert len(report(ledger, period="month")["buckets"]) == 1


def test_transaction_rolls_back_when_storage_fails_mid_batch(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record("before")))
    with sqlite3.connect(ledger.path) as connection:
        connection.execute(
            """CREATE TRIGGER fail_insert BEFORE INSERT ON events
            WHEN NEW.input=12345
            BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError):
        ledger.ingest(
            "host", batch(record("new1"), record("new2", counts=Counts(12345)))
        )
    assert report(ledger)["totals"]["input"] == 100
    with sqlite3.connect(ledger.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_older_metadata_never_overwrites_newer_observations(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    later = NOW + timedelta(minutes=10)
    latest = Quota(
        "claude",
        "known",
        "claude-statusline",
        later,
        (QuotaWindow("five_hour", 30, NOW + timedelta(hours=2)),),
    )
    older = Quota("claude", "unknown", "unknown", NOW, reason="unavailable")
    ledger.ingest("host", batch(record(observed=later), now=later, quotas=(latest,)))
    ledger.ingest("host", batch(now=NOW, status="partial", quotas=(older,)))
    result = ledger.report(now=later, agent="claude")
    assert result["coverage"][0]["status"] == "complete"
    assert result["quotas"][0]["status"] == "known"
    assert result["quotas"][0]["windows"][0]["used_percent"] == 30


def test_incomparable_count_revisions_are_partial_without_mixed_maxima(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    later = NOW + timedelta(seconds=1)
    ledger.ingest(
        "host", batch(record(counts=Counts(90, 15, 20, 5), observed=later), now=later)
    )
    result = report(ledger)
    assert result["totals"]["input"] == 100
    assert result["totals"]["output"] == 10
    assert result["coverage"][0]["status"] == "partial"


def test_retained_conflict_survives_unrelated_scan_and_stale_replays(tmp_path):
    path = tmp_path / "usage.db"
    ledger = Ledger(path)
    ledger.ingest("host", batch(record()))
    ledger.ingest("sync-other", batch(record("other-machine")))
    ledger.ingest(
        "host",
        batch(
            record("other-agent", agent="codex", model="gpt-5.4", counts=Counts(100)),
            agent="codex",
        ),
    )
    ledger.set_plan("claude", Decimal(20))
    disputed = NOW + timedelta(minutes=1)
    ledger.ingest(
        "host",
        batch(record(counts=Counts(90, 15, 20, 5), observed=disputed), now=disputed),
    )
    for observed in (None, NOW, disputed):
        ledger = Ledger(path)
        later = NOW + timedelta(minutes=2)
        records = [record("unrelated", counts=Counts(1), observed=later)]
        if observed is not None:
            records.append(record(observed=observed))
        ledger.ingest("host", batch(*records, now=later))
        result = report(Ledger(path, read_only=True), machine="host")
        assert result["totals"]["input"] == 101
        assert result["coverage"][0]["status"] == "partial"
        assert result["coverage"][0]["reason"] == "conflicting-accounting-records"
        assert result["totals"]["cost_usd"] is None
        assert result["value"][0]["ratio"] is None
        assert report(ledger, machine="sync-other")["totals"]["cost_usd"] is not None
        assert ledger.report(now=NOW, agent="codex")["totals"]["cost_usd"] is not None

    corrected = NOW + timedelta(minutes=3)
    ledger.ingest(
        "host",
        batch(record(counts=Counts(110, 20, 20, 5), observed=corrected), now=corrected),
    )
    result = report(Ledger(path, read_only=True), machine="host")
    assert result["totals"]["input"] == 111
    assert result["coverage"][0]["status"] == "complete"
    assert result["totals"]["cost_usd"] is not None
    assert result["value"][0]["ratio"] is not None


def test_legacy_conflict_warning_survives_schema_upgrade_and_unrelated_scan(tmp_path):
    path = tmp_path / "usage.db"
    ledger = Ledger(path)
    ledger.ingest("host", batch(record(), record("second")))
    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
        if "conflict_at" in columns:
            connection.execute("ALTER TABLE events DROP COLUMN conflict_at")
        connection.execute(
            "UPDATE coverage SET status='partial',reason='conflicting-accounting-records'"
        )
    later = NOW + timedelta(minutes=1)
    Ledger(path).ingest(
        "host", batch(record("unrelated", counts=Counts(1), observed=later), now=later)
    )
    result = report(Ledger(path, read_only=True))
    assert result["totals"]["input"] == 201
    assert result["coverage"][0]["status"] == "partial"
    assert result["totals"]["cost_usd"] is None
    corrected = NOW + timedelta(minutes=2)
    Ledger(path).ingest("host", batch(record(observed=corrected), now=corrected))
    assert report(Ledger(path))["coverage"][0]["status"] == "partial"
    Ledger(path).ingest(
        "host", batch(record("second", observed=corrected), now=corrected)
    )
    assert report(Ledger(path))["coverage"][0]["status"] == "complete"


@pytest.mark.parametrize("conflict", ["model", "timestamp"])
def test_retained_identity_conflict_survives_unrelated_scan(tmp_path, conflict):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record(agent="codex", model="gpt-5.4"), agent="codex"))
    later = NOW + timedelta(minutes=1)
    disputed = record(
        agent="codex",
        model="gpt-5.2" if conflict == "model" else "gpt-5.4",
        at=NOW + timedelta(seconds=1) if conflict == "timestamp" else NOW,
        observed=later,
    )
    ledger.ingest("host", batch(disputed, now=later, agent="codex"))
    later += timedelta(minutes=1)
    ledger.ingest(
        "host",
        batch(
            record("unrelated", agent="codex", model="gpt-5.4", observed=later),
            now=later,
            agent="codex",
        ),
    )
    result = ledger.report(now=NOW, agent="codex")
    assert result["totals"]["input"] == 200
    assert result["coverage"][0]["status"] == "partial"
    assert result["totals"]["cost_usd"] is None


@pytest.mark.parametrize("conflict", ["counts", "model", "timestamp"])
def test_older_dispute_cannot_reopen_resolved_event(tmp_path, conflict):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest(
        "host",
        batch(
            record(agent="codex", model="gpt-5.4", counts=Counts(100, 10)),
            agent="codex",
        ),
    )
    disputed_at = NOW + timedelta(minutes=1)
    disputed = batch(
        record(
            agent="codex",
            model="gpt-5.2" if conflict == "model" else "gpt-5.4",
            at=NOW + timedelta(seconds=1) if conflict == "timestamp" else NOW,
            counts=Counts(90, 15) if conflict == "counts" else Counts(100, 10),
            observed=disputed_at,
        ),
        now=disputed_at,
        agent="codex",
    )
    ledger.ingest("host", disputed)
    corrected_at = NOW + timedelta(minutes=3)
    ledger.ingest(
        "host",
        batch(
            record(
                agent="codex",
                model="gpt-5.4",
                counts=Counts(110, 12),
                observed=corrected_at,
            ),
            now=corrected_at,
            agent="codex",
        ),
    )
    before = ledger.report(now=NOW, agent="codex")
    assert before["coverage"][0]["status"] == "complete"
    assert before["totals"]["cost_usd"] is not None
    ledger.ingest("host", disputed)
    assert ledger.report(now=NOW, agent="codex") == before


def test_monthly_value_requires_coverage_for_every_contributing_machine(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    ledger.ingest("sync-mac", Batch((record(),), (), (), NOW))
    ledger.set_plan("claude", Decimal(20))
    result = report(ledger)
    assert result["totals"]["input"] == 200
    assert result["totals"]["cost_usd"] is None
    assert result["value"][0]["api_equivalent_usd"] is None
    assert result["value"][0]["ratio"] is None
    ledger.ingest("sync-mac", batch())
    value = report(ledger)["value"][0]
    assert Decimal(value["api_equivalent_usd"]) == Decimal("0.00094950")
    assert Decimal(value["ratio"]) == Decimal("0.000047475")
    ledger.ingest("sync-empty", batch(status="partial"))
    assert report(ledger)["value"][0]["ratio"] is None


def test_unknown_models_and_unallocated_counters_stay_explicit(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record(model="unpriced-model")))
    hermes = record("hermes", agent="hermes", at=None, model="gpt-5.4")
    ledger.ingest("host", batch(hermes, agent="hermes", status="unallocated"))
    result = ledger.report(now=NOW)
    assert result["totals"]["input"] == 100
    assert result["totals"]["unpriced"] is True
    assert result["totals"]["cost_usd"] is None
    assert result["unallocated"][0]["input"] == 100
    assert result["unallocated"][0]["cost_usd"] is None
    assert sorted(item["agent"] for item in result["coverage"]) == sorted(AGENTS)
    assert all(item["ratio"] is None for item in result["value"])


def test_monthly_plan_price_is_counted_once_across_machines(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    ledger.ingest("sync-mac", batch(record()))
    ledger.set_plan("claude", Decimal(20))
    value = report(ledger)["value"][0]
    assert value["monthly_usd"] == "20"
    assert Decimal(value["api_equivalent_usd"]) == Decimal("0.00094950")
    assert Decimal(value["ratio"]) == Decimal("0.000047475")
    with pytest.raises(ValueError):
        ledger.set_plan("claude", Decimal("NaN"))


def test_read_only_report_never_creates_or_changes_permissions(tmp_path):
    path = tmp_path / "usage.db"
    reader = Ledger(path, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        reader.report(now=NOW)
    assert not path.exists()
    with pytest.raises(ValueError):
        reader.ingest("host", batch())
    writer = Ledger(path)
    writer.ingest("host", batch(record()))
    assert path.stat().st_mode & 0o777 == 0o640
    path.chmod(0o440)
    assert report(reader)["totals"]["input"] == 100
    assert path.stat().st_mode & 0o777 == 0o440


def test_database_recreation_preserves_directory_group_and_reader_mode(tmp_path):
    directory = tmp_path / "ledger"
    directory.mkdir(mode=0o2750)
    directory.chmod(0o2750)
    ledger = Ledger(directory / "usage.db")
    for _ in range(2):
        ledger.ingest("host", batch(record()))
        assert ledger.path.stat().st_gid == directory.stat().st_gid
        assert ledger.path.stat().st_mode & 0o777 == 0o640
        assert report(Ledger(ledger.path, read_only=True))["totals"]["input"] == 100
        ledger.path.unlink()


@pytest.mark.parametrize("machine", ["mac", "../host", "sync-", "host/child"])
def test_machine_names_cannot_escape_the_ledger(tmp_path, machine):
    with pytest.raises(ValueError):
        Ledger(tmp_path / "usage.db").ingest(machine, batch())


def test_a_write_restores_the_ledger_reader_mode(tmp_path):
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    ledger.path.chmod(0o600)
    ledger.set_plan("claude", Decimal(20))
    assert ledger.path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("entry", ["fifo", "directory", "symlink", "other-owner"])
def test_a_write_refuses_a_ledger_that_is_not_its_own_regular_file(
    tmp_path, monkeypatch, entry
):
    path = tmp_path / "usage.db"
    if entry == "fifo":
        os.mkfifo(path)
    elif entry == "directory":
        path.mkdir()
    elif entry == "symlink":
        Ledger(tmp_path / "target.db").ingest("host", batch(record()))
        path.symlink_to(tmp_path / "target.db")
    else:
        Ledger(path).ingest("host", batch(record()))
        owner = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    with pytest.raises(ValueError):
        Ledger(path).set_plan("claude", Decimal(20))


# Another process's write, such as the host timer's refresh: it takes the write
# lock, then commits, waiting up to 60 s for live reads to end.
_WRITE = (
    "import sqlite3, sys\n"
    "conn = sqlite3.connect(sys.argv[1], timeout=60, isolation_level=None)\n"
    "conn.execute('BEGIN IMMEDIATE')\n"
    "conn.execute(\"INSERT INTO plans VALUES ('codex', '20')\")\n"
    "print('locked', flush=True)\n"
    "conn.execute('COMMIT')\n"
)


def test_a_ledger_write_keeps_the_lock_a_live_read_holds(tmp_path):
    """The web server runs a report and a sync's ingest in one process. Closing
    a descriptor on the ledger drops every lock this process holds on it,
    including the live report's, so another process's pending write could
    commit under that report, and the report's later reads would see it (#79)."""
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    with ledger._connection() as held:
        held.execute("SELECT count(*) FROM coverage").fetchone()
        writer = subprocess.Popen(
            [sys.executable, "-c", _WRITE, str(ledger.path)],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert writer.stdout.readline() == "locked\n"
            # The ingest waits for the live read and gives up after 10 s.
            with pytest.raises(sqlite3.OperationalError):
                ledger.ingest("host", batch(record("second")))
            assert held.execute("SELECT count(*) FROM plans").fetchone()[0] == 0
        except BaseException:
            writer.kill()
            writer.wait()
            raise
    assert writer.wait(timeout=60) == 0
    assert ledger.report(now=NOW, agent="codex")["value"][0]["monthly_usd"] == "20"


def _own_locks(path: Path) -> list[str]:
    """This process's POSIX record locks on the file at path, from /proc/locks."""
    inode = f":{os.stat(path).st_ino}"
    pid = str(os.getpid())
    lines = Path("/proc/locks").read_text().splitlines()
    return [
        line
        for line in lines
        if pid in line.split() and any(f.endswith(inode) for f in line.split())
    ]


def test_the_first_ledger_write_keeps_a_lock_taken_as_the_file_appears(
    tmp_path, monkeypatch
):
    """Closing a descriptor on the ledger drops the locks of every live
    connection in this process, and the first write creates the file. A live
    read can take its lock the moment the file appears, so the new file must
    reach its path with no descriptor of this process open on it (#79)."""
    ledger = Ledger(tmp_path / "usage.db")
    live = []
    survived = []
    real_open, real_link, real_connect = os.open, os.link, sqlite3.connect

    def read_the_ledger():
        read = real_connect(ledger.path, timeout=0)
        read.execute("BEGIN")
        read.execute("SELECT count(*) FROM sqlite_master").fetchone()
        live.append(read)
        assert _own_locks(ledger.path), "the live read took no lock"

    def is_the_ledger(value):
        return isinstance(value, str | Path) and Path(value) == ledger.path

    def watched_open(path, *arguments, **keywords):
        descriptor = real_open(path, *arguments, **keywords)
        if is_the_ledger(path) and not live:
            read_the_ledger()
        return descriptor

    def watched_link(source, target, *arguments, **keywords):
        real_link(source, target, *arguments, **keywords)
        if is_the_ledger(target) and not live:
            read_the_ledger()

    def watched_connect(*arguments, **keywords):
        # The write opens the ledger: its file check is over. The live read
        # must still hold its lock here, and then ends so the write can commit.
        if live and not survived:
            survived.append(_own_locks(ledger.path))
            live.pop().close()
        return real_connect(*arguments, **keywords)

    monkeypatch.setattr(os, "open", watched_open)
    monkeypatch.setattr(os, "link", watched_link)
    monkeypatch.setattr(sqlite3, "connect", watched_connect)
    try:
        assert ledger.ingest("host", batch(record()))["inserted"] == 1
    finally:
        for read in live:
            read.close()
    assert survived and survived[0], "the write dropped the live read's lock"


def test_a_write_leaves_no_staged_file_beside_the_ledger(tmp_path):
    """A new ledger is staged under a temporary name in its own directory. The
    name is gone whether the write published it or an existing ledger won."""
    ledger = Ledger(tmp_path / "usage.db")
    ledger.ingest("host", batch(record()))
    assert sorted(item.name for item in tmp_path.iterdir()) == ["usage.db"]
    ledger.set_plan("claude", Decimal(20))
    assert sorted(item.name for item in tmp_path.iterdir()) == ["usage.db"]
