import json
import os
import types

import pytest

pytest.importorskip("playwright.sync_api")

import wall_smoke


class FakeHost:
    def __init__(self, apps, fail_launch=None, totals=None):
        self.apps = apps
        self.fail_launch = fail_launch
        self.totals = totals
        self.commands = []
        self.launched = 0

    def as_romper(self, command):
        if self.totals is not None:
            return json.dumps({"totals": self.totals})
        return json.dumps(self.apps)

    def run(self, command):
        self.commands.append(command)
        if "pgrep -u romper" in command:
            return "501" if self.launched else ""
        if "readlink -f" in command:
            return "/opt/gui"
        if "readlink /proc/501/exe" in command:
            return "/opt/gui"
        if "apps launch" in command:
            if self.fail_launch and self.fail_launch in command:
                raise RuntimeError("launch failed")
            self.launched += 1
        return ""


@pytest.fixture
def fake_catalog(monkeypatch):
    recipes = {
        name: types.SimpleNamespace(
            id=name, command=None if name.startswith("gui") else name
        )
        for name in ("cli-a", "gui-a", "gui-b")
    }
    monkeypatch.setattr("romper.catalog.load", lambda: recipes)


def test_failed_agent_launch_stops_only_what_the_run_started(monkeypatch, fake_catalog):
    monkeypatch.setattr(wall_smoke, "fetch", lambda url: {"machines": [{"agents": []}]})
    host = FakeHost(
        [
            {"id": "cli-a", "installed": True, "kind": "cli"},
            {"id": "gui-a", "installed": True, "kind": "gui", "binary": "/opt/gui"},
            {"id": "gui-b", "installed": True, "kind": "gui", "binary": "/opt/gui"},
        ],
        fail_launch="gui-b",
    )

    with pytest.raises(RuntimeError, match="launch failed"):
        wall_smoke.check_agents(host, "http://wall", "/tmp/scratch")

    assert f"-L {wall_smoke.TMUX} kill-session -t cli-a" in " ".join(host.commands)
    assert "kill -TERM 501" in " ".join(host.commands)
    assert not any("kill-server" in command for command in host.commands)
    assert wall_smoke.TMUX == f"romper-wall-proof-{os.getpid()}"


TOTALS = {
    "input": 10,
    "output": 20,
    "cache_read": 20,
    "cache_write": 10,
    "priced_usd": "0.50",
    "cost_usd": "0.50",
}


def usage(cost: str, complete: bool) -> dict:
    return {
        "day": "2026-11-02",
        "tokens": 60,
        "cost_usd": cost,
        "cost_complete": complete,
    }


def test_usage_check_compares_cost_and_completeness(monkeypatch):
    monkeypatch.setattr(
        wall_smoke,
        "fetch",
        lambda url: {"machines": [{"usage": usage("0.50", True)}]},
    )
    assert wall_smoke.check_usage(FakeHost([], totals=TOTALS), "http://wall") == {
        "day": "2026-11-02",
        "tokens_match": True,
        "cost_match": True,
        "cost_complete_match": True,
    }


def test_usage_check_rejects_a_wrong_cost(monkeypatch):
    monkeypatch.setattr(
        wall_smoke,
        "fetch",
        lambda url: {"machines": [{"usage": usage("0.25", True)}]},
    )
    with pytest.raises(AssertionError, match="priced subtotal"):
        wall_smoke.check_usage(FakeHost([], totals=TOTALS), "http://wall")
