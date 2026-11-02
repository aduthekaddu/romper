import hashlib
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from romper import wall
from romper.usage.model import AGENTS, Batch, Counts, Coverage, Record
from romper.usage.store import Ledger

ROMPER = 1001


def test_cpu_percent_counts_iowait_as_idle():
    before = "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4\n"
    after = "cpu  150 0 150 750 150 0 0 0 0 0\n"
    assert wall.cpu_percent(before, after) == 50.0


def test_cpu_percent_is_zero_without_elapsed_time():
    line = "cpu  1 2 3 4 5 6 7 8 9 10\n"
    assert wall.cpu_percent(line, line) == 0.0


def test_memory_subtracts_available_from_total():
    meminfo = "MemTotal:       16000 kB\nMemFree:  1 kB\nMemAvailable:    4000 kB\n"
    assert wall.memory(meminfo) == (12000 * 1024, 16000 * 1024)


def _process(proc, pid, uid, argv, exe=None):
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    if exe is not None:
        (entry / "exe").symlink_to(exe)


def test_running_agents_match_binary_or_script_for_the_romper_user(tmp_path):
    bins = tmp_path / "bin"
    bins.mkdir()
    for name in ("claude", "codex", "hermes", "chrome", "python3"):
        (bins / name).write_text("")
    proc = tmp_path / "proc"
    _process(proc, 101, ROMPER, ["claude"], exe=bins / "claude")
    _process(proc, 102, ROMPER + 1, ["codex"], exe=bins / "codex")
    _process(proc, 103, ROMPER, ["python3", str(bins / "hermes")], exe=bins / "python3")
    _process(proc, 104, ROMPER, ["chrome"], exe=bins / "chrome")
    _process(proc, 105, ROMPER, ["claude-helper"])
    _process(proc, 106, ROMPER, ["claude", "--child"], exe=bins / "claude")
    (proc / "self").mkdir()
    apps = {
        "claude-code": wall.Agent("Claude Code", bins / "claude"),
        "codex": wall.Agent("Codex", bins / "codex"),
        "hermes": wall.Agent("Hermes", bins / "hermes"),
        "chrome": wall.Agent("Google Chrome", bins / "chrome"),
    }
    assert wall.running_agents(proc, ROMPER, apps) == [
        {"id": "claude-code", "name": "Claude Code"},
        {"id": "hermes", "name": "Hermes"},
    ]


def test_running_agents_match_a_script_app_by_its_checkout(tmp_path):
    checkout = tmp_path / "home" / ".hermes" / "hermes-agent"
    python = tmp_path / "tools" / "python3"
    python.parent.mkdir()
    python.write_text("")
    proc = tmp_path / "proc"
    code = f"import sys\nsys.path.insert(0, '{checkout}')\nmain()"
    _process(proc, 301, ROMPER, [str(python), "-I", "-c", code], exe=python)
    _process(proc, 302, ROMPER + 1, [str(python), "-I", "-c", code], exe=python)
    _process(proc, 303, ROMPER, [str(python), "-c", "print(1)"], exe=python)
    apps = {
        "hermes": wall.Agent("Hermes Agent", checkout / ".hermes/bin/hermes", checkout)
    }
    assert wall.running_agents(proc, ROMPER, apps) == [
        {"id": "hermes", "name": "Hermes Agent"}
    ]


def test_running_agents_ignore_another_program_naming_the_checkout(tmp_path):
    checkout = tmp_path / "home" / ".hermes" / "hermes-agent"
    editor = tmp_path / "bin" / "editor"
    editor.parent.mkdir()
    editor.write_text("")
    proc = tmp_path / "proc"
    _process(proc, 401, ROMPER, [str(editor), str(checkout / "README.md")], exe=editor)
    apps = {
        "hermes": wall.Agent("Hermes Agent", checkout / ".hermes/bin/hermes", checkout)
    }
    assert wall.running_agents(proc, ROMPER, apps) == []


def test_running_agents_skip_processes_that_vanish(tmp_path):
    proc = tmp_path / "proc"
    (proc / "200").mkdir(parents=True)
    agents = {"codex": wall.Agent("Codex", tmp_path)}
    assert wall.running_agents(proc, ROMPER, agents) == []


def _record(day: str, seed: str, input_tokens: int) -> Record:
    moment = datetime.fromisoformat(day + "T09:00:00+00:00")
    return Record(
        "claude",
        hashlib.sha256(seed.encode()).hexdigest(),
        "claude-sonnet-4-6",
        moment,
        Counts(input_tokens, 10, 20, 30),
        moment,
    )


def _ingest(ledger: Ledger, machine: str, *records: Record, agents=("claude",)):
    now = datetime(2026, 11, 15, 12, tzinfo=UTC)
    coverage = tuple(Coverage(agent, "complete", "", now) for agent in agents)
    ledger.ingest(machine, Batch(records, coverage, (), now))


