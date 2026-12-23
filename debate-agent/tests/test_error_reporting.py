"""What leaves for Sentry: never transcript text, claims or device ids."""

import json
import logging

import pytest
import sentry_sdk
import structlog
from sentry_sdk.transport import Transport

import error_reporting
from logging_config import configure_logging

MATCH = "0b7c3c1e-5f0a-4c55-9d6e-2f3a4b5c6d7e"
DEVICE = "3f2c-device"
SECRET = "Gun deaths reached 48,000 in 2022"


class Captured(Transport):
    """Collects events instead of sending them."""

    def __init__(self, options):
        super().__init__(options)
        self.events: list = []

    def capture_envelope(self, envelope):
        self.events += [i.get_event() for i in envelope.items if i.get_event()]


@pytest.fixture
def events(monkeypatch):
    monkeypatch.setattr(error_reporting, "_last_sent", {})
    configure_logging(configure_stdlib=False)
    error_reporting.init_sentry(
        "http://key@localhost/1",
        service="debate-agent",
        environment="test",
        release="abc123",
        transport=Captured,
    )
    with sentry_sdk.isolation_scope():
        yield sentry_sdk.get_client().transport.events
    sentry_sdk.init()
    structlog.reset_defaults()


def fail(claim):
    transcript = [claim]  # a local variable, which the SDK would send by default
    raise ValueError(f"bad claim: {transcript[0]}")


def test_logged_exception_is_reported_without_content(events):
    try:
        fail(SECRET)
    except ValueError:
        structlog.get_logger().exception(
            "moderation_segment_failed", match_id=MATCH, text=SECRET, device_id=DEVICE
        )
    (event,) = events
    assert event["tags"] == {
        "service": "debate-agent", "match_id": MATCH, "log_event": "moderation_segment_failed",
    }
    assert event["release"] == "debate-agent@abc123"
    (error,) = event["exception"]["values"]
    assert error["type"] == "ValueError"
    assert error["stacktrace"]["frames"][-1]["function"] == "fail"
    sent = json.dumps(event)
    assert SECRET not in sent and DEVICE not in sent


def test_error_log_without_exception(events):
    structlog.get_logger().error("transcript_batch_dropped", error=SECRET, room=f"match_{MATCH}")
    structlog.get_logger().warning("not_an_error")
    (event,) = events
    assert event["message"] == "transcript_batch_dropped"
    assert event["tags"]["match_id"] == MATCH
    assert SECRET not in json.dumps(event)


def test_library_logs_and_scope_data(events):
    error_reporting.tag_match(MATCH)
    error_reporting.tag_match(SECRET)  # not a match id: ignored
    sentry_sdk.set_user({"id": DEVICE})
    sentry_sdk.set_extra("claim", SECRET)
    sentry_sdk.set_context("debate", {"claim": SECRET})
    sentry_sdk.set_tag("claim", SECRET)
    sentry_sdk.add_breadcrumb(message=SECRET)
    logging.getLogger("livekit.agents").error("failed on %s", SECRET)
    (event,) = events
    assert event["message"] == "error in livekit.agents"
    assert event["tags"] == {"service": "debate-agent", "match_id": MATCH}
    sent = json.dumps(event)
    assert SECRET not in sent and DEVICE not in sent


def test_a_log_name_built_from_content_is_not_sent(events):
    structlog.get_logger().error(SECRET)
    assert SECRET not in json.dumps(events)


def test_repeats_are_held_back(events):
    for _ in range(5):
        structlog.get_logger().error("room_check_failed")
    structlog.get_logger().error("something_else")
    assert [e["message"] for e in events] == ["room_check_failed", "something_else"]


def test_off_without_dsn(monkeypatch):
    monkeypatch.setattr(sentry_sdk, "init", lambda **_: pytest.fail("started"))
    error_reporting.init_sentry("", service="debate-agent", environment="test", release="")
