"""Google Gemini provider — free AI Studio tier friendly.

Extraction uses native structured output (JSON mime type + response schema).
Verification uses Google Search grounding; the API cannot combine grounding
with JSON response mode, so the first call prompts for strict JSON in text and
reuses the shared parse -> one re-ask -> PipelineError flow (the re-ask runs
without the tool, so it CAN use native JSON mode). Sources come from
grounding_metadata (Google redirect URIs are expected; titles are shown), with
the model's self-reported sources as a fallback only.
"""

import asyncio
import json
import os
import re

import structlog
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from pipeline.llm_json import (
    MAX_SOURCES,
    REASK_PROMPT,
    parse_json_object,
)
from pipeline.models import PipelineError, Verdict
from pipeline.providers.base import LLMProvider
from pipeline.usage import record_usage
from pipeline.verification import (
    QUICK_TIMEOUT_SECONDS,
    VerifyJob,
    nuance_job,
    quick_job,
    run_with_retry,
)

logger = structlog.get_logger(__name__)

DEFAULT_EXTRACTION_MODEL = "gemini-2.5-flash-lite"
DEFAULT_VERIFICATION_MODEL = "gemini-2.5-flash"
MAX_CLAIMS = 2
QUOTA_RETRY_MAX_DELAY_SECONDS = 10.0
QUOTA_BUSY_MESSAGE = "Fact-checker is busy — try again in a minute."

# Patchable in tests so the quota retry doesn't really sleep.
_sleep = asyncio.sleep

EXTRACTION_SYSTEM = """You extract checkable factual claims from live political-debate transcripts.

Given the debate topic and a transcript window from one speaker, return a JSON object
with a "claims" array of strings.

Rules:
- At most 2 claims; return {"claims": []} if nothing is checkable.
- Only objectively checkable factual, statistical, or historical claims.
- Exclude opinions, predictions, value judgments, rhetorical questions, and personal anecdotes.
- Rewrite each claim to be fully self-contained: resolve pronouns and vague references
  ("it", "they", "this law") using the debate topic and surrounding text.
- Prefer the most consequential, most checkable claims in the window."""

# The verification prompts are shared across providers (held constant for the
# evals) — see pipeline/providers/prompts.py.

_EXTRACTION_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "claims": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING))
    },
    required=["claims"],
)

_VERDICT_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "verdict": types.Schema(
            type=types.Type.STRING, enum=["true", "false", "misleading", "unverifiable"]
        ),
        "confidence": types.Schema(type=types.Type.STRING, enum=["high", "medium", "low"]),
        "summary": types.Schema(type=types.Type.STRING),
        "sources": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "title": types.Schema(type=types.Type.STRING),
                    "url": types.Schema(type=types.Type.STRING),
                },
            ),
        ),
    },
    required=["verdict", "confidence", "summary"],
)

_NUANCE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        **(_VERDICT_SCHEMA.properties or {}),
        "explanation": types.Schema(type=types.Type.STRING),
        "key_points": types.Schema(
            type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)
        ),
    },
    required=["explanation", "key_points", *(_VERDICT_SCHEMA.required or [])],
)


def _is_quota_error(exc: Exception) -> bool:
    return isinstance(exc, genai_errors.APIError) and (
        getattr(exc, "code", None) == 429 or getattr(exc, "status", None) == "RESOURCE_EXHAUSTED"
    )


