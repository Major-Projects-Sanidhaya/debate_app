"""The daily LLM budget: what counts, what it blocks, what keeps working."""

import pytest

from config import AgentConfig
from spend import DailySpend, SpendCollector, parse_budget, spend_key
from tests.test_nuance import NuanceStub, Room


@pytest.fixture
def make_room(meta, fake_redis, clock):
    def make(budget, **kwargs):
        provider = NuanceStub()
        room = Room(meta, fake_redis, clock, provider, **kwargs)
        room.spend = room.session._spend = DailySpend(fake_redis, budget, clock=clock)
        return room, provider

    return make


async def test_nuance_is_refused_at_the_budget_and_quick_still_works(make_room):
    room, provider = make_room(1.0)
    await room.spend.add(0.6)
    assert [m["type"] for m in await room.ask({"depth": "nuance"})][-1] == "verdict"

    await room.spend.add(0.4)
    room.clock.advance(31)
    room.say("con", "something new")
    (error,) = await room.ask({"depth": "nuance"})
    assert (error["type"], error["depth"]) == ("fact_check_error", "nuance")
    assert set(error) == {"type", "request_id", "message", "depth"}  # contract unchanged
    assert "budget" in error["message"] and "Quick fact checks still work" in error["message"]

    status, verdict = await room.ask({"depth": "quick"})
    assert (status["type"], verdict["type"]) == ("fact_check_status", "verdict")


async def test_a_refusal_uses_up_nothing(make_room, fake_redis):
    room, provider = make_room(1.0)
    await room.spend.add(1.0)
    before = dict(provider.counts)
    await room.ask({"depth": "nuance"})
    assert provider.counts == before
    assert not any(key.startswith("nuance_daily:") for key in fake_redis.store)
    # No cooldown either: with budget again, the next request is accepted.
    room.session._spend = DailySpend(fake_redis, 5.0, clock=room.clock)
    assert (await room.ask({"depth": "nuance"}))[-1]["type"] == "verdict"


async def test_the_budget_is_shared_and_resets_at_midnight_utc(fake_redis, clock):
    one, two = (DailySpend(fake_redis, 1.0, clock=clock) for _ in range(2))
    await one.add(0.5)
    await two.add(0.5)
    assert await one.budget_reached() and await two.budget_reached()
    assert fake_redis.ttls[spend_key(clock.now)] == 48 * 3600
    clock.advance(24 * 3600)
    assert not await one.budget_reached()


async def test_no_budget_means_no_limit(fake_redis, clock):
    spend = DailySpend(fake_redis, None, clock=clock)
    await spend.add(1000)
    assert not await spend.budget_reached()


async def test_redis_down_refuses_nuance_only(make_room):
    room, _ = make_room(1.0)

    class Down:
        async def get(self, key):
            raise ConnectionError

    room.session._spend = DailySpend(Down(), 1.0)
    (error,) = await room.ask({"depth": "nuance"})
    assert "unavailable" in error["message"]
    assert (await room.ask())[-1]["type"] == "verdict"


@pytest.mark.parametrize("raw,expected", [(None, None), ("", None), ("10", 10), (" 2.5 ", 2.5)])
def test_parse_budget(raw, expected):
    assert parse_budget(raw) == expected


@pytest.mark.parametrize("raw", ["ten", "-1", "nan", "inf", "$5"])
def test_invalid_budget_stops_production(raw):
    with pytest.raises(ValueError):
        parse_budget(raw)
    problems = AgentConfig(llm_daily_budget=raw).production_problems()
    assert any("LLM_DAILY_BUDGET_USD" in p for p in problems)


def test_collector_exports_spend_and_budget(clock):
    class Redis:
        def get(self, key):
            return "1.25" if key == spend_key(clock.now) else None

    class Down:
        def get(self, key):
            raise ConnectionError

    def exported(redis, budget):
        found = SpendCollector("", budget, clock=clock, client=redis).collect()
        return {f.name: f.samples[0].value for f in found}

    spend, limit = "debate_agent_llm_spend_today_usd", "debate_agent_llm_daily_budget_usd"
    assert exported(Redis(), 5.0) == {spend: 1.25, limit: 5.0}
    assert exported(Redis(), None) == {spend: 1.25}
    assert exported(Down(), 5.0) == {limit: 5.0}  # Redis down: unknown, not zero
