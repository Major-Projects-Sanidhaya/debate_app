"""xAI Grok provider — verification-only, motivated by live web + X search.

Grok's edge for a debate fact-checker is live X/web grounding on recent events.
It is used for VERIFICATION only; extraction stays on the cheap model
(delegated to Gemini unless GROK_EXTRACTION_MODEL is set — see extract_claims).

xAI's API is OpenAI-compatible, so this rides the already-present `openai` SDK
pointed at api.x.ai — no second HTTP stack. Live Search (web + X) is enabled
via `search_parameters` in extra_body; the response carries a top-level
`citations` list and `usage.num_sources_used`, which the openai response model
preserves as extra fields (its model_config allows extras).

JSON handling mirrors Gemini: the grounded call prompts for strict JSON in text
(JSON response-mode is not assumed to compose with search), and a malformed
reply gets ONE re-ask — that re-ask runs without search, so it CAN use native
JSON mode — then PipelineError. Sources come from the API's actual citations,
not the model's self-reported list; the model's list is a fallback only.
"""

import json
import os
from urllib.parse import urlsplit

import openai
import structlog
from openai import AsyncOpenAI

from pipeline.llm_json import (
    MAX_SOURCES,
    REASK_PROMPT,
    add_usage,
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

GROK_BASE_URL = "https://api.x.ai/v1"
# Default confirmed current at docs.x.ai/docs/models (grok-4.5 is the newer
# flagship). xAI retires models aggressively — if this 404s, the error is
# surfaced, never silently swapped for another tier.
DEFAULT_VERIFICATION_MODEL = "grok-4.3"
MAX_CLAIMS = 2
MAX_SEARCH_RESULTS = 6  # xAI caps results read, not searches
VERIFICATION_MAX_TOKENS = 1000
NUANCE_MAX_TOKENS = 3000

# Live Search grounding (web + X), passed through the OpenAI SDK's extra_body.
# If xAI consolidates on the tools=[{"type":"web_search"}] shape on the
# OpenAI-compatible endpoint, swap this — citation/usage parsing below already
# reads response.citations + usage.num_sources_used regardless.
_SEARCH_PARAMETERS = {
    "mode": "on",
    "return_citations": True,
    "sources": [{"type": "web"}, {"type": "x"}],
    "max_search_results": MAX_SEARCH_RESULTS,
}

_X_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}


def _usage_dict(response) -> dict:
    """OpenAI-shaped usage, plus the billable Live Search source count.

    xAI meters Live Search by sources used (billed separately, ~$5/1k), exposed
    as usage.num_sources_used. It is logged under a distinct `search_tool_calls`
    field so per-check search cost stays visible next to token counts.
    """
    usage = getattr(response, "usage", None)
    out = {
        "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
        "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
    }
    sources_used = getattr(usage, "num_sources_used", None)
    if sources_used:
        out["search_tool_calls"] = sources_used
    return out


def _message_text(response) -> str:
    try:
        return (response.choices[0].message.content or "").strip()
    except (AttributeError, IndexError, TypeError):
        return ""


def _as_dict(obj) -> dict:
    if isinstance(obj, dict):
        return obj
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            return dump()
        except Exception:  # pragma: no cover - defensive
            return {}
    return {k: getattr(obj, k) for k in ("url", "title", "author", "handle", "username", "text",
                                         "snippet", "type") if hasattr(obj, k)}


def _is_x_url(url: str) -> bool:
    try:
        host = urlsplit(url).netloc.lower()
    except ValueError:
        return False
    return host in _X_HOSTS


def _x_post_title(url: str, meta: dict) -> str:
    """Author handle + short text for an X post, from whatever the citation
    carries; falls back to the handle parsed from the URL path."""
    handle = meta.get("handle") or meta.get("username") or meta.get("author")
    if not handle:
        # x.com/<handle>/status/<id>  ->  <handle>  (x.com/i/status/<id> has none)
        parts = [p for p in urlsplit(url).path.split("/") if p]
        if len(parts) >= 3 and parts[1] == "status" and parts[0] != "i":
            handle = parts[0]
    text = meta.get("text") or meta.get("snippet")
    if not text and isinstance(meta.get("title"), str) and not meta["title"].isdigit():
        text = meta["title"]

    handle_str = f"@{handle.lstrip('@')}" if handle else None
    if handle_str and text:
        snippet = " ".join(text.split())
        if len(snippet) > 90:
            snippet = snippet[:87].rstrip() + "…"
        return f"{handle_str}: {snippet}"
    if handle_str:
        return f"{handle_str} on X"
    return "Post on X"


