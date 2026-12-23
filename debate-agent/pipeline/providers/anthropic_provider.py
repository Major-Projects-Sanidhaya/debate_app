"""Anthropic provider (default).

Claim extraction on ANTHROPIC_EXTRACTION_MODEL, verification on
ANTHROPIC_VERIFICATION_MODEL with the web_search server tool, and the shared
strict-JSON parse -> one re-ask -> PipelineError flow from pipeline.llm_json.
A model id that 404s is surfaced as an error, never substituted.
"""

import asyncio
import base64
import os

import anthropic
import structlog

from pipeline.llm_json import (
    MalformedResponseError,
    request_strict_json,
    validate_verdict_payload,
)
from pipeline.models import PipelineError, Verdict
from pipeline.providers.base import LLMProvider
from pipeline.providers.prompts import VERIFICATION_SYSTEM

logger = structlog.get_logger(__name__)

DEFAULT_EXTRACTION_MODEL = "claude-haiku-5-5"
DEFAULT_VERIFICATION_MODEL = "claude-sonnet-5-6"
MAX_CLAIMS = 2
VERIFY_TIMEOUT_SECONDS = 25.0

# Current models think by default and thinking counts toward max_tokens, so these
# leave headroom above the short JSON answer. Unused headroom costs nothing.
EXTRACTION_MAX_TOKENS = 2000
VERIFICATION_MAX_TOKENS = 4000

# "direct" turns off the dynamic filtering (search run from inside code
# execution) that this tool version enables by default: for a single claim it
# was slower and read more tokens, and models without programmatic tool calling
# reject it, which would break the env-configurable model id.
WEB_SEARCH_TOOL = {
    "type": "web_search_20260318",
    "name": "web_search",
    "max_uses": 3,
    "allowed_callers": ["direct"],
}

EXTRACTION_SYSTEM = """You extract checkable factual claims from live political-debate transcripts.

Given the debate topic and a transcript window from one speaker, return ONLY a JSON object:
{"claims": ["<claim 1>", "<claim 2>"]}

Rules:
- At most 2 claims; return {"claims": []} if nothing is checkable.
- Only objectively checkable factual, statistical, or historical claims.
- Exclude opinions, predictions, value judgments, rhetorical questions, and personal anecdotes.
- Rewrite each claim to be fully self-contained: resolve pronouns and vague references
  ("it", "they", "this law") using the debate topic and surrounding text.
- Prefer the most consequential, most checkable claims in the window.
- Output the JSON object only — no prose, no code fences."""

# VERIFICATION_SYSTEM is shared across providers (held constant for the evals) —
# see pipeline/providers/prompts.py.


def _validate_extraction(data: dict) -> dict:
    claims = data.get("claims")
    if not isinstance(claims, list):
        raise ValueError('"claims" must be a list')
    cleaned = [c.strip() for c in claims if isinstance(c, str) and c.strip()]
    return {"claims": cleaned[:MAX_CLAIMS]}


async def extract_claims(
    client, topic: str, window_text: str, *, model: str = DEFAULT_EXTRACTION_MODEL
) -> "tuple[list[str], dict]":
    """Returns (claims, usage). Raises PipelineError on unusable model output."""
    prompt = f"Debate topic: {topic}\n\nTranscript window (one speaker):\n{window_text}"
    try:
        data, usage = await request_strict_json(
            client,
            model=model,
            system=EXTRACTION_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=EXTRACTION_MAX_TOKENS,
            validate=_validate_extraction,
        )
    except MalformedResponseError as exc:
        raise PipelineError("The fact-checker could not read that part of the debate.") from exc
    except anthropic.NotFoundError as exc:
        # Do not silently substitute a different model tier.
        logger.error(
            "extraction_model_not_found",
            model=model,
            hint="model id 404 — check platform.claude.com/docs for current model ids",
        )
        raise PipelineError("Fact-checking is temporarily misconfigured.") from exc
    except anthropic.APIError as exc:
        logger.warning("extraction_api_error", error=str(exc))
        raise PipelineError("The fact-checker is unavailable right now.") from exc
    return data["claims"], usage


