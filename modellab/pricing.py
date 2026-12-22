"""What model calls cost. Prices live in data/prices.json with the date they were checked.

This module and gateway.py also run inside the gateway container, so they use only the standard library
and nothing else from ModelLab.
"""

import datetime
import json
from pathlib import Path

PRICE_FILE = Path(__file__).parent / "data" / "prices.json"
MAX_PRICE_AGE_DAYS = 90
KINDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
# Workspaces can be set to US-only inference, which costs 1.1 times the listed price. A request does not
# show this in advance, so limits assume it. Actual cost uses it only when the response reports it.
US_ONLY = 1.1


class Unpriceable(Exception):
    """A request or response whose cost cannot be worked out from the price table."""


def load_prices():
    return json.loads(PRICE_FILE.read_text(encoding="utf-8"))


def price_age_days(table, today=None):
    today = today or datetime.datetime.now(datetime.UTC).date()
    return (today - datetime.date.fromisoformat(table["as_of"])).days


def rates(prices, prompt_tokens):
    """USD per million tokens for one request. Some models cost more when the whole prompt is long."""
    above = prices.get("above")
    return above if above and prompt_tokens > above["prompt_tokens"] else prices


def tokens_from_usage(usage):
    """Sort the usage block of an API response into the kinds that have a price."""
    if not isinstance(usage, dict):
        raise Unpriceable("the response has no usage")
    speed, extra = usage.get("speed"), usage.get("server_tool_use") or {}
    if speed not in (None, "standard"):
        raise Unpriceable(f"the response was billed at speed {speed!r}")
    if any(extra.values()):
        raise Unpriceable("the response used server tools, which are billed separately")
    if [item.get("type") for item in usage.get("iterations") or []] not in ([], ["message"]):
        raise Unpriceable("the response was billed for several attempts, and its usage only shows the last")

    def count(name, source=usage):
        value = source.get(name)
        if value is None:
            return 0
        if type(value) is not int or value < 0:
            raise Unpriceable(f"usage has {name} = {value!r}")
        return value

    if usage.get("input_tokens") is None or usage.get("output_tokens") is None:
        raise Unpriceable("usage does not give input and output tokens")
    written, split = count("cache_creation_input_tokens"), usage.get("cache_creation") or {}
    five_minutes = min(written, count("ephemeral_5m_input_tokens", split))
    return {
        "input": count("input_tokens"),
        "cache_write_5m": five_minutes,
        # Anything not reported as a five-minute write counts at the higher price.
        "cache_write_1h": written - five_minutes,
        "cache_read": count("cache_read_input_tokens"),
        "output": count("output_tokens"),
    }


def cost(prices, tokens, *, us_only=False):
    """USD for one request."""
    rate = rates(prices, sum(tokens.values()) - tokens["output"])
    total = sum(tokens[kind] * rate[kind] for kind in KINDS) / 1_000_000
    return total * US_ONLY if us_only else total


def ceiling(prices, *, prompt_tokens, output_tokens, cache_writes):
    """The most a request can cost: nothing read from the cache, everything written to it.

    cache_writes is "1h", "5m" or None, from what the request asks for.
    """
    rate = rates(prices, prompt_tokens)
    per_prompt_token = rate[f"cache_write_{cache_writes}"] if cache_writes else rate["input"]
    return US_ONLY * (prompt_tokens * per_prompt_token + output_tokens * rate["output"]) / 1_000_000