def _retry_delay_seconds(exc: Exception) -> "float | None":
    """Pull RetryInfo.retryDelay (e.g. "7s", "3.5s") out of the error payload."""
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        details = details.get("error", details)
        entries = details.get("details") if isinstance(details, dict) else None
    elif isinstance(details, list):
        entries = details
    else:
        entries = None
    for entry in entries or []:
        if isinstance(entry, dict) and str(entry.get("@type", "")).endswith("RetryInfo"):
            match = re.fullmatch(r"([0-9.]+)s", str(entry.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


def _usage_dict(response) -> dict:
    meta = getattr(response, "usage_metadata", None)
    usage = {
        "input_tokens": getattr(meta, "prompt_token_count", 0) or 0,
        "output_tokens": getattr(meta, "candidates_token_count", 0) or 0,
    }
    thoughts = getattr(meta, "thoughts_token_count", None)
    if thoughts:
        usage["thought_tokens"] = thoughts
    tool_tokens = getattr(meta, "tool_use_prompt_token_count", None)
    if tool_tokens:
        usage["tool_use_prompt_tokens"] = tool_tokens
    return usage


def _add_usage(a: dict, b: dict) -> dict:
    merged = dict(a)
    for key, value in b.items():
        merged[key] = merged.get(key, 0) + value
    return merged


def _grounding_sources(response, limit: int = MAX_SOURCES) -> "list[dict]":
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return []
    metadata = getattr(candidates[0], "grounding_metadata", None)
    chunks = (getattr(metadata, "grounding_chunks", None) or []) if metadata else []
    sources = []
    for chunk in chunks:
        web = getattr(chunk, "web", None)
        uri = getattr(web, "uri", None)
        if not uri:
            continue
        sources.append({"title": getattr(web, "title", None) or uri, "url": uri})
        if len(sources) == limit:
            break
    return sources


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(self, client=None, api_key: "str | None" = None):
        self.extraction_model = os.getenv("GEMINI_EXTRACTION_MODEL", DEFAULT_EXTRACTION_MODEL)
        self.verification_model = os.getenv(
            "GEMINI_VERIFICATION_MODEL", DEFAULT_VERIFICATION_MODEL
        )
        if client is not None:
            self._client = client
        else:
            key = api_key or os.getenv("GEMINI_API_KEY")
            if not key:
                raise RuntimeError(
                    "GEMINI_API_KEY is not set — get a free key at "
                    "https://aistudio.google.com/apikey (or set LLM_PROVIDER=anthropic)"
                )
            self._client = genai.Client(api_key=key)

    # ------------------------------------------------------------- transport

    async def _generate(self, *, model: str, contents, config, purpose: str):
        """generate_content with 404 guarding and free-tier quota handling:
        one short-delay retry when the error names a delay <= 10s."""
        try:
            response = await self._client.aio.models.generate_content(
                model=model, contents=contents, config=config
            )
        except genai_errors.APIError as exc:
            if getattr(exc, "code", None) == 404:
                # Never silently substitute a different model.
                logger.error(
                    "gemini_model_not_found",
                    model=model,
                    hint="list models via client.aio.models.list() or see ai.google.dev",
                )
                raise PipelineError("Fact-checking is temporarily misconfigured.") from exc
            if not _is_quota_error(exc):
                raise
            delay = _retry_delay_seconds(exc)
            logger.warning("gemini_quota", model=model, purpose=purpose, retry_delay_s=delay)
            if delay is None or delay > QUOTA_RETRY_MAX_DELAY_SECONDS:
                raise PipelineError(QUOTA_BUSY_MESSAGE) from exc
            await _sleep(delay)
            try:
                response = await self._client.aio.models.generate_content(
                    model=model, contents=contents, config=config
                )
            except genai_errors.APIError as exc2:
                if _is_quota_error(exc2):
                    logger.warning(
                        "gemini_quota", model=model, purpose=purpose, retry="exhausted"
                    )
                    raise PipelineError(QUOTA_BUSY_MESSAGE) from exc2
                raise
        record_usage(model, _usage_dict(response))
        return response

    # ------------------------------------------------------------ extraction

    async def extract_claims(self, topic: str, window_text: str) -> "tuple[list[str], dict]":
        prompt = f"Debate topic: {topic}\n\nTranscript window (one speaker):\n{window_text}"
        config = types.GenerateContentConfig(
            system_instruction=EXTRACTION_SYSTEM,
            response_mime_type="application/json",
            response_schema=_EXTRACTION_SCHEMA,
        )
        try:
            response = await self._generate(
                model=self.extraction_model, contents=prompt, config=config, purpose="extraction"
            )
        except genai_errors.APIError as exc:
            logger.warning("extraction_api_error", error=str(exc))
            raise PipelineError("The fact-checker is unavailable right now.") from exc
        usage = _usage_dict(response)
        try:
            data = json.loads(response.text or "")
            claims_raw = data.get("claims") if isinstance(data, dict) else None
            if not isinstance(claims_raw, list):
                raise ValueError('"claims" must be a list')
        except (json.JSONDecodeError, ValueError) as exc:
            # Structured output should make this impossible; no re-ask needed.
            logger.error("gemini_extraction_malformed", error=str(exc))
            raise PipelineError(
                "The fact-checker could not read that part of the debate."
            ) from exc
        claims = [c.strip() for c in claims_raw if isinstance(c, str) and c.strip()][:MAX_CLAIMS]
        return claims, usage

    # ---------------------------------------------------------- verification

    async def _verify_once(self, job: VerifyJob) -> "tuple[Verdict, dict]":
        # Google Search grounding has no search cap, so job.max_searches can't apply.
        config = types.GenerateContentConfig(
            system_instruction=job.system,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        )
        grounded_response = await self._generate(
            model=self.verification_model,
            contents=job.prompt,
            config=config,
            purpose="verification",
        )
        usage = _usage_dict(grounded_response)
        text = grounded_response.text or ""
        try:
            data = job.validate(parse_json_object(text))
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "llm_json_malformed", model=self.verification_model, error=str(exc), reasking=True
            )
            # One re-ask demanding valid JSON. No grounding tool this time, so
            # native JSON mode is allowed and enforces the schema.
            reask_contents = [
                types.Content(role="user", parts=[types.Part(text=job.prompt)]),
                types.Content(role="model", parts=[types.Part(text=text or "(empty reply)")]),
                types.Content(role="user", parts=[types.Part(text=REASK_PROMPT)]),
            ]
            reask_config = types.GenerateContentConfig(
                system_instruction=job.system,
                response_mime_type="application/json",
                response_schema=_NUANCE_SCHEMA if job.depth == "nuance" else _VERDICT_SCHEMA,
            )
            reask_response = await self._generate(
                model=self.verification_model,
                contents=reask_contents,
                config=reask_config,
                purpose="verification_reask",
            )
            usage = _add_usage(usage, _usage_dict(reask_response))
            try:
                data = job.validate(parse_json_object(reask_response.text or ""))
            except (json.JSONDecodeError, ValueError) as exc2:
                logger.error(
                    "llm_json_malformed_after_reask",
                    model=self.verification_model,
                    error=str(exc2),
                )
                raise PipelineError("The fact-checker returned an unreadable answer.") from exc2

        # Grounding metadata (from the grounded first call) beats the model's
        # self-reported sources, which are a fallback only.
        grounded_sources = _grounding_sources(grounded_response, job.max_sources)
        return job.verdict(data, grounded_sources or None), usage

    async def _verify(self, job: VerifyJob) -> "tuple[Verdict, dict]":
        # Quota errors arrive as PipelineError, so they surface immediately.
        return await run_with_retry(
            lambda: self._verify_once(job), job, retry_on=(genai_errors.APIError,)
        )

    async def verify_claim(
        self, topic: str, claim: str, *, timeout: float = QUICK_TIMEOUT_SECONDS
    ) -> "tuple[Verdict, dict]":
        return await self._verify(quick_job(topic, claim, timeout=timeout))

    async def verify_claim_nuance(
        self, topic: str, claim: str, *, speaker_stance: str, context: str
    ) -> "tuple[Verdict, dict]":
        job = nuance_job(topic, claim, speaker_stance=speaker_stance, context=context)
        return await self._verify(job)

    # -------------------------------------------------------------- generic

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        image_bytes: "bytes | None" = None,
        image_mime: str = "image/jpeg",
        model: "str | None" = None,
    ) -> "tuple[dict, dict]":
        parts = [types.Part(text=user)]
        if image_bytes is not None:
            parts.insert(0, types.Part.from_bytes(data=image_bytes, mime_type=image_mime))
        config = types.GenerateContentConfig(
            system_instruction=system, response_mime_type="application/json"
        )
        try:
            response = await self._generate(
                model=model or self.extraction_model,
                contents=[types.Content(role="user", parts=parts)],
                config=config,
                purpose="complete_json",
            )
        except genai_errors.APIError as exc:
            logger.warning("complete_json_api_error", error=str(exc))
            raise PipelineError("The model is unavailable right now.") from exc
        usage = _usage_dict(response)
        try:
            return parse_json_object(response.text or ""), usage
        except (json.JSONDecodeError, ValueError) as exc:
            raise PipelineError("The model returned an unreadable answer.") from exc

    async def aclose(self) -> None:
        aio = getattr(self._client, "aio", None)
        close = getattr(aio, "aclose", None)
        if close is None:
            return
        try:
            result = close()
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # cleanup is best-effort
            pass
