"""Strict-JSON calling convention shared by extraction and verification.

Both pipeline stages demand a raw JSON object from the model. If the reply
doesn't parse (or fails the caller's validation), we re-ask exactly once —
appending the bad reply and a corrective user turn — then give up so the
caller can emit fact_check_error.
"""

import json

import structlog

from pipeline.usage import record_usage

logger = structlog.get_logger(__name__)

REASK_PROMPT = (
    "Your previous reply was not valid JSON matching the required schema. "
    "Respond again with ONLY the JSON object — no prose, no code fences."
)


class MalformedResponseError(Exception):
    pass


def extract_text(response) -> str:
    """Concatenate text blocks; server tool blocks (web search) are skipped."""
    parts = []
    for block in response.content:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
    return "".join(parts).strip()


def usage_dict(response) -> dict:
    usage = getattr(response, "usage", None)
    out = {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
    }
    # Only present when something enables prompt caching (we don't, but a proxy
    # behind ANTHROPIC_BASE_URL may). Billed, and not part of input_tokens.
    for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        cached = getattr(usage, key, None)
        if cached:
            out[key] = cached
    server = getattr(usage, "server_tool_use", None)
    searches = getattr(server, "web_search_requests", None)
    if searches:
        out["web_search_requests"] = searches
    return out


def add_usage(a: dict, b: dict) -> dict:
    merged = dict(a)
    for key, value in b.items():
        merged[key] = merged.get(key, 0) + value
    return merged


MAX_SOURCES = 3


def validate_verdict_payload(data: dict, *, max_sources: int = MAX_SOURCES) -> dict:
    """Contract validation for the verification JSON, shared by all providers.
    (Moved unchanged from the original Anthropic verification module.)"""
    from pipeline.models import CONFIDENCES, VERDICTS

    if data.get("verdict") not in VERDICTS:
        raise ValueError(f"invalid verdict: {data.get('verdict')!r}")
    if data.get("confidence") not in CONFIDENCES:
        raise ValueError(f"invalid confidence: {data.get('confidence')!r}")
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("missing summary")
    raw_sources = data.get("sources", [])
    if not isinstance(raw_sources, list):
        raise ValueError('"sources" must be a list')
    sources = []
    for entry in raw_sources[:max_sources]:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("title"), str)
            and isinstance(entry.get("url"), str)
        ):
            sources.append({"title": entry["title"], "url": entry["url"]})
    return {
        "verdict": data["verdict"],
        "confidence": data["confidence"],
        "summary": summary.strip(),
        "sources": sources,
    }


NUANCE_MAX_SOURCES = 6
NUANCE_MAX_KEY_POINTS = 5
NUANCE_MIN_KEY_POINTS = 2
# Explanation and key points together. Far above what the prompt asks for; keeps a
# runaway answer inside one LiveKit data packet (about 15 KiB).
NUANCE_MAX_CHARS = 5000


def validate_nuance_payload(data: dict) -> dict:
    """The verdict fields plus the nuance ones. Sentence count is left to the
    prompt: abbreviations make counting it here unreliable."""
    out = validate_verdict_payload(data, max_sources=NUANCE_MAX_SOURCES)
    explanation = data.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip():
        raise ValueError("missing explanation")
    raw_points = data.get("key_points")
    if not isinstance(raw_points, list):
        raise ValueError('"key_points" must be a list')
    points = [p.strip() for p in raw_points if isinstance(p, str) and p.strip()]
    if len(points) < NUANCE_MIN_KEY_POINTS:
        raise ValueError(f'"key_points" needs at least {NUANCE_MIN_KEY_POINTS} entries')
    points = points[:NUANCE_MAX_KEY_POINTS]
    if len(explanation) + sum(map(len, points)) > NUANCE_MAX_CHARS:
        raise ValueError("explanation and key points are too long")
    out["explanation"] = explanation.strip()
    out["key_points"] = points
    return out


def parse_json_object(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        # tolerate fenced output rather than burning a re-ask on it
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("top-level JSON value is not an object")
    return data


async def request_strict_json(
    client,
    *,
    model: str,
    system: str,
    messages: list,
    max_tokens: int,
    validate,
    tools: "list | None" = None,
) -> "tuple[dict, dict]":
    """Call the model, parse+validate strict JSON, re-ask once on failure.

    `validate(data) -> dict` should raise ValueError on contract violations.
    Returns (validated_data, usage_totals).
    """
    kwargs = {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages}
    if tools is not None:
        kwargs["tools"] = tools

    response = await client.messages.create(**kwargs)
    usage = record_usage(model, usage_dict(response))
    text = extract_text(response)
    try:
        return validate(parse_json_object(text)), usage
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("llm_json_malformed", model=model, error=str(exc), reasking=True)

    # One re-ask demanding valid JSON. The assistant turn sits mid-conversation
    # (not a trailing prefill), which every current model accepts. No tools on
    # the re-ask: it only reformats the answer it already produced.
    reask_messages = messages + [
        {"role": "assistant", "content": text or "(empty reply)"},
        {"role": "user", "content": REASK_PROMPT},
    ]
    response = await client.messages.create(
        model=model, max_tokens=max_tokens, system=system, messages=reask_messages
    )
    usage = add_usage(usage, record_usage(model, usage_dict(response)))
    text = extract_text(response)
    try:
        return validate(parse_json_object(text)), usage
    except (json.JSONDecodeError, ValueError) as exc:
        logger.error("llm_json_malformed_after_reask", model=model, error=str(exc))
        raise MalformedResponseError(str(exc)) from exc
