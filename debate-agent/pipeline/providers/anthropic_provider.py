"""Anthropic provider (default).

Claim extraction on ANTHROPIC_EXTRACTION_MODEL, verification on
ANTHROPIC_VERIFICATION_MODEL with the web_search server tool, and the shared
strict-JSON parse -> one re-ask -> PipelineError flow from pipeline.llm_json.
A model id that 404s is surfaced as an error, never substituted.
"""

import base64
import os

import anthropic
import structlog

from pipeline.llm_json import (
    MalformedResponseError,
    request_strict_json,
)
from pipeline.models import PipelineError, Verdict
from pipeline.providers.base import LLMProvider
from pipeline.verification import (
    QUICK_MAX_SEARCHES,
    QUICK_TIMEOUT_SECONDS,
    VerifyJob,
    nuance_job,
    quick_job,
    run_with_retry,
)

logger = structlog.get_logger(__name__)

DEFAULT_EXTRACTION_MODEL = "claude-haiku-5-5"
DEFAULT_VERIFICATION_MODEL = "claude-sonnet-5-6"
MAX_CLAIMS = 2

# Current models think by default and thinking counts toward max_tokens, so these
# leave headroom above the short JSON answer. Unused headroom costs nothing.
EXTRACTION_MAX_TOKENS = 2000
VERIFICATION_MAX_TOKENS = 4000
NUANCE_MAX_TOKENS = 8000

# "direct" turns off the dynamic filtering (search run from inside code
# execution) that this tool version enables by default: for a single claim it
# was slower and read more tokens, and models without programmatic tool calling
# reject it, which would break the env-configurable model id.
WEB_SEARCH_TOOL = {
    "type": "web_search_20260318",
    "name": "web_search",
    "max_uses": QUICK_MAX_SEARCHES,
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

# The verification prompts are shared across providers (held constant for the
# evals) — see pipeline/providers/prompts.py.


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


async def _verify_once(client, job: VerifyJob, model: str) -> "tuple[Verdict, dict]":
    try:
        data, usage = await request_strict_json(
            client,
            model=model,
            system=job.system,
            messages=[{"role": "user", "content": job.prompt}],
            max_tokens=NUANCE_MAX_TOKENS if job.depth == "nuance" else VERIFICATION_MAX_TOKENS,
            tools=[{**WEB_SEARCH_TOOL, "max_uses": job.max_searches}],
            validate=job.validate,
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
    return job.verdict(data), usage


async def _verify(client, job: VerifyJob, model: str) -> "tuple[Verdict, dict]":
    return await run_with_retry(
        lambda: _verify_once(client, job, model), job, retry_on=(anthropic.APIError,)
    )


async def verify_claim(
    client,
    topic: str,
    claim: str,
    *,
    model: str = DEFAULT_VERIFICATION_MODEL,
    timeout: float = QUICK_TIMEOUT_SECONDS,
) -> "tuple[Verdict, dict]":
    """25s timeout, one retry, then PipelineError (surfaces as fact_check_error)."""
    return await _verify(client, quick_job(topic, claim, timeout=timeout), model)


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

    async def verify_claim_nuance(
        self, topic: str, claim: str, *, speaker_stance: str, context: str
    ) -> "tuple[Verdict, dict]":
        job = nuance_job(topic, claim, speaker_stance=speaker_stance, context=context)
        return await _verify(self._client, job, self.verification_model)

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