async def _verify_once(client, topic: str, claim: str, model: str) -> "tuple[Verdict, dict]":
    data, usage = await request_strict_json(
        client,
        model=model,
        system=VERIFICATION_SYSTEM,
        messages=[{"role": "user", "content": f"Debate topic: {topic}\n\nClaim to verify: {claim}"}],
        max_tokens=VERIFICATION_MAX_TOKENS,
        tools=[WEB_SEARCH_TOOL],
        validate=validate_verdict_payload,
    )
    return (
        Verdict(
            claim=claim,
            verdict=data["verdict"],
            confidence=data["confidence"],
            summary=data["summary"],
            sources=data["sources"],
        ),
        usage,
    )


async def verify_claim(
    client,
    topic: str,
    claim: str,
    *,
    model: str = DEFAULT_VERIFICATION_MODEL,
    timeout: float = VERIFY_TIMEOUT_SECONDS,
) -> "tuple[Verdict, dict]":
    """25s timeout, one retry, then PipelineError (surfaces as fact_check_error)."""
    last_error: "Exception | None" = None
    for attempt in (1, 2):
        try:
            return await asyncio.wait_for(
                _verify_once(client, topic, claim, model), timeout=timeout
            )
        except anthropic.NotFoundError as exc:
            # Do not silently substitute a different model tier.
            logger.error(
                "verification_model_not_found",
                model=model,
                hint="model id 404 — check platform.claude.com/docs for current model ids",
            )
            raise PipelineError("Fact-checking is temporarily misconfigured.") from exc
        except MalformedResponseError as exc:
            raise PipelineError("The fact-checker returned an unreadable answer.") from exc
        except (asyncio.TimeoutError, anthropic.APIError) as exc:
            logger.warning("verification_attempt_failed", attempt=attempt, error=repr(exc))
            last_error = exc
    raise PipelineError("The fact-check took too long. Try again in a moment.") from last_error


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(self, client=None, api_key: "str | None" = None):
        self.extraction_model = (
            os.getenv("ANTHROPIC_EXTRACTION_MODEL") or DEFAULT_EXTRACTION_MODEL
        )
        self.verification_model = (
            os.getenv("ANTHROPIC_VERIFICATION_MODEL") or DEFAULT_VERIFICATION_MODEL
        )
        if client is not None:
            self._client = client
        else:
            # Fail at startup: without a key the SDK only complains on the first
            # request, with an error the pipeline doesn't expect.
            key = api_key or os.getenv("ANTHROPIC_API_KEY")
            if not key:
                raise RuntimeError(
                    "ANTHROPIC_API_KEY is not set — create one at "
                    "https://platform.claude.com (or set LLM_PROVIDER=gemini)"
                )
            self._client = anthropic.AsyncAnthropic(api_key=key)

    async def extract_claims(self, topic: str, window_text: str) -> "tuple[list[str], dict]":
        return await extract_claims(
            self._client, topic, window_text, model=self.extraction_model
        )

    async def verify_claim(self, topic: str, claim: str) -> "tuple[Verdict, dict]":
        return await verify_claim(self._client, topic, claim, model=self.verification_model)

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        image_bytes: "bytes | None" = None,
        image_mime: str = "image/jpeg",
        model: "str | None" = None,
        max_tokens: int = EXTRACTION_MAX_TOKENS,
    ) -> "tuple[dict, dict]":
        content: "list | str"
        if image_bytes is not None:
            content = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image_mime,
                        "data": base64.standard_b64encode(image_bytes).decode("ascii"),
                    },
                },
                {"type": "text", "text": user},
            ]
        else:
            content = user
        try:
            return await request_strict_json(
                self._client,
                model=model or self.extraction_model,
                system=system,
                messages=[{"role": "user", "content": content}],
                max_tokens=max_tokens,
                validate=lambda d: d,
            )
        except MalformedResponseError as exc:
            raise PipelineError("The model returned an unreadable answer.") from exc
        except anthropic.APIError as exc:
            logger.warning("complete_json_api_error", error=str(exc))
            raise PipelineError("The model is unavailable right now.") from exc

    async def aclose(self) -> None:
        try:
            await self._client.close()
        except Exception:  # cleanup is best-effort
            pass
