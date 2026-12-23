"""Prometheus metrics for the worker.

livekit-agents runs every debate in its own process, but Prometheus scrapes one
port. So a debate's process sends each measurement to the main process as a UDP
packet on the loopback interface, and the main process keeps the totals and serves
/metrics. A lost packet costs one measurement, never a debate.

Labels take a handful of fixed values. Never label by match, user or claim: every
combination is a separate series, and Grafana Cloud's free plan has 10,000.
"""

import asyncio
import json
import os
import socket
import threading
import time

import structlog
from prometheus_client import CollectorRegistry, Counter, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily

from moderation.classifier import TEXT_CATEGORIES, VIDEO_CATEGORIES, VIDEO_CATEGORY_MAP
from pipeline.pricing import MODEL_PRICES, estimate_cost_usd

logger = structlog.get_logger(__name__)

DEFAULT_PORT = 9108
RELAY_PORT_VAR = "METRICS_RELAY_PORT"  # set for the debates' processes, not by hand
HEARTBEAT_SECONDS = 15
STT_REPORT_SECONDS = 15
ROOM_EXPIRY_SECONDS = 3 * HEARTBEAT_SECONDS

DEPTHS = ("quick", "nuance")
OUTCOMES = (
    "true", "false", "misleading", "unverifiable",  # a verdict went out
    "no_claims",
    "failed",
    "rejected",  # cooldown, already running, nothing said, daily limit, ...
    "budget",  # refused because LLM_DAILY_BUDGET_USD is reached
)

REGISTRY = CollectorRegistry()
_METRICS: dict = {
    "agent_ready": Histogram(
        "debate_agent_ready_seconds",
        "Time from the room's creation to agent_ready",
        buckets=(0.5, 1, 2, 3, 5, 10, 20, 30, 60),
        registry=REGISTRY,
    ),
    "stt_minutes": Counter(
        "debate_agent_stt_minutes", "Minutes of audio sent to speech-to-text", registry=REGISTRY
    ),
    "fact_checks": Counter(
        "debate_agent_fact_checks",
        "Claims checked, and requests that ended without a claim",
        ["depth", "outcome"],
        registry=REGISTRY,
    ),
    "fact_check_seconds": Histogram(
        "debate_agent_fact_check_seconds",
        "Time from the request to a verdict or a failure, without cache hits",
        ["depth"],
        buckets=(2.5, 5, 10, 15, 20, 30, 45, 60, 90),
        registry=REGISTRY,
    ),
    "cache_lookups": Counter(
        "debate_agent_claim_cache_lookups", "Claim cache lookups", ["result"], registry=REGISTRY
    ),
    "llm_tokens": Counter(
        "debate_agent_llm_tokens", "LLM tokens", ["model", "type"], registry=REGISTRY
    ),
    "llm_cost": Counter(
        "debate_agent_llm_cost_usd", "Estimated LLM cost in USD", ["model"], registry=REGISTRY
    ),
    "llm_unpriced": Counter(
        "debate_agent_llm_unpriced_calls",
        "LLM calls without a known price, missing from cost and budget",
        ["model"],
        registry=REGISTRY,
    ),
    "moderation_events": Counter(
        "debate_agent_moderation_events",
        "Moderation violations found",
        ["source", "category", "severity"],
        registry=REGISTRY,
    ),
}
_TOKEN_TYPES = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_creation_input_tokens": "cache_write",
    "cache_read_input_tokens": "cache_read",
    "thought_tokens": "thought",
    "tool_use_prompt_tokens": "tool_use",
}

# Start these at 0, or increase() misses the first event of each.
for _depth in DEPTHS:
    _METRICS["fact_check_seconds"].labels(depth=_depth)
    for _outcome in OUTCOMES:
        _METRICS["fact_checks"].labels(depth=_depth, outcome=_outcome)
for _result in ("hit", "miss"):
    _METRICS["cache_lookups"].labels(result=_result)
for _source, _categories in (("transcript", TEXT_CATEGORIES), ("video", VIDEO_CATEGORIES)):
    for _category in _categories:
        if _category != "none":
            for _severity in ("medium", "severe"):
                _METRICS["moderation_events"].labels(
                    source=_source,
                    category=VIDEO_CATEGORY_MAP.get(_category, _category),
                    severity=_severity,
                )
for _model in MODEL_PRICES:
    _METRICS["llm_cost"].labels(model=_model)
    for _type in ("input", "output", "cache_write", "cache_read"):
        _METRICS["llm_tokens"].labels(model=_model, type=_type)