def test_usage_today_counts_only_today_on_this_host(tmp_path):
    database = tmp_path / "usage.sqlite3"
    ledger = Ledger(database)
    _ingest(
        ledger,
        "host",
        _record("2026-11-15", "today", 100),
        _record("2026-11-14", "yesterday", 5000),
        _record("2026-11-03", "this-month", 7000),
    )
    _ingest(ledger, "sync-mac", _record("2026-11-15", "mac-today", 9000))
    usage = wall.usage_today(database, datetime(2026, 11, 15, 12, tzinfo=UTC))
    assert usage["day"] == "2026-11-15"
    assert usage["tokens"] == 100 + 10 + 20 + 30
    assert usage["cost_complete"] is False
    assert Decimal(usage["cost_usd"]) > 0


def test_usage_today_is_complete_only_when_every_agent_is_covered(tmp_path):
    database = tmp_path / "usage.sqlite3"
    _ingest(
        Ledger(database), "host", _record("2026-11-15", "today", 100), agents=AGENTS
    )
    usage = wall.usage_today(database, datetime(2026, 11, 15, 12, tzinfo=UTC))
    assert usage["cost_complete"] is True
    assert Decimal(usage["cost_usd"]) > 0


def test_usage_today_has_no_cost_when_nothing_is_priced(tmp_path):
    database = tmp_path / "usage.sqlite3"
    _ingest(Ledger(database), "host")
    usage = wall.usage_today(database, datetime(2026, 11, 15, 12, tzinfo=UTC))
    assert usage["tokens"] == 0
    assert usage["cost_usd"] is None


SERVICE_DONE = {
    "LoadState": "loaded",
    "ActiveState": "inactive",
    "Result": "success",
    "ExecMainExitTimestamp": "Sun 2026-11-01 21:00:50 UTC",
}
TIMER_ON = {
    "LoadState": "loaded",
    "ActiveState": "active",
    "NextElapseUSecRealtime": "Sun 2026-11-01 22:01:20 UTC",
}


@pytest.mark.parametrize(
    ("configured", "service", "timer", "state"),
    [
        (False, SERVICE_DONE, TIMER_ON, "not-configured"),
        (True, SERVICE_DONE, TIMER_ON | {"LoadState": "not-found"}, "not-configured"),
        (True, SERVICE_DONE | {"ActiveState": "activating"}, TIMER_ON, "running"),
        (
            True,
            SERVICE_DONE | {"ActiveState": "active"},
            TIMER_ON | {"ActiveState": "inactive"},
            "running",
        ),
        (True, SERVICE_DONE, TIMER_ON | {"ActiveState": "inactive"}, "paused"),
        (
            True,
            SERVICE_DONE | {"ExecMainExitTimestamp": ""},
            TIMER_ON,
            "no-run-since-boot",
        ),
        (True, SERVICE_DONE, TIMER_ON, "ok"),
        (True, SERVICE_DONE | {"Result": "exit-code"}, TIMER_ON, "failed"),
    ],
)
def test_backup_state_follows_the_state_table(configured, service, timer, state):
    assert wall.backup_state(configured, service, timer)["state"] == state


def test_backup_state_reports_times_as_iso_utc():
    assert wall.backup_state(True, SERVICE_DONE, TIMER_ON) == {
        "state": "ok",
        "last_finished": "2026-11-01T21:00:50Z",
        "next_run": "2026-11-01T22:01:20Z",
    }


def test_backup_state_has_no_next_run_when_paused():
    timer = TIMER_ON | {"ActiveState": "inactive", "NextElapseUSecRealtime": ""}
    assert wall.backup_state(True, SERVICE_DONE, timer)["next_run"] is None


def test_systemd_properties_parse_key_value_lines():
    assert wall.properties("A=1\nB=x=y\n\nC=\n") == {"A": "1", "B": "x=y", "C": ""}


def _wall(**readers):
    return wall.Wall(
        readers=readers,
        capture=lambda: b"",
        clock=lambda: datetime(2026, 11, 15, 12, tzinfo=UTC),
    )


def test_snapshot_keys_every_section_by_machine():
    def broken():
        raise OSError("ledger missing")

    result = wall.snapshot(
        _wall(
            health=lambda: {"cpu_percent": 1.0},
            agents=list,
            usage=broken,
            backup=lambda: {"state": "ok"},
        )
    )
    assert result == {
        "generated_at": "2026-11-15T12:00:00Z",
        "machines": [
            {
                "id": "host",
                "desktop_url": "/",
                "thumbnail_url": "/romper/api/wall/machines/host/thumbnail",
                "health": {"cpu_percent": 1.0},
                "agents": [],
                "usage": None,
                "backup": {"state": "ok"},
            }
        ],
    }


@pytest.mark.parametrize("document", ['{"apps": []}\n', "[]\n"])
def test_snapshot_hides_an_unreadable_app_state(tmp_path, monkeypatch, document):
    state = tmp_path / "apps.json"
    state.write_text(document)
    read_state = wall.apps.read_state
    monkeypatch.setattr(wall.apps, "read_state", lambda: read_state(state))
    result = wall.snapshot(
        _wall(health=lambda: {"cpu_percent": 1.0}, agents=wall.installed_agents)
    )
    machine = result["machines"][0]
    assert machine["agents"] is None
    assert machine["health"] == {"cpu_percent": 1.0}


def test_snapshot_does_not_hide_unexpected_errors():
    def bug():
        raise KeyError("bug")

    with pytest.raises(KeyError):
        wall.snapshot(_wall(health=bug))
