"""Queue, match and analysis metrics, the room check, and what Sentry gets to see."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
import sentry_sdk
from livekit import api
from prometheus_client import REGISTRY
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient

from app import error_reporting
from app.analysis.analyzer import AnalysisError
from app.analysis.runner import run_analysis
from app.room_monitor import RoomMonitor
from tests.conftest import auth_device
from tests.test_replicas import replicas, wait_until  # noqa: F401
from tests.test_ws import connect, ws_join


@pytest.fixture
def grown():
    """grown(name, **labels): how much a series grew during the test."""
    before = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in REGISTRY.collect()
        for s in family.samples
    }

    def growth(name, **labels):
        key = (f"debate_{name}", tuple(sorted(labels.items())))
        return (REGISTRY.get_sample_value(key[0], labels) or 0) - before.get(key, 0)

    return growth


def queue(ws, topic_id, stance):
    ws_join(ws, topic_id, stance)
    assert ws.receive_json() == {"type": "queued"}


def test_match_counts_once_and_waits_twice(replicas, topic_ids, grown):  # noqa: F811
    one, two = replicas
    with connect(one, auth_device(one)) as wa, connect(two, auth_device(two)) as wb:
        queue(wa, topic_ids[0], "pro")
        queue(wb, topic_ids[0], "con")
        assert {wa.receive_json()["type"], wb.receive_json()["type"]} == {"match_found"}
    assert grown("matches_created_total", fact_check_mode="on_demand") == 1
    assert grown("queue_wait_seconds_count") == 2
    assert 0 < grown("queue_wait_seconds_sum") < 10
    # They disconnected after the match, which is no abandon.
    assert grown("queue_abandons_total", reason="disconnect") == 0


def test_abandons(client, topic_ids, grown):
    with connect(client, auth_device(client)) as ws:
        ws.send_json({"type": "cancel"})  # not queued: doesn't count
        queue(ws, topic_ids[0], "pro")
        ws.send_json({"type": "cancel"})
        queue(ws, topic_ids[0], "pro")
        assert grown("queue_abandons_total", reason="cancel") == 1
    wait_until(lambda: grown("queue_abandons_total", reason="disconnect") == 1)
    assert grown("queue_wait_seconds_count") == 0


def test_uptime_checks_may_use_head(client):
    assert client.head("/healthz").status_code == 200


def test_unhandled_errors_count_as_5xx(sentry, monkeypatch):
    """The 5xx alert is built on this."""
    client, _ = sentry

    async def broken(*_args):
        raise RuntimeError("no")

    def count():
        labels = {"handler": "/auth/device", "method": "POST", "status": "5xx"}
        return REGISTRY.get_sample_value("http_requests_total", labels) or 0

    before = count()
    monkeypatch.setattr("app.routes.auth_routes.is_banned", broken)
    client.post("/auth/device", json={"device_id": DEVICE, "over_18": True})
    assert count() == before + 1


def test_metrics_endpoint(client):
    text = client.get("/metrics").text
    for line in (
        "debate_queue_wait_seconds_bucket",
        'debate_queue_abandons_total{reason="cancel"}',
        'debate_matches_created_total{fact_check_mode="auto"}',
        'debate_analysis_jobs_total{outcome="failed"}',
        "debate_rooms_without_agent",
    ):
        assert line in text


# ------------------------------------------------------------------- analysis


class Session:
    """Just enough of a database for run_analysis."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def execute(self, _statement):
        return Rows()

    async def commit(self):
        pass


class Rows:
    def one(self):
        return "Topic", datetime(2026, 1, 1, tzinfo=UTC)

    def __iter__(self):
        return iter([(1, "pro", "Hello.")])


@pytest.mark.parametrize(
    "error,outcome",
    [(None, "done"), (AnalysisError("x"), "failed"), (KeyError("x"), "failed"),
     (TimeoutError(), "timeout")],
)
async def test_analysis_outcomes(error, outcome, grown):
    class Analyzer:
        async def analyze(self, topic, lines):
            if error:
                raise error
            return NS(model="m", usage={}, result=NS(findings=[], model_dump=dict))

    await run_analysis(Session, Analyzer(), uuid.uuid4(), datetime.now(UTC))
    grew = {o: grown("analysis_jobs_total", outcome=o)
            for o in ("done", "failed", "timeout", "cancelled")}
    assert grew == {**dict.fromkeys(grew, 0), outcome: 1}


