"""The day's LLM spend, shared by all rooms and workers through Redis.

Estimated from list prices (pipeline/pricing.py). Models without a price there can't
be counted, which leaves the budget blind to them.
"""

import math
import os
import time

import redis as sync_redis
import structlog
from prometheus_client.core import GaugeMetricFamily

logger = structlog.get_logger(__name__)

BUDGET_VAR = "LLM_DAILY_BUDGET_USD"
KEY_TTL_SECONDS = 48 * 3600


def parse_budget(raw: "str | None") -> "float | None":
    """None means no budget. Raises ValueError if it isn't an amount."""
    raw = (raw or "").strip()
    if not raw:
        return None
    budget = float(raw)
    if not math.isfinite(budget) or budget < 0:
        raise ValueError(f"not an amount: {raw!r}")
    return budget


def budget_from_env() -> "float | None":
    raw = os.getenv(BUDGET_VAR)
    try:
        return parse_budget(raw)
    except ValueError:  # production refuses to start with this, see config.py
        logger.error("llm_daily_budget_invalid", value=raw)
        return None


def spend_key(now: float) -> str:
    return f"llm_spend:{time.strftime('%Y-%m-%d', time.gmtime(now))}"


class DailySpend:
    def __init__(self, redis, budget: "float | None", clock=time.time):
        self._redis = redis
        self._budget = budget
        self._clock = clock

    async def add(self, usd: float) -> None:
        try:
            key = spend_key(self._clock())
            await self._redis.incrbyfloat(key, usd)
            await self._redis.expire(key, KEY_TTL_SECONDS)
        except Exception as exc:
            logger.warning("llm_spend_record_failed", error=repr(exc))

    async def budget_reached(self) -> bool:
        """Raises if Redis can't be read."""
        if self._budget is None:
            return False
        return float(await self._redis.get(spend_key(self._clock())) or 0) >= self._budget


class SpendCollector:
    """Reads the total at each scrape, so it is right after a restart and at midnight."""

    def __init__(self, redis_url: str, budget: "float | None", clock=time.time, client=None):
        self._redis = client or sync_redis.Redis.from_url(
            redis_url, socket_timeout=2, socket_connect_timeout=2
        )
        self._budget = budget
        self._clock = clock

    def collect(self):
        if self._budget is not None:
            yield GaugeMetricFamily(
                "debate_agent_llm_daily_budget_usd", BUDGET_VAR, value=self._budget
            )
        try:
            spent = float(self._redis.get(spend_key(self._clock())) or 0)
        except Exception as exc:
            logger.warning("llm_spend_read_failed", error=repr(exc))
            return
        yield GaugeMetricFamily(
            "debate_agent_llm_spend_today_usd",
            "Estimated LLM spend of all workers since midnight UTC",
            value=spent,
        )
