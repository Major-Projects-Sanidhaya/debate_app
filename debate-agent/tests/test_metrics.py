"""Metric values, their labels, and the way from a debate's process to /metrics."""

import subprocess
import sys
from pathlib import Path

import pytest

import metrics
from moderation.config import ModerationConfig
from moderation.moderator import Moderator
from pipeline.models import PipelineError
from pipeline.providers.anthropic_provider import AnthropicProvider
from pipeline.usage import set_usage_listener
from tests.conftest import FakeAnthropic, text_response
from tests.test_session import build_session, make_provider, seed
from transcript import RollingTranscript


@pytest.fixture
def grown():
    """grown(name, **labels): how much a series grew during the test."""

    def value(name, labels):
        return metrics.REGISTRY.get_sample_value(f"debate_agent_{name}", labels) or 0

    before = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in metrics.REGISTRY.collect()
        for s in family.samples
    }
    return lambda name, **labels: value(name, labels) - before.get(
        (f"debate_agent_{name}", tuple(sorted(labels.items()))), 0
    )


async def test_verdict_then_cache_hit(meta, fake_redis, clock, grown):
    for _ in range(2):
        session = build_session(meta, fake_redis, clock, [], make_provider())
        seed(session, "con", "something", clock.now)
        await session.handle_fact_check_request("uid-pro", "pro")
    assert grown("fact_checks_total", depth="quick", outcome="false") == 2
    assert grown("claim_cache_lookups_total", result="miss") == 1
    assert grown("claim_cache_lookups_total", result="hit") == 1
    # A cache hit takes no time and would hide a slow model.
    assert grown("fact_check_seconds_count", depth="quick") == 1


async def test_failure_counts_with_its_latency(meta, fake_redis, clock, grown):
    async def slow_failure(topic, claim):
        clock.advance(50)
        raise PipelineError("took too long")

    provider = make_provider()
    provider._verify = slow_failure
    session = build_session(meta, fake_redis, clock, [], provider)
    seed(session, "con", "something", clock.now)
    await session.handle_fact_check_request("uid-pro", "pro")
    assert grown("fact_checks_total", depth="quick", outcome="failed") == 1
    assert grown("fact_check_seconds_bucket", depth="quick", le="45.0") == 0
    assert grown("fact_check_seconds_bucket", depth="quick", le="60.0") == 1


async def test_rejected_and_no_claims(meta, fake_redis, clock, grown):
    session = build_session(meta, fake_redis, clock, [], make_provider(claims=()))
    await session.handle_fact_check_request("uid-pro", "pro")  # nothing said yet
    seed(session, "con", "something", clock.now)
    await session.handle_fact_check_request("uid-pro", "pro")
    assert grown("fact_checks_total", depth="quick", outcome="rejected") == 1
    assert grown("fact_checks_total", depth="quick", outcome="no_claims") == 1


async def test_every_llm_response_counts_even_a_useless_one(grown):
    set_usage_listener(metrics.llm_call)
    try:
        provider = AnthropicProvider(
            client=FakeAnthropic([text_response("not json"), text_response("still not json")])
        )
        with pytest.raises(PipelineError):
            await provider.extract_claims("Topic", "window")
    finally:
        set_usage_listener(None)
    model = provider.extraction_model
    assert grown("llm_tokens_total", model=model, type="input") == 200
    assert grown("llm_tokens_total", model=model, type="output") == 100
    assert grown("llm_cost_usd_total", model=model) == pytest.approx(
        (200 * 0.10 + 100 * 0.50) / 1_000_000
    )


def test_unpriced_model_is_counted_as_such(grown):
    usage = {"input_tokens": 10, "output_tokens": 5, "thought_tokens": 3}
    assert metrics.llm_call("some-model", usage) is None
    assert grown("llm_unpriced_calls_total", model="some-model") == 1
    assert grown("llm_tokens_total", model="some-model", type="thought") == 3


async def test_moderation_event(grown):
    class Internal:
        async def post_event(self, **_):
            pass

    moderator = Moderator(
        match_id="m",
        provider=None,
        internal_client=Internal(),
        transcript=RollingTranscript(),
        config=ModerationConfig(test_phrase="banana"),
    )
    await moderator.on_final_segment("pro", "a banana")
    labels = {"source": "transcript", "category": "test", "severity": "severe"}
    assert grown("moderation_events_total", **labels) == 1


def test_stt_minutes(grown):
    meter = metrics.SttMeter()
    for _ in range(2000):
        meter.add(0.01)
    assert grown("stt_minutes_total") == pytest.approx(15 / 60, abs=0.001)
    meter.flush()
    meter.flush()
    assert grown("stt_minutes_total") == pytest.approx(20 / 60, abs=0.001)


def test_killed_room_stops_counting():
    now = [0.0]
    rooms = metrics._ActiveRooms(clock=lambda: now[0])

    def active():
        return next(rooms.collect()).samples[0].value

    for room in ("a", "b", "c"):
        rooms.update(room, True)
    rooms.update("a", False)
    assert active() == 2
    now[0] = 40
    rooms.update("b", True)
    now[0] = 50  # nothing from c for 50 seconds
    assert active() == 1


def test_labels_never_identify_anyone():
    allowed = {"depth", "outcome", "result", "model", "type", "source", "category", "severity"}
    for metric in metrics._METRICS.values():
        assert set(metric._labelnames) <= allowed


RELAY = """
import multiprocessing, os, socket, sys, time, urllib.request
import metrics

def debate():
    metrics.moderation_event("video", "sexual_content", "severe")
    metrics.agent_ready(1.5)
    metrics._emit("room", 1, room="match_x")

if __name__ == "__main__":
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    metrics.start_server(port)
    for _ in range(2):
        p = multiprocessing.get_context(sys.argv[1]).Process(target=debate)
        p.start(); p.join()
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(
        b"junk", ("127.0.0.1", int(os.environ["METRICS_RELAY_PORT"])))
    time.sleep(0.2)
    print(urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics").read().decode())
"""


@pytest.mark.parametrize("method", ["spawn", "forkserver"])  # macOS and Linux defaults
def test_measurements_reach_the_main_process(tmp_path, method):
    script = tmp_path / "relay.py"
    script.write_text(RELAY)
    root = str(Path(__file__).resolve().parent.parent)
    out = subprocess.run(
        [sys.executable, str(script), method],
        capture_output=True, text=True, timeout=60, env={"PYTHONPATH": root, "PATH": ""},
    )
    assert out.returncode == 0, out.stderr
    assert (
        'debate_agent_moderation_events_total{category="sexual_content",severity="severe",'
        'source="video"} 2.0'
    ) in out.stdout
    assert "debate_agent_ready_seconds_count 2.0" in out.stdout
    assert "debate_agent_rooms_active 1.0" in out.stdout
