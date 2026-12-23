"""Error reports to Sentry, with nothing a user said in them.

Off unless a DSN is given. A report is rebuilt from a short list of fields, so
whatever the SDK or a library adds is left out by default. Exception messages are
dropped too: a database or JSON error can quote a transcript, a claim or a device id.
For the message, search the logs for the match_id at that time.
"""

import re
import sys
import time

import sentry_sdk
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.threading import ThreadingIntegration

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_MATCH_ID = re.compile(rf"(?:match_)?({UUID})")
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")

_EVENT_FIELDS = ("event_id", "timestamp", "level", "platform", "release", "environment", "sdk")
_FRAME_FIELDS = (
    "filename", "function", "module", "lineno", "in_app", "pre_context", "context_line",
    "post_context",
)
# The free plan has 5,000 errors a month; one failing loop could use them up in a day.
REPEAT_SECONDS = 600
_last_sent: "dict[tuple, float]" = {}


def init_sentry(
    dsn: str, *, service: str, environment: str, release: str, integrations: tuple = (), **options
) -> None:
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=f"{service}@{release}" if release else None,
        default_integrations=False,
        integrations=[
            AtexitIntegration(callback=lambda pending, timeout: None),
            DedupeIntegration(),
            ExcepthookIntegration(),
            ThreadingIntegration(),
            # Libraries' error logs. Ours come from report_errors below.
            LoggingIntegration(level=None, event_level=40, breadcrumb_level=None),
            *integrations,
        ],
        max_breadcrumbs=0,
        max_request_body_size="never",
        auto_session_tracking=False,
        send_client_reports=False,
        before_send=scrub,
        **options,
    )
    sentry_sdk.get_global_scope().set_tag("service", service)


def tag_match(value: object) -> None:
    """Tag what is reported from here on with a match id, given as an id or room name."""
    match = _MATCH_ID.fullmatch(str(value))
    if match:
        sentry_sdk.set_tag("match_id", match[1])


def report_errors(_logger, method: str, event_dict):
    """structlog processor: send error logs, by name only."""
    if method not in ("error", "critical") or not sentry_sdk.get_client().is_active():
        return event_dict
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("log_event", str(event_dict.get("event")))
        match = _MATCH_ID.fullmatch(str(event_dict.get("match_id") or event_dict.get("room")))
        if match:
            scope.set_tag("match_id", match[1])
        exc_info = event_dict.get("exc_info")
        if exc_info is True:
            exc_info = sys.exc_info()
        if exc_info:
            sentry_sdk.capture_exception(exc_info)
        else:
            sentry_sdk.capture_event({"level": "error", "message": "x"})
    return event_dict


def scrub(event, _hint):
    out = {k: event[k] for k in _EVENT_FIELDS if k in event}
    given = event.get("tags") or {}
    tags = {"service": given.get("service")}
    match = _MATCH_ID.fullmatch(str(given.get("match_id")))
    if match:
        tags["match_id"] = match[1]
    name = str(given.get("log_event"))
    if _EVENT_NAME.fullmatch(name) and "log_event" in given:
        tags["log_event"] = name
    else:
        name = f"error in {event.get('logger') or 'the app'}"
    out["tags"] = tags
    # A route template. The other sources are raw URLs, and /ws/match has a token in its URL.
    if (event.get("transaction_info") or {}).get("source") in ("route", "component"):
        out["transaction"] = event.get("transaction")

    values = (event.get("exception") or {}).get("values") or []
    if values:
        out["exception"] = {"values": [_exception(v) for v in values]}
    else:
        out["message"] = name

    frames = ((values[-1].get("stacktrace") or {}).get("frames") if values else None) or [{}]
    key = (
        tags.get("log_event") or out.get("message"),
        values[-1].get("type") if values else None,
        frames[-1].get("filename"),
        frames[-1].get("lineno"),
    )
    now = time.monotonic()
    if key in _last_sent and now - _last_sent[key] < REPEAT_SECONDS:
        return None
    _last_sent[key] = now
    return out


def _exception(value: dict) -> dict:
    out = {k: value[k] for k in ("type", "module") if k in value}
    mechanism = value.get("mechanism") or {}
    out["mechanism"] = {k: mechanism[k] for k in ("type", "handled") if k in mechanism}
    frames = (value.get("stacktrace") or {}).get("frames") or []
    out["stacktrace"] = {
        "frames": [{k: f[k] for k in _FRAME_FIELDS if k in f} for f in frames]
    }
    return out
