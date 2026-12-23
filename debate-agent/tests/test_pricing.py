"""Cost estimate: arithmetic, null for anything unpriceable, and the log field."""

from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from pipeline.llm_json import usage_dict
from pipeline.pricing import MODEL_PRICES, estimate_cost_usd
from pipeline.providers.anthropic_provider import (
    DEFAULT_EXTRACTION_MODEL,
    DEFAULT_VERIFICATION_MODEL,
)
from tests.test_session import StubProvider, build_session, make_verdict, seed

# Real usage from one claude-sonnet-5-6 verification behind a caching proxy: most
# of the prompt lands in the cache buckets.
USAGE = {
    "input_tokens": 2111,
    "output_tokens": 309,
    "cache_creation_input_tokens": 11441,
    "cache_read_input_tokens": 1206,
    "web_search_requests": 1,
}
USAGE_COST = 0.046035  # .004222 + .00309 + .0286025 + .0001206 + .01


def test_cost_covers_tokens_cache_and_searches():
    assert estimate_cost_usd("claude-sonnet-5-6", USAGE) == USAGE_COST


def test_unknown_model_is_none_not_a_guess():
    assert estimate_cost_usd("claude-sonnet-99", USAGE) is None
    assert estimate_cost_usd("gemini-2.5-flash", USAGE) is None


def test_missing_usage_is_none_not_free():
    assert estimate_cost_usd("claude-sonnet-5-6", {}) is None


def test_haiku_past_its_price_tier_is_none():
    usage = {"input_tokens": 100_000, "output_tokens": 0}
    assert estimate_cost_usd("claude-haiku-5-5", usage) == 0.01
    assert estimate_cost_usd("claude-haiku-5-5", {**usage, "input_tokens": 100_001}) is None


def test_default_models_are_priced():
    assert {DEFAULT_EXTRACTION_MODEL, DEFAULT_VERIFICATION_MODEL} <= set(MODEL_PRICES)


def test_usage_dict_keeps_cache_tokens():
    response = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=2111,
            output_tokens=309,
            cache_creation_input_tokens=11441,
            cache_read_input_tokens=1206,
            server_tool_use=SimpleNamespace(web_search_requests=1),
        )
    )
    assert usage_dict(response) == USAGE


@pytest.mark.parametrize(
    ("model", "expected"), [("claude-sonnet-5-6", USAGE_COST), ("mystery-model", None)]
)
async def test_fact_check_complete_logs_cost(meta, fake_redis, clock, model, expected):
    async def verify(topic, claim):
        return make_verdict(claim), USAGE

    provider = StubProvider(verify=verify)
    provider.verification_model = model
    published = []
    session = build_session(meta, fake_redis, clock, published, provider)
    seed(session, "con", "something checkable", clock.now - 1)

    with capture_logs() as logs:
        await session.handle_fact_check_request("uid-pro", "pro")
        clock.advance(11)
        await session.handle_fact_check_request("uid-pro", "pro")  # served from cache

    done = [e for e in logs if e["event"] == "fact_check_complete"]
    assert [(e["cache"], e["estimated_cost_usd"]) for e in done] == [
        ("miss", expected),
        ("hit", 0.0),
    ]
    # Log-only: the cost must never leak onto the data channel.
    assert all("estimated_cost_usd" not in m for m in published)
