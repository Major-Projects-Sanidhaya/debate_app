"""Fact check with nuance: request rules, limits, cache separation, and the same
verification behavior on every provider."""

import asyncio
import dataclasses
import json

import httpx
import anthropic
import openai
import pytest
from google.genai import errors as genai_errors

from nuance_limit import NuanceDailyLimit, nuance_daily_limit_from_env
from pipeline import verification
from pipeline.cache import ClaimCache
from pipeline.models import PipelineError, Verdict
from pipeline.providers.anthropic_provider import AnthropicProvider
from pipeline.providers.gemini_provider import GeminiProvider
from pipeline.providers.grok_provider import GrokProvider
from pipeline.providers.prompts import _RULES, NUANCE_SYSTEM, VERIFICATION_SYSTEM
from session import DebateSession
from tests.conftest import (
    FakeAnthropic,
    FakeGeminiClient,
    gemini_chunk,
    gemini_response,
    text_response,
)
from tests.test_grok_provider import FakeGrokClient, grok_response
from tests.test_session import StubProvider, make_verdict, seed
from transcript import RollingTranscript

NUANCE = {"type": "fact_check_request", "depth": "nuance"}


def nuance_verdict(claim, verdict="misleading"):
    return Verdict(
        claim=claim,
        verdict=verdict,
        confidence="medium",
        summary="Partly right.",
        sources=[{"title": f"S{i}", "url": f"https://s{i}"} for i in range(6)],
        depth="nuance",
        explanation="Read fairly, it says X. The data says Y. So it misleads.",
        key_points=["X is right", "Y is missing"],
    )


class NuanceStub(StubProvider):
    def __init__(self, nuance=None, **kwargs):
        super().__init__(**kwargs)
        self.counts["nuance"] = 0
        self.nuance_calls: list = []
        self._nuance = nuance

    async def verify_claim_nuance(self, topic, claim, *, speaker_stance, context):
        self.counts["nuance"] += 1
        self.nuance_calls.append((claim, speaker_stance, context))
        if self._nuance is not None:
            return await self._nuance(claim)
        return nuance_verdict(claim), {"input_tokens": 1, "output_tokens": 1}


class Room:
    def __init__(self, meta, redis, clock, provider, *, limit=10, mode=None):
        if mode:
            meta = dataclasses.replace(meta, fact_check_mode=mode)
        self.published: list = []
        self.records: list = []
        self.clock = clock

        async def publish(message):
            self.published.append(message)

        self.session = DebateSession(
            meta,
            provider=provider,
            cache=ClaimCache(redis),
            transcript=RollingTranscript(),
            publish=publish,
            nuance_limit=NuanceDailyLimit(redis, limit, clock=clock),
            on_verdict=self.records.append,
            clock=clock,
        )
        self.say("con", "something checkable")

    def say(self, stance, text, ago=0):
        seed(self.session, stance, text, self.clock.now - ago)

    async def ask(self, message=None, *, by="pro"):
        """Send one request; returns only the messages it produced."""
        before = len(self.published)
        await self.session.handle_fact_check_request(f"uid-{by}", by, message)
        return self.published[before:]


@pytest.fixture
def make_room(meta, fake_redis, clock):
    def make(provider=None, **kwargs):
        return Room(meta, fake_redis, clock, provider or NuanceStub(), **kwargs)

    return make


# ---------------------------------------------------------------------- depth


@pytest.mark.parametrize("message", [None, {"type": "fact_check_request"}, {"depth": "quick"}])
async def test_depth_defaults_to_quick(make_room, message):
    provider = NuanceStub()
    status, verdict = await make_room(provider).ask(message)
    assert (status["depth"], verdict["depth"]) == ("quick", "quick")
    assert "explanation" not in verdict and "key_points" not in verdict
    assert provider.counts == {"extract": 1, "verify": 1, "nuance": 0}


async def test_unknown_depth_is_rejected_without_work(make_room):
    provider = NuanceStub()
    (error,) = await make_room(provider).ask({"depth": "deepest"})
    assert error["type"] == "fact_check_error"
    assert provider.counts["extract"] == 0


async def test_nuance_flow_publishes_and_records_the_extra_fields(make_room):
    room = make_room()
    status, verdict = await room.ask(NUANCE)
    assert (status["type"], status["depth"], status["target_stance"]) == (
        "fact_check_status", "nuance", "con",
    )
    assert verdict["request_id"] == status["request_id"]
    assert verdict["depth"] == "nuance"
    assert verdict["explanation"].startswith("Read fairly")
    assert verdict["key_points"] == ["X is right", "Y is missing"]
    assert len(verdict["sources"]) == 6
    (record,) = room.records
    for field in ("depth", "explanation", "key_points", "sources", "claim"):
        assert record[field] == verdict[field]
    assert record["requested_by"] == "uid-pro"


