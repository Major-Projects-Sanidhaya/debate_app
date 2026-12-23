"""debate-agent: LiveKit Agents worker that fact-checks live debates.

Joins every new room as hidden participant "fc-agent" (debate-mobile filters
this identity out of the UI), transcribes both debaters with Deepgram, and
publishes verdicts on the "fact_check" data topic and the live transcript on
"transcript". Run: python agent.py dev
"""

import asyncio
import json
import os
import time

from dotenv import load_dotenv

load_dotenv()

import redis.asyncio as aioredis
import structlog
from livekit import rtc
from livekit.agents import (
    AutoSubscribe,
    JobContext,
    JobRequest,
    WorkerOptions,
    WorkerPermissions,
    cli,
)
from livekit.plugins import deepgram

import metrics
from config import (
    DRAIN_TIMEOUT_SECONDS,
    IO_DRAIN_TIMEOUT_SECONDS,
    AgentConfig,
)
from error_reporting import init_sentry, tag_match
from live_transcript import (
    AudioClock,
    TranscriptFeed,
    TranscriptFlusher,
    elapsed_since_first_join_ms,
    run_stt_events,
)
from logging_config import configure_logging
from moderation.config import ModerationConfig
from moderation.frames import frame_to_jpeg
from moderation.internal_client import InternalModerationClient
from moderation.moderator import Moderator
from nuance_limit import NuanceDailyLimit, nuance_daily_limit_from_env
from pipeline.cache import ClaimCache
from pipeline.models import parse_room_metadata
from pipeline.pricing import MODEL_PRICES
from pipeline.providers import get_provider
from pipeline.usage import set_usage_listener
from session import DebateSession, stance_of
from spend import DailySpend, SpendCollector, budget_from_env
from transcript import RollingTranscript, TranscriptMirror

# livekit-agents owns the stdlib root logger (JSON in `start` mode); adding our
# own handler would print every library record a second time. Our structlog
# logs go straight to stdout as JSON either way.
configure_logging(configure_stdlib=False)
logger = structlog.get_logger("debate-agent")

# At import, because every debate's process imports this module again.
init_sentry(
    (os.getenv("SENTRY_DSN") or "").strip(),
    service="debate-agent",
    environment=(os.getenv("ENV") or "development").strip(),
    release=(os.getenv("SENTRY_RELEASE") or os.getenv("RAILWAY_GIT_COMMIT_SHA") or "").strip(),
)

AGENT_IDENTITY = "fc-agent"
DATA_TOPIC = "fact_check"
TRANSCRIPT_TOPIC = "transcript"
STT_SAMPLE_RATE = 16000
REDIS_URL = os.getenv("REDIS_URL") or "redis://localhost:6379/0"


async def request_fnc(req: JobRequest) -> None:
    # Identity is contractual: debate-mobile hides this participant by identity.
    await req.accept(identity=AGENT_IDENTITY, name="Fact Checker")


