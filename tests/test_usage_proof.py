import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import usage_parity
import usage_smoke
from usage_parity import Inconclusive, reference
from usage_smoke import browser_proof, seed


def test_reference_compares_four_disjoint_claude_categories():
    payload = {
        "daily": [
            {
                "date": "2026-10-28",
                "modelBreakdowns": [
                    {
                        "modelName": "claude-sonnet-4-6",
                        "inputTokens": 100,
                        "outputTokens": 20,
                        "cacheReadTokens": 30,
                        "cacheCreationTokens": 40,
                    }
                ],
            }
        ]
    }
    assert reference(payload, "claude", "2026-10-28") == {
        "claude-sonnet-4-6": [100, 20, 30, 40]
    }


def test_legacy_codex_reference_excludes_cached_input_once():
    payload = {
        "daily": [
            {
                "date": "2026-10-28",
                "models": {
                    "gpt-5.2-codex": {
                        "inputTokens": 200,
                        "outputTokens": 60,
                        "cachedInputTokens": 50,
                    }
                },
            }
        ]
    }
    assert reference(payload, "codex", "2026-10-28") == {
        "gpt-5.2-codex": [150, 60, 50, 0]
    }


def test_reference_selects_agent_from_unified_daily_output():
    payload = {
        "daily": [
            {
                "period": "2026-10-28",
                "agents": [
                    {
                        "agent": "claude",
                        "modelBreakdowns": [
                            {
                                "modelName": "claude-sonnet-4-6",
                                "inputTokens": 10,
                                "outputTokens": 5,
                            }
                        ],
                    },
                    {
                        "agent": "codex",
                        "modelBreakdowns": [
                            {
                                "modelName": "gpt-5.2-codex",
                                "inputTokens": 100,
                                "outputTokens": 50,
                            }
                        ],
                    },
                ],
            }
        ]
    }
    assert reference(payload, "claude", "2026-10-28") == {
        "claude-sonnet-4-6": [10, 5, 0, 0]
    }


def test_empty_reference_cannot_pass_live_parity():
    with pytest.raises(Inconclusive, match="no usage"):
        reference({"daily": []}, "claude", "2026-10-28")


def test_negative_disjoint_reference_is_rejected():
    with pytest.raises(Inconclusive, match="invalid"):
        reference(
            {
                "daily": [
                    {
                        "date": "2026-10-28",
                        "models": {
                            "gpt-5.2-codex": {
                                "inputTokens": 5,
                                "cachedInputTokens": 10,
                                "outputTokens": 1,
                            }
                        },
                    }
                ]
            },
            "codex",
            "2026-10-28",
        )


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {"daily": [None]},
        {"daily": [{"date": "2026-10-29", "agents": [None]}]},
        {"daily": [{"date": "2026-10-29", "models": {"model": []}}]},
        {"daily": [{"date": "2026-10-29", "modelBreakdowns": [None]}]},
        {
            "daily": [
                {
                    "date": "2026-10-29",
                    "models": {
                        "model": {
                            "inputTokens": 100,
                            "outputTokens": 20,
                            "cachedInputTokens": "invalid",
                        }
                    },
                }
            ]
        },
    ],
)
def test_parity_reports_unsupported_types_as_blocked(
    tmp_path, monkeypatch, capsys, payload
):
    home = tmp_path / "home"
    seed(home, "2026-10-29T10:05:00Z")
    claude = tmp_path / "claude.json"
    claude.write_text(json.dumps(payload))
    codex = tmp_path / "codex.json"
    codex.write_text(
        json.dumps(
            {
                "daily": [
                    {
                        "date": "2026-10-29",
                        "models": {
                            "gpt-5.2-codex": {
                                "inputTokens": 200,
                                "outputTokens": 60,
                                "cachedInputTokens": 50,
                            }
                        },
                    }
                ]
            }
        )
    )
    out = tmp_path / "result"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "usage_parity.py",
            "--day",
            "2026-10-29",
            "--home",
            str(home),
            "--claude-json",
            str(claude),
            "--codex-json",
            str(codex),
            "--out",
            str(out),
        ],
    )
    assert usage_parity.main() == 1
    report = json.loads((out / "result.json").read_text())
    assert report["agents"]["claude"]["verdict"] == "BLOCKED"
    assert report["agents"]["codex"]["verdict"] == "PASS"
    assert json.loads(capsys.readouterr().out) == report


@pytest.mark.parametrize("empty_filter", [0, 1])
def test_browser_proof_rejects_empty_filtered_results(
    tmp_path, monkeypatch, empty_filter
):
    context = MagicMock()
    browser = context.__enter__.return_value.chromium.launch.return_value
    page = browser.new_page.return_value
    filters = [
        {"buckets": [{"machine": "sync-proof", "agent": "claude"}]},
        {"buckets": [{"machine": "sync-proof", "agent": "claude"}]},
    ]
    filters[empty_filter] = {"buckets": []}
    page.expect_response.return_value.__enter__.return_value.value.json.side_effect = [
        {"period": period} for period in ("hour", "day", "month")
    ] + filters
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=lambda: context),
    )
    with pytest.raises(AssertionError):
        browser_proof("http://localhost/romper/usage", tmp_path)


@pytest.mark.parametrize("hour", [0, 9, 12])
def test_smoke_seeds_syncable_usage_at_any_utc_hour(tmp_path, monkeypatch, hour):
    from romper.sync import decode_batch, encode_batch
    from romper.usage.parsers import collect

    now = datetime(2026, 10, 29, hour, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(timezone):
            return now

    class SeedChecked(Exception):
        pass

    original_seed = usage_smoke.seed

    def check_seed(home, stamp):
        original_seed(home, stamp)
        received = decode_batch(encode_batch(collect(home, now=now)))
        assert sum(item.counts.input for item in received.records) == 250
        assert len(received.records) == 2
        raise SeedChecked

    monkeypatch.setattr(usage_smoke, "datetime", Clock)
    monkeypatch.setattr(usage_smoke, "schedule", lambda: None)
    monkeypatch.setattr(usage_smoke, "seed", check_seed)
    monkeypatch.setattr(sys, "argv", ["usage_smoke.py", "--out", str(tmp_path / "out")])
    with pytest.raises(SeedChecked):
        usage_smoke.main()