async def test_nuance_checks_one_claim(make_room):
    async def extract(topic, window):
        return ["First", "Second"], {}

    provider = NuanceStub(extract=extract)
    await make_room(provider).ask(NUANCE)
    assert [c[0] for c in provider.nuance_calls] == ["First"]


async def test_context_is_both_speakers_labeled_over_90_seconds(make_room):
    provider = NuanceStub()
    room = make_room(provider)
    room.session.transcript.segments.clear()
    room.say("con", "too old", ago=91)
    room.say("pro", "do laws work?", ago=80)
    room.say("con", "crime fell by half", ago=5)
    await room.ask(NUANCE)
    ((_, stance, context),) = provider.nuance_calls
    assert stance == "con"
    assert context == "PRO: do laws work?\nCON: crime fell by half"


# ----------------------------------------------------------------- "Go deeper"


async def test_issued_claim_is_accepted_with_its_original_context(make_room):
    provider = NuanceStub()
    room = make_room(provider)
    (_, quick) = await room.ask()
    room.clock.now += 300  # long past every window
    room.say("con", "a different subject")
    # Either debater may ask, including the one who made the claim.
    status, verdict = await room.ask({**NUANCE, "claim": quick["claim"]}, by="con")
    assert (verdict["claim"], verdict["speaker_stance"]) == (quick["claim"], "con")
    assert status["target_stance"] == "con"
    assert provider.counts["extract"] == 1  # the claim is not extracted again
    assert provider.nuance_calls == [("Claim X", "con", "CON: something checkable")]


async def test_issued_claim_from_an_auto_check_is_accepted(make_room):
    room = make_room(mode="auto")
    await room.session.on_final_segment("pro", "a pro claim")
    (quick,) = room.published
    _, verdict = await room.ask({**NUANCE, "claim": quick["claim"]})
    assert verdict["speaker_stance"] == "pro"


@pytest.mark.parametrize("claim", ["Never issued", "claim x", "", 7, ["Claim X"], {"a": 1}])
async def test_claim_not_issued_here_is_rejected(make_room, claim):
    provider = NuanceStub()
    room = make_room(provider)
    await room.ask()
    (error,) = await room.ask({**NUANCE, "claim": claim})
    assert (error["type"], error["depth"]) == ("fact_check_error", "nuance")
    assert "already checked in this debate" in error["message"]
    assert provider.counts["nuance"] == 0
    # A rejection starts no cooldown.
    assert (await room.ask(NUANCE))[-1]["type"] == "verdict"


async def test_claim_issued_in_another_room_is_rejected(make_room):
    first, second = make_room(), make_room()
    (_, quick) = await first.ask()
    (error,) = await second.ask({**NUANCE, "claim": quick["claim"]})
    assert error["type"] == "fact_check_error"


async def test_spectators_are_rejected(make_room):
    room = make_room()
    await room.session.handle_fact_check_request("stranger", None, NUANCE)
    assert [m["type"] for m in room.published] == ["fact_check_error"]


# --------------------------------------------------------------------- slots


async def test_quick_and_auto_run_while_nuance_runs(make_room):
    release = asyncio.Event()

    async def slow(claim):
        await release.wait()
        return nuance_verdict(claim), {}

    room = make_room(NuanceStub(nuance=slow), mode="auto")
    nuance = asyncio.create_task(room.ask(NUANCE))
    await asyncio.sleep(0)
    assert (await room.ask())[-1]["depth"] == "quick"  # same user, no quick cooldown either
    await room.session.on_final_segment("con", "more")
    assert room.published[-1]["mode"] == "auto"

    (error,) = await room.ask(NUANCE, by="con")  # a second nuance does wait
    assert "already running" in error["message"]
    release.set()
    await nuance
    assert room.published[-1]["depth"] == "nuance"


async def test_nuance_runs_while_quick_runs(make_room):
    release = asyncio.Event()

    async def slow(topic, claim):
        await release.wait()
        return make_verdict(claim), {}

    room = make_room(NuanceStub(verify=slow))
    quick = asyncio.create_task(room.ask())
    await asyncio.sleep(0)
    assert (await room.ask(NUANCE))[-1]["depth"] == "nuance"
    release.set()
    await quick
    assert room.published[-1]["depth"] == "quick"


async def test_nuance_slot_is_freed_after_a_failure(make_room):
    async def fail(claim):
        raise PipelineError("Took too long.")

    room = make_room(NuanceStub(nuance=fail))
    status, error = await room.ask(NUANCE)
    assert (error["message"], error["depth"]) == ("Took too long.", "nuance")
    assert error["request_id"] == status["request_id"]
    assert (await room.ask(NUANCE, by="con"))[0]["message"].startswith("Your opponent")


# -------------------------------------------------------------------- limits


