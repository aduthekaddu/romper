"""[host] Compare a populated UTC day with privately captured ccusage JSON."""

import argparse
import json
import os
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from romper.usage.model import Counts
from romper.usage.parsers import collect
from romper.usage.prices import PriceTable

FIELDS = ("input", "output", "cache_read", "cache_write")


class Inconclusive(ValueError):
    pass


def counts(row):
    cached = row.get("cacheReadTokens", row.get("cachedInputTokens", 0))
    written = row.get("cacheCreationTokens", row.get("cacheWriteTokens", 0))
    incoming = row["inputTokens"]
    if any(
        type(value) is not int
        for value in (incoming, row["outputTokens"], cached, written)
    ):
        raise Inconclusive("reference token categories are invalid")
    if "cachedInputTokens" in row and "cacheReadTokens" not in row:
        incoming -= cached + written
    result = (incoming, row["outputTokens"], cached, written)
    if any(value < 0 for value in result):
        raise Inconclusive("reference token categories are invalid")
    return result


def reference(payload, agent, day):
    if not isinstance(payload, dict):
        raise Inconclusive("reference daily schema is unsupported")
    rows = payload.get("daily", payload.get("data"))
    if not isinstance(rows, list):
        raise Inconclusive("reference daily schema is unsupported")
    result = defaultdict(lambda: [0, 0, 0, 0])
    for row in rows:
        if not isinstance(row, dict):
            raise Inconclusive("reference daily row is unsupported")
        if row.get("date", row.get("period")) != day:
            continue
        if "agents" in row:
            if not isinstance(row["agents"], list) or any(
                not isinstance(entry, dict) for entry in row["agents"]
            ):
                raise Inconclusive("reference agent rows are unsupported")
            selected = [entry for entry in row["agents"] if entry.get("agent") == agent]
            if len(selected) != 1:
                raise Inconclusive("reference lacks the requested agent")
            row = selected[0]
        elif row.get("agent", agent) not in (agent, "all"):
            continue
        breakdowns = row.get("modelBreakdowns")
        if breakdowns is None and isinstance(row.get("models"), dict):
            if any(not isinstance(usage, dict) for usage in row["models"].values()):
                raise Inconclusive("reference model rows are unsupported")
            breakdowns = [
                {"modelName": model, **usage} for model, usage in row["models"].items()
            ]
        if not isinstance(breakdowns, list):
            raise Inconclusive("reference needs per-model token breakdowns")
        for entry in breakdowns:
            if not isinstance(entry, dict):
                raise Inconclusive("reference model row is unsupported")
            model = entry.get("modelName", entry.get("model"))
            if not isinstance(model, str) or not model:
                raise Inconclusive("reference model identity is missing")
            for index, value in enumerate(counts(entry)):
                result[model][index] += value
    if not sum(sum(values) for values in result.values()):
        raise Inconclusive("reference day has no usage")
    return dict(result)


def reprice(models, table):
    total = Decimal(0)
    for model, values in models.items():
        cost = table.price(model, Counts(*values))
        if cost is None:
            raise Inconclusive("reference model has no pinned price")
        total += cost
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--claude-json", type=Path, required=True)
    parser.add_argument("--codex-json", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    args.out.mkdir(parents=True, mode=0o700, exist_ok=False)
    start = datetime.combine(args.day, datetime.min.time(), UTC)
    end = start + timedelta(days=1)
    batch = collect(args.home)
    table = PriceTable()
    results = {}
    for agent, path in (("claude", args.claude_json), ("codex", args.codex_json)):
        try:
            coverage = next(item for item in batch.coverage if item.agent == agent)
            if coverage.status != "complete":
                raise Inconclusive("native source coverage is incomplete")
            actual = defaultdict(lambda: [0, 0, 0, 0])
            for record in batch.records:
                if record.agent != agent or record.timestamp is None:
                    continue
                if start <= record.timestamp < end:
                    for index, field in enumerate(FIELDS):
                        actual[record.model][index] += getattr(record.counts, field)
            if not sum(sum(values) for values in actual.values()):
                raise Inconclusive("native day has no usage")
            expected = reference(
                json.loads(path.read_text()), agent, args.day.isoformat()
            )
            same_tokens = dict(actual) == expected
            actual_cost, expected_cost = (
                reprice(actual, table),
                reprice(expected, table),
            )
            results[agent] = {
                "verdict": "PASS"
                if same_tokens and actual_cost == expected_cost
                else "FAIL",
                "per_model_tokens_equal": same_tokens,
                "repriced_model_totals_equal": actual_cost == expected_cost,
                "models_checked": len(expected),
                "token_records_checked": sum(
                    record.agent == agent
                    and record.timestamp is not None
                    and start <= record.timestamp < end
                    for record in batch.records
                ),
            }
        except (Inconclusive, OSError, ValueError, KeyError, StopIteration):
            results[agent] = {
                "verdict": "BLOCKED",
                "reason": "missing data or unsupported reference schema; inspect private inputs",
            }
    report = {
        "utc_day": args.day.isoformat(),
        "price_revision": table.revision,
        "pricing_basis": "Both sets of per-model daily token totals use the same pinned table. This does not independently verify per-request pricing tiers.",
        "agents": results,
    }
    (args.out / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    return 0 if all(value["verdict"] == "PASS" for value in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