def _web_title(url: str, meta: dict, model_titles: "dict[str, str]") -> str:
    title = meta.get("title")
    # The inline annotation `title` is often just an index label ("1", "2").
    if isinstance(title, str) and title.strip() and not title.strip().isdigit():
        return title.strip()
    if url in model_titles:
        return model_titles[url]
    host = urlsplit(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host or url


def _citation_sources(
    response, model_sources: "list[dict]", limit: int = MAX_SOURCES
) -> "list[dict]":
    """Sources from the API's ACTUAL citations, capped at `limit`.

    Reads the top-level `citations` list (URL strings or objects) and any
    message-level url_citation annotations, deduped in order. The model's
    self-reported `sources` are used only as titles, or wholesale as a fallback
    when the API returned no citations at all.
    """
    model_titles = {
        s["url"]: s["title"]
        for s in model_sources
        if isinstance(s, dict) and isinstance(s.get("url"), str) and isinstance(s.get("title"), str)
    }

    ordered: list[tuple[str, dict]] = []
    seen: set[str] = set()

    def add(url: str, meta: dict) -> None:
        if isinstance(url, str) and url.startswith(("http://", "https://")) and url not in seen:
            seen.add(url)
            ordered.append((url, meta))

    for item in getattr(response, "citations", None) or []:
        if isinstance(item, str):
            add(item, {})
        else:
            meta = _as_dict(item)
            add(meta.get("url", ""), meta)

    try:
        annotations = response.choices[0].message.annotations or []
    except (AttributeError, IndexError, TypeError):
        annotations = []
    for ann in annotations:
        meta = _as_dict(ann)
        if meta.get("type") in (None, "url_citation"):
            add(meta.get("url", ""), meta)

    if not ordered:
        # No API citations — fall back to the model's self-reported sources.
        return model_sources[:limit]

    sources = []
    for url, meta in ordered[:limit]:
        title = _x_post_title(url, meta) if _is_x_url(url) else _web_title(url, meta, model_titles)
        sources.append({"title": title, "url": url})
    return sources


class GrokProvider(LLMProvider):
    name = "grok"

    def __init__(self, client=None, api_key: "str | None" = None, extraction_provider=None):
        self.verification_model = os.getenv("GROK_VERIFICATION_MODEL", DEFAULT_VERIFICATION_MODEL)
        self._grok_extraction_model = os.getenv("GROK_EXTRACTION_MODEL") or None

        if client is not None:
            self._client = client
        else:
            key = api_key or os.getenv("XAI_API_KEY")
            if not key:
                raise RuntimeError(
                    "XAI_API_KEY is not set — get one at https://console.x.ai "
                    "(or set LLM_PROVIDER=gemini)"
                )
            self._client = AsyncOpenAI(base_url=GROK_BASE_URL, api_key=key)

        # Extraction: Grok only when GROK_EXTRACTION_MODEL is set; otherwise the
        # cheap Gemini extraction model (see docs / README).
        self._extraction_provider = None
        if self._grok_extraction_model:
            self.extraction_model = self._grok_extraction_model
        elif extraction_provider is not None:
            self._extraction_provider = extraction_provider
            self.extraction_model = extraction_provider.extraction_model
        else:
            from pipeline.providers.gemini_provider import DEFAULT_EXTRACTION_MODEL

            self.extraction_model = os.getenv("GEMINI_EXTRACTION_MODEL", DEFAULT_EXTRACTION_MODEL)

    # ------------------------------------------------------------ extraction

    def _delegate_extraction(self):
        if self._extraction_provider is None:
            from pipeline.providers.gemini_provider import GeminiProvider

            self._extraction_provider = GeminiProvider()
        return self._extraction_provider

    async def extract_claims(self, topic: str, window_text: str) -> "tuple[list[str], dict]":
        if not self._grok_extraction_model:
            # Verification-only Grok: extraction runs on the cheap Gemini model.
            return await self._delegate_extraction().extract_claims(topic, window_text)

        from pipeline.providers.gemini_provider import EXTRACTION_SYSTEM

        prompt = f"Debate topic: {topic}\n\nTranscript window (one speaker):\n{window_text}"
        try:
            response = await self._client.chat.completions.create(
                model=self._grok_extraction_model,
                messages=[
                    {"role": "system", "content": EXTRACTION_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=500,
                response_format={"type": "json_object"},
            )
        except openai.NotFoundError as exc:
            logger.error(
                "grok_extraction_model_not_found",
                model=self._grok_extraction_model,
                hint="model id 404 — check current ids at docs.x.ai/docs/models",
            )
            raise PipelineError("Fact-checking is temporarily misconfigured.") from exc
        except openai.APIError as exc:
            logger.warning("extraction_api_error", error=repr(exc))
            raise PipelineError("The fact-checker is unavailable right now.") from exc

        usage = record_usage(self._grok_extraction_model, _usage_dict(response))
        try:
            data = json.loads(_message_text(response) or "")
            claims_raw = data.get("claims") if isinstance(data, dict) else None
            if not isinstance(claims_raw, list):
                raise ValueError('"claims" must be a list')
        except (json.JSONDecodeError, ValueError) as exc:
            logger.error("grok_extraction_malformed", error=str(exc))
            raise PipelineError(
                "The fact-checker could not read that part of the debate."
            ) from exc
        claims = [c.strip() for c in claims_raw if isinstance(c, str) and c.strip()][:MAX_CLAIMS]
        return claims, usage

    # ---------------------------------------------------------- verification

    async def _verify_once(self, job: VerifyJob) -> "tuple[Verdict, dict]":
        try:
            return await self._verify_call(job)
        except openai.NotFoundError as exc:
            # Do not silently substitute a different model tier.
            logger.error(
                "grok_model_not_found",
                model=self.verification_model,
                hint="model id 404 — check current ids at docs.x.ai/docs/models",
            )
            raise PipelineError("Fact-checking is temporarily misconfigured.") from exc

    async def _verify_call(self, job: VerifyJob) -> "tuple[Verdict, dict]":
        nuance = job.depth == "nuance"
        max_tokens = NUANCE_MAX_TOKENS if nuance else VERIFICATION_MAX_TOKENS
        max_results = 2 * job.max_searches if nuance else MAX_SEARCH_RESULTS
        messages = [
            {"role": "system", "content": job.system},
            {"role": "user", "content": job.prompt},
        ]
        grounded = await self._client.chat.completions.create(
            model=self.verification_model,
            messages=messages,
            max_tokens=max_tokens,
            extra_body={
                "search_parameters": {**_SEARCH_PARAMETERS, "max_search_results": max_results}
            },
        )
        usage = record_usage(self.verification_model, _usage_dict(grounded))
        text = _message_text(grounded)
        try:
            data = job.validate(parse_json_object(text))
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "llm_json_malformed", model=self.verification_model, error=str(exc), reasking=True
            )
            # One re-ask, no search this time, so native JSON mode is available.
            reask = await self._client.chat.completions.create(
                model=self.verification_model,
                messages=[
                    *messages,
                    {"role": "assistant", "content": text or "(empty reply)"},
                    {"role": "user", "content": REASK_PROMPT},
                ],
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            )
            usage = add_usage(usage, record_usage(self.verification_model, _usage_dict(reask)))
            try:
                data = job.validate(parse_json_object(_message_text(reask)))
            except (json.JSONDecodeError, ValueError) as exc2:
                logger.error(
                    "llm_json_malformed_after_reask",
                    model=self.verification_model,
                    error=str(exc2),
                )
                raise PipelineError("The fact-checker returned an unreadable answer.") from exc2

        # Grounding citations from the searched (first) call beat the model's
        # self-reported sources.
        sources = _citation_sources(grounded, data["sources"], job.max_sources)
        return job.verdict(data, sources), usage

    async def _verify(self, job: VerifyJob) -> "tuple[Verdict, dict]":
        return await run_with_retry(
            lambda: self._verify_once(job), job, retry_on=(openai.APIError,)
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
        content: "list | str"
        if image_bytes is not None:
            import base64

            data_url = f"data:{image_mime};base64,{base64.standard_b64encode(image_bytes).decode('ascii')}"
            content = [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
        else:
            content = user
        try:
            response = await self._client.chat.completions.create(
                model=model or self.verification_model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
                max_tokens=1000,
                response_format={"type": "json_object"},
            )
        except openai.APIError as exc:
            logger.warning("complete_json_api_error", error=repr(exc))
            raise PipelineError("The model is unavailable right now.") from exc
        usage = record_usage(model or self.verification_model, _usage_dict(response))
        try:
            return parse_json_object(_message_text(response)), usage
        except (json.JSONDecodeError, ValueError) as exc:
            raise PipelineError("The model returned an unreadable answer.") from exc

    async def aclose(self) -> None:
        try:
            await self._client.close()
        except Exception:  # cleanup is best-effort
            pass
        if self._extraction_provider is not None:
            await self._extraction_provider.aclose()