async def test_nuance_cooldown_is_30s_per_user_and_apart_from_quick(make_room):
    room = make_room()
    room.say("pro", "a pro claim")
    await room.ask(NUANCE)
    room.clock.now += 29
    (error,) = await room.ask(NUANCE)
    assert error["message"] == "You can ask for another fact check with nuance in 1s."
    assert (await room.ask())[-1]["type"] == "verdict"
    assert (await room.ask(NUANCE, by="con"))[-1]["type"] == "verdict"
    room.clock.now += 1
    assert (await room.ask(NUANCE))[-1]["type"] == "verdict"


async def test_daily_cap_per_user_across_rooms_resets_next_day(make_room, clock, fake_redis):
    first = make_room(limit=2)
    for _ in range(2):
        first.say("con", "again")
        assert (await first.ask(NUANCE))[-1]["type"] == "verdict"
        clock.now += 30

    second = make_room(limit=2)
    second.say("pro", "a pro claim")
    (error,) = await second.ask(NUANCE)
    assert "all 2 fact checks with nuance for today" in error["message"]
    assert (await second.ask())[-1]["type"] == "verdict"  # quick is not capped
    assert (await second.ask(NUANCE, by="con"))[-1]["type"] == "verdict"
    assert all(ttl == 86400 for k, ttl in fake_redis.ttls.items() if k.startswith("nuance_"))

    clock.now += 86400
    second.say("con", "next day")
    assert (await second.ask(NUANCE))[-1]["type"] == "verdict"


async def test_failed_check_does_not_use_up_the_day(make_room, clock):
    async def fail(claim):
        raise PipelineError("x")

    provider = NuanceStub(nuance=fail)
    room = make_room(provider, limit=1)
    await room.ask(NUANCE)
    provider._nuance = None
    clock.now += 30
    room.say("con", "again")
    assert (await room.ask(NUANCE))[-1]["type"] == "verdict"


async def test_redis_failure_refuses_nuance_and_frees_the_slot(make_room, fake_redis, monkeypatch):
    room = make_room()

    async def down(key):
        raise ConnectionError

    with monkeypatch.context() as m:
        m.setattr(fake_redis, "get", down)
        (error,) = await room.ask(NUANCE)
    assert "unavailable" in error["message"]
    assert (await room.ask(NUANCE))[-1]["type"] == "verdict"


@pytest.mark.parametrize("raw,expected", [(None, 10), ("", 10), ("3", 3), ("0", 0), ("x", 10)])
def test_daily_limit_env(monkeypatch, raw, expected):
    monkeypatch.delenv("NUANCE_DAILY_LIMIT", raising=False)
    if raw is not None:
        monkeypatch.setenv("NUANCE_DAILY_LIMIT", raw)
    assert nuance_daily_limit_from_env() == expected


# --------------------------------------------------------------------- cache


async def test_quick_and_nuance_cache_entries_never_mix(make_room, clock):
    provider = NuanceStub()
    room = make_room(provider)
    await room.ask()
    await room.ask(NUANCE)
    assert (provider.counts["verify"], provider.counts["nuance"]) == (1, 1)
    clock.now += 30
    room.say("con", "again")
    quick = (await room.ask())[-1]
    deep = (await room.ask(NUANCE))[-1]
    assert (provider.counts["verify"], provider.counts["nuance"]) == (1, 1)  # both hits
    assert "explanation" not in quick
    assert deep["explanation"].startswith("Read fairly") and len(deep["key_points"]) == 2


async def test_nuance_cache_is_per_match(fake_redis):
    cache = ClaimCache(fake_redis)
    await cache.put("C", nuance_verdict("C"), nuance_match_id="m1")
    assert await cache.get("C") is None
    assert await cache.get("C", nuance_match_id="m2") is None
    assert (await cache.get("c!", nuance_match_id="m1"))["key_points"]


# -------------------------------------------------------------------- prompts


def test_both_depths_share_the_neutrality_rules():
    assert VERIFICATION_SYSTEM.startswith(_RULES) and NUANCE_SYSTEM.startswith(_RULES)
    assert "strongest fair reading" in NUANCE_SYSTEM


# ------------------------------------------------- the same on every provider

GOOD = {
    "explanation": "One. Two. Three.",
    "key_points": ["a", " ", "b", 3, "c", "d", "e", "f"],
    "verdict": "misleading",
    "confidence": "medium",
    "summary": "S.",
    "sources": [{"title": f"s{i}", "url": f"https://s{i}"} for i in range(8)],
}


def anthropic_fake(script):
    client = FakeAnthropic([text_response(s) if isinstance(s, str) else s for s in script])
    return AnthropicProvider(client=client), client.messages.calls


def gemini_fake(script):
    client = FakeGeminiClient([gemini_response(s) if isinstance(s, str) else s for s in script])
    return GeminiProvider(client=client), client.aio.models.calls


