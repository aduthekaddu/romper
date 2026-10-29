import importlib.util
import json
from decimal import Decimal
from pathlib import Path

from romper.usage.model import Counts
from romper.usage.prices import PriceTable


def test_pinned_table_prices_each_disjoint_category():
    table = PriceTable()
    assert table.price("claude-sonnet-4-6", Counts(100, 10, 20, 5)) == Decimal(
        "0.00047475"
    )
    assert table.price("openai/gpt-5.2-codex", Counts(100, 10, 20, 0)) == Decimal(
        "0.0003185"
    )
    assert len(table.revision) == 40
    assert len(table.source_sha256) == 64


def test_long_context_uses_per_event_threshold_rates():
    table = PriceTable()
    assert table.price("gpt-5.4", Counts(272001, 20, 30, 0)) == Decimal("1.360470")
    assert table.price("gpt-5.4", Counts(100, 20, 30, 0)) == Decimal("0.0005575")


def test_missing_nonzero_category_rate_and_model_are_unknown():
    table = PriceTable()
    assert table.price("model-that-does-not-exist", Counts(1)) is None
    assert table.price("gpt-5.4", Counts(cache_write=1)) is None
    assert table.price("gpt-5.4", Counts()) == 0


def test_price_extraction_is_deterministic_and_keeps_only_standard_rates():
    path = Path(__file__).resolve().parent.parent / "scripts/update-prices.py"
    spec = importlib.util.spec_from_file_location("update_prices", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = json.dumps(
        {
            "model": {
                "input_cost_per_token": 1e-6,
                "output_cost_per_token": 2e-6,
                "cache_read_input_token_cost": 1e-7,
                "input_cost_per_token_above_200k_tokens": 3e-6,
                "input_cost_per_token_priority": 9,
                "unrelated": "ignored",
            }
        }
    ).encode()
    first = module.extract(raw)
    assert first == module.extract(raw)
    assert first["models"]["model"] == {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 2e-6,
        "cache_read_input_token_cost": 1e-7,
        "input_cost_per_token_above_200k_tokens": 3e-6,
    }
