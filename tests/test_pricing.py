"""What calls cost, and that no call can cost more than was set aside for it."""

import datetime
import json
import random

import pytest
from test_claude_code import SAMPLES

from modellab import pricing

TABLE = pricing.load_prices()
OPUS = TABLE["models"]["claude-opus-5-6"]


@pytest.mark.parametrize("name", ["completed-after-retry", "turn-limit", "refused-by-gateway"])
def test_agrees_with_what_claude_code_works_out_for_itself(name):
    lines = (SAMPLES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    end = json.loads(lines[-1])
    assert end["total_cost_usd"] > 0
    assert pricing.cost(OPUS, pricing.tokens_from_usage(end["usage"])) == pytest.approx(end["total_cost_usd"])


@pytest.mark.parametrize("model", TABLE["models"])
def test_a_call_never_costs_more_than_its_ceiling(model):
    prices, dice = TABLE["models"][model], random.Random(1)
    for _ in range(2000):
        prompt, output, cap = dice.randrange(300_000), dice.randrange(40_000), 40_000
        first, second = sorted((dice.randrange(prompt + 1), dice.randrange(prompt + 1)))
        kind = dice.choice(["5m", "1h", None])
        tokens = dict.fromkeys(pricing.KINDS, 0) | {"input": first, "cache_read": second - first, "output": output}
        tokens[f"cache_write_{kind}" if kind else "input"] += prompt - second
        ceiling = pricing.ceiling(prices, prompt_tokens=prompt, output_tokens=cap, cache_writes=kind)
        assert pricing.cost(prices, tokens, us_only=dice.random() < 0.5) <= ceiling + 1e-12


def test_a_long_prompt_can_cost_more_per_token():
    haiku = TABLE["models"]["claude-haiku-5-5"]
    assert pricing.rates(haiku, haiku["above"]["prompt_tokens"]) is haiku
    assert pricing.rates(haiku, haiku["above"]["prompt_tokens"] + 1)["output"] > haiku["output"]


def test_cache_writes_of_unknown_lifetime_count_at_the_higher_price():
    usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 100}
    assert pricing.tokens_from_usage(usage)["cache_write_1h"] == 100
    usage["cache_creation"] = {"ephemeral_5m_input_tokens": 60}
    tokens = pricing.tokens_from_usage(usage)
    assert (tokens["cache_write_5m"], tokens["cache_write_1h"]) == (60, 40)


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"input_tokens": 1},
        {"input_tokens": -1, "output_tokens": 1},
        {"input_tokens": "1", "output_tokens": 1},
    ],
)
def test_usage_that_makes_no_sense_is_not_guessed(usage):
    with pytest.raises(pricing.Unpriceable):
        pricing.tokens_from_usage(usage)


def test_the_age_of_the_price_list():
    today = datetime.date.fromisoformat(TABLE["as_of"]) + datetime.timedelta(days=91)
    assert pricing.price_age_days(TABLE, today) == 91 > pricing.MAX_PRICE_AGE_DAYS
