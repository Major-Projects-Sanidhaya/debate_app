"""GrokProvider behavior against a fake OpenAI-shaped xAI client (no network)."""

import asyncio
from types import SimpleNamespace as NS

import httpx
import openai
import pytest

from pipeline.models import PipelineError
from pipeline.providers import get_provider
from pipeline.providers.grok_provider import (
    GrokProvider,
    _citation_sources,
    _x_post_title,
)

GOOD_JSON = (
    '{"verdict":"false","confidence":"high",'
    '"summary":"Natural gas is the largest US electricity source, per EIA.",'
    '"sources":[{"title":"Model Source","url":"https://model.example"}]}'
)


def grok_response(
    content, *, citations=None, annotations=None, prompt_tokens=120, completion_tokens=40,
    num_sources_used=None,
):
    message = NS(content=content, annotations=annotations)
    usage = NS(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        num_sources_used=num_sources_used,
    )
    return NS(choices=[NS(message=message)], usage=usage, citations=citations)


class FakeCompletions:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("FakeGrok ran out of scripted responses")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return await item(**kwargs)
        return item


class FakeGrokClient:
    def __init__(self, script):
        self.chat = NS(completions=FakeCompletions(script))
        self.closed = False

    async def close(self):
        self.closed = True

    @property
    def calls(self):
        return self.chat.completions.calls


class FakeExtractionProvider:
    """Stand-in for the delegated Gemini extractor."""

    extraction_model = "gemini-fake"

    def __init__(self):
        self.calls: list = []

    async def extract_claims(self, topic, window):
        self.calls.append((topic, window))
        return ["Delegated claim"], {"input_tokens": 1, "output_tokens": 1}

    async def aclose(self):
        pass


def make_provider(script, *, extraction_provider=None):
    client = FakeGrokClient(script)
    return GrokProvider(client=client, extraction_provider=extraction_provider), client


def not_found_error():
    req = httpx.Request("POST", "https://api.x.ai/v1/chat/completions")
    return openai.NotFoundError("model not found", response=httpx.Response(404, request=req), body=None)


# ----------------------------------------------------------------- verification


async def test_verify_grounded_json_with_citations():
    provider, client = make_provider([
        grok_response(
            GOOD_JSON,
            citations=["https://eia.gov/electricity", "https://x.com/EIAgov/status/42"],
            num_sources_used=5,
        )
    ])
    verdict, usage = await provider.verify_claim("Energy", "Wind and solar are the largest source")

    assert verdict.verdict == "false"
    assert verdict.confidence == "high"
    # Sources come from the API citations, not the model's self-reported list.
    assert verdict.sources == [
        {"title": "eia.gov", "url": "https://eia.gov/electricity"},
        {"title": "@EIAgov on X", "url": "https://x.com/EIAgov/status/42"},
    ]
    # Search count surfaced under a distinct field for cost visibility.
    assert usage["search_tool_calls"] == 5
    assert usage["input_tokens"] == 120 and usage["output_tokens"] == 40

    # The grounded call enabled live search and did NOT force JSON mode.
    call = client.calls[0]
    assert call["extra_body"]["search_parameters"]["mode"] == "on"
    sources = call["extra_body"]["search_parameters"]["sources"]
    assert {"type": "web"} in sources and {"type": "x"} in sources
    assert "response_format" not in call
    assert call["model"] == "grok-4.3"


async def test_json_from_text_reask_then_success():
    provider, client = make_provider([
        grok_response("Based on my research this looks false.", citations=["https://eia.gov/x"]),
        grok_response(GOOD_JSON),  # the re-ask returns clean JSON
    ])
    verdict, _ = await provider.verify_claim("Energy", "claim")

    assert verdict.verdict == "false"
    assert len(client.calls) == 2
    # Grounded citations from the FIRST call are still used for sources.
    assert verdict.sources == [{"title": "eia.gov", "url": "https://eia.gov/x"}]
    # The re-ask drops search and uses native JSON mode.
    reask = client.calls[1]
    assert reask["response_format"] == {"type": "json_object"}
    assert "extra_body" not in reask
    assert reask["messages"][-1]["role"] == "user"  # corrective REASK_PROMPT


async def test_reask_failure_raises_unreadable():
    provider, client = make_provider([
        grok_response("still prose"),
        grok_response("more prose, no json"),
    ])
    with pytest.raises(PipelineError) as excinfo:
        await provider.verify_claim("T", "C")
    assert "unreadable" in excinfo.value.user_message
    assert len(client.calls) == 2  # exactly one re-ask


async def test_sources_clamped_to_three():
    provider, _ = make_provider([
        grok_response(GOOD_JSON, citations=[f"https://s{i}.gov/a" for i in range(5)])
    ])
    verdict, _ = await provider.verify_claim("T", "C")
    assert len(verdict.sources) == 3
    assert [s["url"] for s in verdict.sources] == [f"https://s{i}.gov/a" for i in range(3)]


