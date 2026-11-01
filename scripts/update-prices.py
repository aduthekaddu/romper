"""Extract standard per-token rates from an immutable LiteLLM download."""

import argparse
import hashlib
import json
import math
import re
from pathlib import Path

REVISION = "e63fc85b7b6db8ea1bc0f444f3b997de71898b66"
SOURCE_SHA256 = "52814e142c5b1b1f147730c80b6bf08d3ca97f7fbe6b2fa8e2e1dd41693e3810"
SOURCE = f"https://raw.githubusercontent.com/BerriAI/litellm/{REVISION}/model_prices_and_context_window.json"
RATE = re.compile(
    r"(?:input_cost_per_token|output_cost_per_token|cache_read_input_token_cost|cache_creation_input_token_cost)(?:_above_[0-9]+k_tokens)?"
)


def extract(source: bytes) -> dict:
    result = {}
    for model, item in sorted(json.loads(source).items()):
        if not isinstance(item, dict):
            continue
        rates = {
            key: value
            for key, value in sorted(item.items())
            if RATE.fullmatch(key)
            and type(value) in (int, float)
            and math.isfinite(value)
            and value >= 0
        }
        if "input_cost_per_token" in rates and "output_cost_per_token" in rates:
            result[model] = rates
    return {
        "source": SOURCE,
        "revision": REVISION,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "models": result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="download of the pinned LiteLLM source"
    )
    parser.add_argument("--output", type=Path, default=Path("romper/usage/prices.json"))
    args = parser.parse_args()
    raw = args.source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
        parser.error("source does not match the pinned LiteLLM digest")
    table = extract(raw)
    models = table.pop("models")
    lines = ["{"]
    lines.extend(
        f"  {json.dumps(key)}: {json.dumps(value)},"
        for key, value in sorted(table.items())
    )
    lines.append('  "models": {')
    entries = [
        f"    {json.dumps(name)}: {json.dumps(rates, sort_keys=True, separators=(',', ':'))}"
        for name, rates in models.items()
    ]
    lines.append(",\n".join(entries))
    lines.extend(["  }", "}"])
    args.output.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
