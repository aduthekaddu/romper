import json
import re
from decimal import Decimal
from importlib.resources import files

from romper.usage.model import Counts

RATES = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)
THRESHOLD = re.compile(r"_above_([0-9]+)k_tokens$")


class PriceTable:
    def __init__(self):
        data = json.loads(
            files("romper.usage").joinpath("prices.json").read_text(),
            parse_float=Decimal,
        )
        self.revision = data["revision"]
        self.source_sha256 = data["source_sha256"]
        self.models = data["models"]

    def price(self, model: str, counts: Counts) -> Decimal | None:
        rates = self.models.get(model)
        if rates is None:
            for prefix in ("anthropic/", "openai/", "xai/"):
                if model.startswith(prefix):
                    rates = self.models.get(model.removeprefix(prefix))
                    break
        if rates is None:
            return None
        context = counts.input + counts.cache_read + counts.cache_write
        applicable = sorted(
            {
                int(match[1])
                for key in rates
                if (match := THRESHOLD.search(key)) and context > int(match[1]) * 1000
            }
        )
        suffix = f"_above_{applicable[-1]}k_tokens" if applicable else ""
        result = Decimal(0)
        for key, count in zip(RATES, counts.values(), strict=True):
            if not count:
                continue
            rate = rates.get(key + suffix, rates.get(key))
            if rate is None:
                return None
            result += Decimal(str(rate)) * count
        return result