# ---------------------------------------------------------------- room check


class FakeRooms:
    def __init__(self, **rooms):
        self.rooms = rooms

    async def list_rooms(self, _request):
        return NS(rooms=[NS(name=n) for n in self.rooms])

    async def list_participants(self, request):
        people = self.rooms[request.room]
        if people is None:
            raise api.TwirpError(api.TwirpErrorCode.NOT_FOUND, "gone", status=404)
        return NS(participants=[NS(identity=i) for i in people])


async def test_rooms_without_agent():
    now = [0.0]
    lk = FakeRooms(
        match_ok=["u1", "fc-agent"], match_bad=["u2", "u3"], match_empty=[], match_gone=None,
        other=["u4"],
    )
    monitor = RoomMonitor(NS(room=lk), clock=lambda: now[0])
    assert await monitor.check() == 0
    now[0] = 29
    assert await monitor.check() == 0
    now[0] = 30
    assert await monitor.check() == 1
    lk.rooms["match_ok"] = ["u1"]  # the agent died in the middle of a debate
    assert await monitor.check() == 1
    now[0] = 60
    assert await monitor.check() == 2
    lk.rooms["match_bad"].append("fc-agent")
    del lk.rooms["match_ok"]
    assert await monitor.check() == 0
    lk.rooms["match_bad"].remove("fc-agent")
    assert await monitor.check() == 0  # a new 30 seconds


# -------------------------------------------------------------------- Sentry


class Captured(Transport):
    """Collects events instead of sending them."""

    def __init__(self, options):
        super().__init__(options)
        self.events: list = []

    def capture_envelope(self, envelope):
        self.events += [i.get_event() for i in envelope.items if i.get_event()]


DEVICE = "3f2c-device"
SECRET = "Gun deaths reached 48,000 in 2022"


@pytest.fixture
def sentry(settings, topic_ids, monkeypatch):
    from app.main import create_app

    real_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: real_init(**kw, transport=Captured))
    monkeypatch.setattr(error_reporting, "_last_sent", {})
    # The HTTP metrics count for the first app of a process only. Make this the first.
    for collector, names in list(REGISTRY._collector_to_names.items()):
        if any(name.startswith("http_") for name in names):
            REGISTRY.unregister(collector)
    settings.sentry_dsn = "http://key@localhost/1"
    settings.sentry_release = "abc123"
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        yield client, sentry_sdk.get_client().transport.events
    real_init()


def test_unhandled_error_is_reported_without_content(sentry, settings, monkeypatch):
    client, events = sentry

    async def broken(session, match_id):
        text = SECRET  # noqa: F841  (local variables must not be sent)
        raise ValueError(f"cannot store {SECRET}")

    monkeypatch.setattr("app.routes.internal_matches._load_match", broken)
    match_id = str(uuid.uuid4())
    segment = {"seq": 1, "stance": "pro", "text": SECRET, "start_ms": 1, "end_ms": 2}
    response = client.post(
        f"/internal/matches/{match_id}/transcript",
        headers={"X-Internal-Key": settings.internal_api_key},
        json={"segments": [segment]},
    )
    assert response.status_code == 500
    (event,) = events
    assert event["tags"] == {"service": "debate-api", "match_id": match_id}
    assert event["release"] == "debate-api@abc123"
    assert event["exception"]["values"][-1]["type"] == "ValueError"
    assert event["transaction"] == "/internal/matches/{match_id}/transcript"
    sent = json.dumps(event)
    assert SECRET not in sent and settings.internal_api_key not in sent


def test_device_ids_and_tokens_are_not_sent(sentry, monkeypatch):
    client, events = sentry

    async def broken(*_args):
        raise RuntimeError("no")

    token = auth_device(client)["token"]
    monkeypatch.setattr("app.routes.auth_routes.is_banned", broken)
    monkeypatch.setattr("app.ws._handle_join", broken)
    client.post("/auth/device", json={"device_id": DEVICE, "over_18": True})
    with client.websocket_connect(f"/ws/match?token={token}") as ws:
        ws_join(ws, 1, "pro")
        wait_until(lambda: len(events) == 2)
    assert events[1]["tags"]["log_event"] == "ws_error"
    sent = json.dumps(events)
    assert DEVICE not in sent and token not in sent
