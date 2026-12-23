"""Per-model list prices and the cost estimate logged with each fact-check.

One table, keyed by exact model id. A model that is not listed costs None
(null in the logs), never a guess — add a row when you change models. Gemini
and Grok are deliberately absent: their usage dicts don't carry everything
their APIs bill for, so any number here would be wrong.

Prices: https://platform.claude.com/docs/en/about-claude/pricing (checked
2026-12-23). USD per million tokens, except web_search, which is per search.
"""

# We don't use prompt caching, but a proxy set through ANTHROPIC_BASE_URL can add
# it. Most prompt tokens then arrive in the cache buckets instead of
# input_tokens, and ignoring them would understate the cost several times over.
MODEL_PRICES = {
    "claude-haiku-5-5": {
        "input": 0.10, "output": 0.50, "web_search": 0.01,
        "cache_write": 0.125, "cache_read": 0.01,
        # Longer prompts bill at 5x. Usage is summed over requests, so past this
        # point the tier is unknowable and the estimate is None.
        "max_prompt_tokens": 100_000,
    },
    "claude-sonnet-5-6": {
        "input": 2.00, "output": 10.00, "web_search": 0.01,
        "cache_write": 2.50, "cache_read": 0.10,
    },
    "claude-opus-5-6": {
        "input": 4.00, "output": 20.00, "web_search": 0.01,
        "cache_write": 5.00, "cache_read": 0.20,
    },
}


def estimate_cost_usd(model: str, usage: dict) -> "float | None":
    """Estimated USD for one stage's usage dict; None when it can't be priced."""
    prices = MODEL_PRICES.get(model)
    if prices is None or "input_tokens" not in usage or "output_tokens" not in usage:
        return None

    fresh = usage["input_tokens"]
    cache_write = usage.get("cache_creation_input_tokens", 0)
    cache_read = usage.get("cache_read_input_tokens", 0)
    if fresh + cache_write + cache_read > prices.get("max_prompt_tokens", float("inf")):
        return None

    token_cost = (
        fresh * prices["input"]
        + cache_write * prices["cache_write"]
        + cache_read * prices["cache_read"]
        + usage["output_tokens"] * prices["output"]
    ) / 1_000_000
    return round(token_cost + usage.get("web_search_requests", 0) * prices["web_search"], 6)