async def test_sources_fall_back_to_model_when_no_citations():
    provider, _ = make_provider([grok_response(GOOD_JSON, citations=None)])
    verdict, _ = await provider.verify_claim("T", "C")
    assert verdict.sources == [{"title": "Model Source", "url": "https://model.example"}]


async def test_web_title_prefers_model_title_over_index_label():
    # Annotations often carry a bare index label ("1") as title; a matching
    # model source provides the real title.
    resp = grok_response(
        GOOD_JSON,
        annotations=[NS(type="url_citation", url="https://apnews.com/article", title="1")],
    )
    model_source = '{"title":"AP: Gas leads US grid","url":"https://apnews.com/article"}'
    good = GOOD_JSON.replace('{"title":"Model Source","url":"https://model.example"}', model_source)
    provider, _ = make_provider([grok_response(good, annotations=resp.choices[0].message.annotations)])
    verdict, _ = await provider.verify_claim("T", "C")
    assert verdict.sources == [{"title": "AP: Gas leads US grid", "url": "https://apnews.com/article"}]


async def test_model_404_never_substitutes():
    provider, client = make_provider([not_found_error()])
    with pytest.raises(PipelineError) as excinfo:
        await provider.verify_claim("T", "C")
    assert "misconfigured" in excinfo.value.user_message
    assert len(client.calls) == 1  # no retry, no swap
    assert client.calls[0]["model"] == "grok-4.3"


async def test_verify_timeout_retries_once_then_errors():
    async def hang(**kwargs):
        await asyncio.sleep(5)

    provider, client = make_provider([hang, hang])
    with pytest.raises(PipelineError) as excinfo:
        await provider.verify_claim("T", "C", timeout=0.05)
    assert "too long" in excinfo.value.user_message
    assert len(client.calls) == 2  # original + one retry


# -------------------------------------------------------------- X-post titles


def test_x_post_title_from_url_handle():
    assert _x_post_title("https://x.com/AOC/status/123", {}) == "@AOC on X"


def test_x_post_title_from_meta_author_and_text():
    title = _x_post_title(
        "https://x.com/i/status/9",
        {"handle": "@POTUS", "text": "We passed the infrastructure bill today"},
    )
    assert title == "@POTUS: We passed the infrastructure bill today"


def test_x_post_title_truncates_long_text():
    title = _x_post_title("https://x.com/user/status/1", {"handle": "user", "text": "x" * 200})
    assert title.startswith("@user: ") and title.endswith("…") and len(title) < 110


def test_x_post_title_no_handle_no_text():
    assert _x_post_title("https://x.com/i/status/9", {}) == "Post on X"


def test_citation_sources_dedups_across_citations_and_annotations():
    resp = grok_response(
        "x",
        citations=["https://a.gov/1"],
        annotations=[NS(type="url_citation", url="https://a.gov/1", title="1")],
    )
    sources = _citation_sources(resp, [])
    assert sources == [{"title": "a.gov", "url": "https://a.gov/1"}]  # not duplicated


# ------------------------------------------------------------------ extraction


async def test_extraction_delegates_to_gemini_by_default(monkeypatch):
    monkeypatch.delenv("GROK_EXTRACTION_MODEL", raising=False)
    fake_gemini = FakeExtractionProvider()
    provider, client = make_provider([], extraction_provider=fake_gemini)

    claims, _ = await provider.extract_claims("Topic", "window text")

    assert claims == ["Delegated claim"]
    assert fake_gemini.calls == [("Topic", "window text")]
    assert client.calls == []  # Grok itself is not called for extraction
    assert provider.extraction_model == "gemini-fake"


async def test_extraction_runs_on_grok_when_model_set(monkeypatch):
    monkeypatch.setenv("GROK_EXTRACTION_MODEL", "grok-4.5")
    provider, client = make_provider([
        grok_response('{"claims": ["A is 1", "B is 2", "C is 3"]}')
    ])
    claims, usage = await provider.extract_claims("Topic", "window")

    assert claims == ["A is 1", "B is 2"]  # clamped to 2
    assert provider.extraction_model == "grok-4.5"
    call = client.calls[0]
    assert call["model"] == "grok-4.5"
    assert call["response_format"] == {"type": "json_object"}
    assert "extra_body" not in call  # no search on extraction
    assert usage["input_tokens"] == 120


# ---------------------------------------------------------- provider selection


def test_get_provider_selects_grok(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "grok")
    monkeypatch.setenv("XAI_API_KEY", "xai-dummy")
    monkeypatch.delenv("GROK_EXTRACTION_MODEL", raising=False)
    provider = get_provider()
    assert isinstance(provider, GrokProvider)
    assert provider.name == "grok"


def test_grok_requires_key_without_client(monkeypatch):
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        GrokProvider()
    assert "console.x.ai" in str(excinfo.value)
