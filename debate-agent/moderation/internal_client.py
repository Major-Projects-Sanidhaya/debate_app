"""Client for debate-api's internal intake: moderation events, transcript
batches and published verdicts.

Implements contracts/internal.md verbatim. Posting is best-effort: one retry,
then log and drop. Never raises — a transport failure must not touch the debate
or the fact-check pipeline.
"""

import httpx
import structlog

logger = structlog.get_logger(__name__)

EVENTS_PATH = "/internal/moderation/events"
POST_TIMEOUT_SECONDS = 5.0


class InternalModerationClient:
    def __init__(self, base_url: str, api_key: str, *, http=None, timeout: float = POST_TIMEOUT_SECONDS):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._http = http or httpx.AsyncClient(timeout=timeout)

    async def post_event(
        self,
        *,
        match_id: str,
        source: str,
        stance: str,
        category: str,
        severity: str,
        excerpt: str,
        ts: int,
    ) -> bool:
        """POST one moderation event. Returns True on 204. Never raises."""
        body = {
            "match_id": match_id,
            "source": source,
            "stance": stance,
            "category": category,
            "severity": severity,
            "excerpt": excerpt,
            "ts": ts,
        }
        return await self._post(
            EVENTS_PATH,
            body,
            "moderation_event",
            match_id=match_id,
            source=source,
            stance=stance,
            category=category,
            severity=severity,
        )

    async def post_transcript(self, match_id: str, segments: "list[dict]") -> bool:
        """POST a batch of final segments (idempotent). True on 204. Never raises."""
        return await self._post(
            f"/internal/matches/{match_id}/transcript",
            {"segments": segments},
            "transcript_batch",
            match_id=match_id,
            segments=len(segments),
        )

    async def post_fact_check(self, match_id: str, record: dict) -> bool:
        """POST one published verdict (idempotent on its id). True on 204. Never raises."""
        return await self._post(
            f"/internal/matches/{match_id}/fact-checks",
            record,
            "fact_check_record",
            match_id=match_id,
            request_id=record["request_id"],
        )

    async def _post(self, path: str, body: dict, event: str, **log_fields) -> bool:
        """Two attempts, then log and drop. Never logs the body."""
        url = self._base_url + path
        headers = {"X-Internal-Key": self._api_key}
        last_error = ""

        for attempt in (1, 2):
            try:
                response = await self._http.post(url, json=body, headers=headers)
                if response.status_code == 204:
                    logger.info(f"{event}_posted", attempt=attempt, **log_fields)
                    return True
                last_error = f"http {response.status_code}"
            except Exception as exc:
                last_error = repr(exc)
            logger.warning(f"{event}_post_failed", attempt=attempt, error=last_error, url=url)

        logger.error(f"{event}_dropped", error=last_error, **log_fields)
        return False

    async def aclose(self) -> None:
        try:
            await self._http.aclose()
        except Exception:  # cleanup is best-effort
            pass