async def entrypoint(ctx: JobContext) -> None:
    mod_config = ModerationConfig.from_env()
    # Video moderation needs the video tracks; otherwise stay audio-only.
    await ctx.connect(
        auto_subscribe=AutoSubscribe.SUBSCRIBE_ALL
        if mod_config.video_enabled
        else AutoSubscribe.AUDIO_ONLY
    )

    joined_at = time.monotonic()

    meta = parse_room_metadata(ctx.room.metadata, room_name=ctx.room.name)
    structlog.contextvars.bind_contextvars(room=ctx.room.name, match_id=meta.match_id)
    tag_match(meta.match_id)
    logger.info(
        "joined_room",
        topic=meta.topic,
        fact_check_mode=meta.fact_check_mode,
        user_pro=meta.user_pro,
        user_con=meta.user_con,
    )

    # Long-lived loops, the per-track ones included: they never finish on their
    # own, so shutdown cancels them outright.
    stream_tasks: "list[asyncio.Task]" = []
    stream_tasks.append(asyncio.create_task(metrics.room_heartbeat(ctx.room.name)))

    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
    provider = get_provider()  # LLM_PROVIDER env: anthropic (default) | gemini | grok
    logger.info(
        "llm_provider_selected",
        provider=provider.name,
        extraction_model=provider.extraction_model,
        verification_model=provider.verification_model,
    )

    async def publish(payload: dict) -> None:
        await ctx.room.local_participant.publish_data(
            json.dumps(payload).encode("utf-8"), reliable=True, topic=DATA_TOPIC
        )

    async def send_transcript(payload: dict, *, reliable: bool, to: "str | None") -> None:
        await ctx.room.local_participant.publish_data(
            json.dumps(payload).encode("utf-8"),
            reliable=reliable,
            topic=TRANSCRIPT_TOPIC,
            destination_identities=[to] if to else [],
        )

    # Deliveries that finish on their own (moderation and verdict POSTs,
    # data-channel publishes, the transcript flusher once closed): these get a
    # bounded window to land before the clients close under them.
    io_tasks: "set[asyncio.Task]" = set()

    def spawn_io(coro) -> None:
        task = asyncio.create_task(coro)
        io_tasks.add(task)
        task.add_done_callback(io_tasks.discard)

    budget = budget_from_env()
    spend = DailySpend(redis_client, budget)

    def on_llm_usage(model: str, usage: dict) -> None:
        cost = metrics.llm_call(model, usage)
        if cost:
            spawn_io(spend.add(cost))

    set_usage_listener(on_llm_usage)
    if budget is not None:
        for model in {provider.extraction_model, provider.verification_model} - set(MODEL_PRICES):
            logger.warning(
                "llm_budget_blind",
                model=model,
                hint="no price in pipeline/pricing.py, so its cost never counts to the budget",
            )

    internal_client = InternalModerationClient(
        mod_config.internal_api_url, mod_config.internal_api_key
    )

    transcript = RollingTranscript()
    session = DebateSession(
        meta,
        provider=provider,
        cache=ClaimCache(redis_client),
        transcript=transcript,
        mirror=TranscriptMirror(redis_client, meta.match_id),
        publish=publish,
        nuance_limit=NuanceDailyLimit(redis_client, nuance_daily_limit_from_env()),
        spend=spend,
        on_verdict=lambda record: spawn_io(
            internal_client.post_fact_check(meta.match_id, record)
        ),
    )

    moderator = Moderator(
        match_id=meta.match_id,
        provider=provider,
        internal_client=internal_client,
        transcript=transcript,
        config=mod_config,
    )
    logger.info(
        "moderation_configured",
        video_enabled=mod_config.video_enabled,
        video_sample_interval=mod_config.video_sample_interval,
        test_phrase_set=bool(mod_config.test_phrase),
        internal_api_url=mod_config.internal_api_url,
    )
    if mod_config.test_phrase:
        logger.warning("moderation_test_phrase_active", hint="unset MODERATION_TEST_PHRASE in production")

    # Constructing the STT validates DEEPGRAM_API_KEY; streams start per track.
    # no_delay keeps smart_format from holding results back.
    stt_impl = deepgram.STT(
        sample_rate=STT_SAMPLE_RATE,
        interim_results=True,
        punctuate=True,
        smart_format=True,
        no_delay=True,
    )

    base_ms = await elapsed_since_first_join_ms(redis_client, meta.match_id)

    def now_ms() -> float:
        return base_ms + (time.monotonic() - joined_at) * 1000

    flusher = TranscriptFlusher(
        lambda segments: internal_client.post_transcript(meta.match_id, segments)
    )
    # After a restart, skip well past every seq the first run can have used
    # (it would need ten segments a second to get this far).
    feed = TranscriptFeed(
        send_transcript, on_final=flusher.add, first_seq=1 + base_ms // 100
    )

    transcribing_sids: "set[str]" = set()
    moderating_sids: "set[str]" = set()

    stream_tasks.append(asyncio.create_task(feed.run()))
    spawn_io(flusher.run())

    async def transcribe_track(track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        stance = stance_of(participant.identity, participant.name, meta)
        if stance is None:
            logger.warning(
                "unattributable_participant",
                identity=participant.identity,
                name=participant.name,
            )
            return
        logger.info("transcribing_track", identity=participant.identity, stance=stance)
        stt_stream = stt_impl.stream()
        audio = rtc.AudioStream(track, sample_rate=STT_SAMPLE_RATE, num_channels=1)
        clock = AudioClock(now_ms)
        meter = metrics.SttMeter()

        async def pump() -> None:
            async for frame_event in audio:
                clock.on_frame(frame_event.frame.duration)
                meter.add(frame_event.frame.duration)
                stt_stream.push_frame(frame_event.frame)
            stt_stream.end_input()

        async def handle_final(text: str) -> None:
            logger.info("final_segment", stance=stance, chars=len(text))
            await session.on_final_segment(stance, text)
            # Fire-and-forget: moderation never delays fact-checking.
            spawn_io(moderator.on_final_segment(stance, text))

        pump_task = asyncio.create_task(pump())
        try:
            await run_stt_events(
                stt_stream,
                source=track.sid,
                stance=stance,
                feed=feed,
                clock=clock,
                handle_final=handle_final,
            )
        finally:
            pump_task.cancel()
            meter.flush()
            await stt_stream.aclose()
            await audio.aclose()

    async def moderate_video_track(track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        """Sample one frame per VIDEO_SAMPLE_INTERVAL and screen it in memory.
        Frames are never written to disk, Redis, or logs."""
        stance = stance_of(participant.identity, participant.name, meta)
        if stance is None:
            return
        logger.info("moderating_video", identity=participant.identity, stance=stance)
        video = rtc.VideoStream(track)
        try:
            async for frame_event in video:
                if not moderator.should_sample_video(stance):
                    continue
                try:
                    jpeg = frame_to_jpeg(frame_event.frame)
                except Exception:
                    logger.warning("frame_encode_failed", stance=stance)
                    continue
                await moderator.on_video_frame(stance, jpeg)
                del jpeg  # bytes live only for the classification call
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("video_moderation_failed", stance=stance)
        finally:
            await video.aclose()

    def start_transcriber(track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        if track.sid in transcribing_sids or participant.identity == AGENT_IDENTITY:
            return
        transcribing_sids.add(track.sid)
        stream_tasks.append(asyncio.create_task(transcribe_track(track, participant)))

    def start_video_moderation(track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        if not mod_config.video_enabled:
            return
        if track.sid in moderating_sids or participant.identity == AGENT_IDENTITY:
            return
        moderating_sids.add(track.sid)
        stream_tasks.append(asyncio.create_task(moderate_video_track(track, participant)))

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(track, publication, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            start_transcriber(track, participant)
        elif track.kind == rtc.TrackKind.KIND_VIDEO:
            start_video_moderation(track, participant)

    @ctx.room.on("participant_connected")
    def on_participant_connected(participant: rtc.RemoteParticipant) -> None:
        # Data messages are not replayed to late joiners, and debaters connect
        # after we do (the room exists before match_found is sent) — so
        # re-announce readiness on every join. Clients treat it idempotently.
        spawn_io(publish({"type": "agent_ready"}))

    @ctx.room.on("data_received")
    def on_data_received(packet: rtc.DataPacket) -> None:
        if packet.topic not in (DATA_TOPIC, TRANSCRIPT_TOPIC) or packet.participant is None:
            return
        try:
            message = json.loads(packet.data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(message, dict):
            return
        if packet.topic == TRANSCRIPT_TOPIC:
            if message.get("type") == "transcript_sync":
                feed.on_sync(packet.participant.identity, message)
        elif message.get("type") == "fact_check_request":
            logger.info(
                "fact_check_request",
                requester=packet.participant.identity,
                depth=message.get("depth"),
            )
            spawn_io(
                session.handle_fact_check_request(
                    packet.participant.identity, packet.participant.name, message
                )
            )

    # Tracks published before we connected don't re-fire track_subscribed.
    for participant in ctx.room.remote_participants.values():
        for publication in participant.track_publications.values():
            track = publication.track
            if track is None:
                continue
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                start_transcriber(track, participant)
            elif track.kind == rtc.TrackKind.KIND_VIDEO:
                start_video_moderation(track, participant)

    async def cleanup() -> None:
        """Job shutdown (SIGTERM drain, room close, or a normal end).

        Order matters: the per-track loops are cancelled first because they
        never finish on their own, then the last transcript flush, in-flight
        internal POSTs and data-channel publishes get a bounded window to land — otherwise
        closing the HTTP client would cancel a severe moderation event that
        debate-api needs in order to terminate the match.
        """
        for task in stream_tasks:
            task.cancel()

        flusher.close()

        # Re-read io_tasks each round: a fact-check that finishes while
        # draining spawns the POST that stores its verdict.
        deadline = time.monotonic() + IO_DRAIN_TIMEOUT_SECONDS
        while io_tasks and (remaining := deadline - time.monotonic()) > 0:
            await asyncio.wait(set(io_tasks), timeout=remaining)
        if io_tasks:
            logger.warning(
                "shutdown_io_drain_incomplete",
                pending=len(io_tasks),
                timeout_s=IO_DRAIN_TIMEOUT_SECONDS,
            )
            for task in io_tasks:
                task.cancel()

        await asyncio.gather(*stream_tasks, *io_tasks, return_exceptions=True)
        await internal_client.aclose()
        await redis_client.aclose()
        await provider.aclose()
        logger.info("job_shutdown_complete")

    ctx.add_shutdown_callback(cleanup)

    # STT is constructed and track handlers are live: announce readiness.
    await publish({"type": "agent_ready"})
    waited = time.time() - (ctx.job.room.creation_time_ms / 1000 or ctx.job.room.creation_time)
    logger.info("agent_ready", seconds_since_room_created=round(waited, 2))
    if base_ms == 0:  # not after a restart, when the room is old
        metrics.agent_ready(max(0.0, waited))


if __name__ == "__main__":
    # Fatal before the worker registers: never run production against dev
    # credentials or without the keys the selected provider needs.
    _config = AgentConfig.from_env()
    _config.enforce_production_guards()
    logger.info(
        "worker_starting",
        env=_config.env,
        livekit_url=_config.livekit_url,
        llm_provider=_config.llm_provider,
    )

    metrics.start_server()
    metrics.REGISTRY.register(SpendCollector(REDIS_URL, budget_from_env()))

    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            request_fnc=request_fnc,
            # Hidden listener: subscribes and speaks on the data channel only.
            permissions=WorkerPermissions(
                can_publish=False,
                can_subscribe=True,
                can_publish_data=True,
                hidden=True,
            ),
            # On SIGTERM the worker stops accepting jobs and lets in-room
            # debates finish. The library default is 3600s, which would hold a
            # deploy for an hour.
            drain_timeout=DRAIN_TIMEOUT_SECONDS,
        )
    )
