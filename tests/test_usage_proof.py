import pytest
from usage_parity import Inconclusive, reference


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