def grok_fake(script):
    client = FakeGrokClient([grok_response(s) if isinstance(s, str) else s for s in script])
    return GrokProvider(client=client), client.calls


every_provider = pytest.mark.parametrize("fake", [anthropic_fake, gemini_fake, grok_fake])


def ask_provider(provider):
    return provider.verify_claim_nuance(
        "Topic", "Claim", speaker_stance="con", context="PRO: hi\nCON: Claim"
    )


@every_provider
async def test_provider_nuance_happy_path(fake):
    provider, calls = fake([json.dumps(GOOD)])
    verdict, _ = await ask_provider(provider)
    assert verdict.depth == "nuance"
    assert verdict.explanation == "One. Two. Three."
    assert verdict.key_points == ["a", "b", "c", "d", "e"]  # junk dropped, capped at 5
    assert len(verdict.sources) == 6
    assert calls[0]["model"] == provider.verification_model
    sent = str(calls[0])
    assert "strongest fair reading" in sent and "CON: Claim" in sent


@every_provider
@pytest.mark.parametrize(
    "bad",
    [
        "Here is my analysis: it is misleading.",
        json.dumps({**GOOD, "explanation": " "}),
        json.dumps({**GOOD, "explanation": "x" * 6000}),
        json.dumps({**GOOD, "key_points": "a, b"}),
        json.dumps({**GOOD, "key_points": ["only one"]}),
        json.dumps({k: v for k, v in GOOD.items() if k != "key_points"}),
    ],
)
async def test_malformed_nuance_goes_through_the_one_reask(fake, bad):
    provider, calls = fake([bad, json.dumps(GOOD)])
    verdict, _ = await ask_provider(provider)
    assert verdict.key_points and len(calls) == 2

    provider, calls = fake([bad, bad])
    with pytest.raises(PipelineError) as excinfo:
        await ask_provider(provider)
    assert "unreadable" in excinfo.value.user_message and len(calls) == 2


@every_provider
async def test_nuance_has_one_total_time_budget(fake, monkeypatch):
    async def hang(**kwargs):
        await asyncio.sleep(5)

    real = verification.nuance_job

    def short_job(*args, **kwargs):
        return real(*args, **kwargs, timeout=0.05)

    provider, calls = fake([hang, hang])
    monkeypatch.setitem(type(provider).verify_claim_nuance.__globals__, "nuance_job", short_job)
    with pytest.raises(PipelineError) as excinfo:
        await ask_provider(provider)
    assert "too long" in excinfo.value.user_message
    assert len(calls) == 1  # a second full attempt would double the wait


def test_nuance_timeout_is_a_minute_in_total():
    job = verification.nuance_job("T", "C", speaker_stance="pro", context="")
    assert (job.attempt_timeout, job.total_timeout) == (60, 60)


REQUEST = httpx.Request("POST", "https://x")


@pytest.mark.parametrize(
    "fake,error",
    [
        (
            anthropic_fake,
            anthropic.NotFoundError("x", response=httpx.Response(404, request=REQUEST), body=None),
        ),
        (gemini_fake, genai_errors.APIError(404, {"error": {"status": "NOT_FOUND"}})),
        (
            grok_fake,
            openai.NotFoundError("x", response=httpx.Response(404, request=REQUEST), body=None),
        ),
    ],
)
async def test_nuance_model_404_is_never_substituted(fake, error):
    provider, calls = fake([error])
    with pytest.raises(PipelineError) as excinfo:
        await ask_provider(provider)
    assert "misconfigured" in excinfo.value.user_message and len(calls) == 1


@pytest.mark.parametrize("raw,expected", [(None, 5), ("8", 8), ("junk", 5)])
async def test_nuance_search_cap(monkeypatch, raw, expected):
    monkeypatch.delenv("NUANCE_MAX_SEARCHES", raising=False)
    if raw:
        monkeypatch.setenv("NUANCE_MAX_SEARCHES", raw)
    provider, calls = anthropic_fake([json.dumps(GOOD)])
    await ask_provider(provider)
    assert calls[0]["tools"][0]["max_uses"] == expected
    provider, calls = grok_fake([json.dumps(GOOD)])
    await ask_provider(provider)
    parameters = calls[0]["extra_body"]["search_parameters"]
    assert parameters["max_search_results"] == 2 * expected


async def test_gemini_nuance_grounding_and_reask_schema():
    grounding = [gemini_chunk(f"g{i}", f"https://g{i}") for i in range(8)]
    provider, calls = gemini_fake(
        [gemini_response("not json", grounding=grounding), json.dumps(GOOD)]
    )
    verdict, _ = await ask_provider(provider)
    assert [s["title"] for s in verdict.sources] == [f"g{i}" for i in range(6)]
    assert "key_points" in calls[1]["config"].response_schema.properties
