"""72h Redis cache of verified claims, keyed by normalized-claim sha256.

Nuance answers live under their own prefix and per match: they are written
against what was said in that debate, so another match must never see them.
"""

import json

import structlog

from pipeline.normalize import claim_hash
from pipeline.models import Verdict

logger = structlog.get_logger(__name__)

CACHE_TTL_SECONDS = 72 * 3600


class ClaimCache:
    def __init__(self, redis):
        self._redis = redis

    @staticmethod
    def key(claim: str, nuance_match_id: "str | None" = None) -> str:
        if nuance_match_id is not None:
            return f"claim_cache:nuance:{nuance_match_id}:{claim_hash(claim)}"
        return f"claim_cache:{claim_hash(claim)}"

    async def get(self, claim: str, *, nuance_match_id: "str | None" = None) -> "dict | None":
        key = self.key(claim, nuance_match_id)
        raw = await self._redis.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("claim_cache_corrupt", key=key)
            return None

    async def put(
        self, claim: str, verdict: Verdict, *, nuance_match_id: "str | None" = None
    ) -> bool:
        """Cache the verdict; "unverifiable" is never cached (evidence may emerge)."""
        if verdict.verdict == "unverifiable":
            return False
        await self._redis.set(
            self.key(claim, nuance_match_id),
            json.dumps(verdict.core_dict()),
            ex=CACHE_TTL_SECONDS,
        )
        return True
