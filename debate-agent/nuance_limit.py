"""Per-user daily cap on nuance checks, shared by all rooms through Redis."""

import os
import time

import structlog

logger = structlog.get_logger(__name__)

DEFAULT_NUANCE_DAILY_LIMIT = 10
KEY_TTL_SECONDS = 24 * 3600


def nuance_daily_limit_from_env() -> int:
    raw = (os.getenv("NUANCE_DAILY_LIMIT") or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_NUANCE_DAILY_LIMIT
    except ValueError:
        logger.warning("nuance_daily_limit_invalid", value=raw)
        return DEFAULT_NUANCE_DAILY_LIMIT


class NuanceDailyLimit:
    """Counts delivered answers, so a failed check does not use one up."""

    def __init__(self, redis, limit: int, clock=time.time):
        self._redis = redis
        self.limit = limit
        self._clock = clock

    def _key(self, user_id: str) -> str:
        day = time.strftime("%Y-%m-%d", time.gmtime(self._clock()))
        return f"nuance_daily:{user_id}:{day}"

    async def reached(self, user_id: str) -> bool:
        return int(await self._redis.get(self._key(user_id)) or 0) >= self.limit

    async def record(self, user_id: str) -> None:
        try:
            key = self._key(user_id)
            await self._redis.incr(key)
            await self._redis.expire(key, KEY_TTL_SECONDS)
        except Exception as exc:
            logger.warning("nuance_daily_record_failed", error=repr(exc))