class _ActiveRooms:
    """Counts rooms heard from lately, so a killed process doesn't count forever."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._seen: "dict[str, float]" = {}
        self._lock = threading.Lock()

    def update(self, room: str, active: bool) -> None:
        with self._lock:
            if active:
                self._seen[room] = self._clock()
            else:
                self._seen.pop(room, None)

    def collect(self):
        with self._lock:
            oldest = self._clock() - ROOM_EXPIRY_SECONDS
            self._seen = {room: seen for room, seen in self._seen.items() if seen > oldest}
            count = len(self._seen)
        yield GaugeMetricFamily("debate_agent_rooms_active", "Rooms the agent is in", value=count)


_rooms = _ActiveRooms()
REGISTRY.register(_rooms)


# ------------------------------------------------------------------ recording


def _emit(name: str, value: float = 1, **labels: str) -> None:
    """Never raises and never waits: metrics must not affect a debate."""
    try:
        port = os.environ.get(RELAY_PORT_VAR)
        if port is None:
            _apply(name, value, labels)
        else:
            packet = json.dumps([name, value, labels]).encode()
            _sender().sendto(packet, ("127.0.0.1", int(port)))
    except Exception as exc:
        logger.warning("metric_dropped", metric=name, error=repr(exc))


_socket: "socket.socket | None" = None


def _sender() -> socket.socket:
    global _socket
    if _socket is None:
        _socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _socket.setblocking(False)
    return _socket


def _apply(name: str, value: float, labels: dict) -> None:
    if name == "room":
        _rooms.update(labels["room"], bool(value))
        return
    metric = _METRICS[name]
    if labels:
        metric = metric.labels(**labels)
    if isinstance(metric, Histogram):
        metric.observe(value)
    else:
        metric.inc(value)


def agent_ready(seconds: float) -> None:
    _emit("agent_ready", seconds)


def fact_check(depth: str, outcome: str, seconds: "float | None" = None) -> None:
    _emit("fact_checks", depth=depth, outcome=outcome)
    if seconds is not None:
        _emit("fact_check_seconds", seconds, depth=depth)


def cache_lookup(hit: bool) -> None:
    _emit("cache_lookups", result="hit" if hit else "miss")


def moderation_event(source: str, category: str, severity: str) -> None:
    _emit("moderation_events", source=source, category=category, severity=severity)


def llm_call(model: str, usage: dict) -> "float | None":
    """Count one API response. Returns its estimated cost, None if unknown."""
    for key, kind in _TOKEN_TYPES.items():
        if usage.get(key):
            _emit("llm_tokens", usage[key], model=model, type=kind)
    cost = estimate_cost_usd(model, usage)
    if cost is None:
        _emit("llm_unpriced", model=model)
    else:
        _emit("llm_cost", cost, model=model)
    return cost


class SttMeter:
    """Adds up audio frames, which last 10 ms each, and reports now and then."""

    def __init__(self) -> None:
        self._seconds = 0.0

    def add(self, seconds: float) -> None:
        self._seconds += seconds
        if self._seconds >= STT_REPORT_SECONDS:
            self.flush()

    def flush(self) -> None:
        if self._seconds:
            _emit("stt_minutes", self._seconds / 60)
        self._seconds = 0.0


async def room_heartbeat(room: str) -> None:
    """Counts the room as active until cancelled."""
    try:
        while True:
            _emit("room", 1, room=room)
            await asyncio.sleep(HEARTBEAT_SECONDS)
    finally:
        _emit("room", 0, room=room)


# -------------------------------------------------------------- main process


def _port_from_env() -> int:
    raw = (os.getenv("METRICS_PORT") or "").strip()
    return int(raw) if raw else DEFAULT_PORT


def _receive(relay: socket.socket) -> None:
    while True:
        try:
            name, value, labels = json.loads(relay.recv(4096))
            _apply(name, value, labels)
        except Exception as exc:
            logger.warning("metric_rejected", error=repr(exc))


def start_server(port: "int | None" = None) -> None:
    """Serve /metrics and take in the debates' measurements. Call it before
    livekit-agents starts its processes, which inherit the relay's address."""
    port = _port_from_env() if port is None else port
    if port == 0:
        return
    try:
        try:
            start_http_server(port, addr="::", registry=REGISTRY)  # IPv4 as well
        except OSError:
            start_http_server(port, registry=REGISTRY)  # no IPv6 here
    except OSError as exc:
        # A second worker on this machine, say. It works, but unmeasured.
        logger.error("metrics_server_failed", port=port, error=repr(exc))
        return
    relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    relay.bind(("127.0.0.1", 0))
    os.environ[RELAY_PORT_VAR] = str(relay.getsockname()[1])
    threading.Thread(target=_receive, args=(relay,), daemon=True, name="metrics-relay").start()
    logger.info("metrics_server_started", port=port)
