"""Live transcript: numbering, publishing, replay, and persistence batching.

LiveKit-free like session.py: the agent passes in an async `send` and feeds STT
events through `run_stt_events`, so all of this is unit-testable with fakes.
Wire shapes: contracts/data-channel.md and contracts/internal.md.
"""

import asyncio
import json
import time

import structlog

logger = structlog.get_logger(__name__)

FLUSH_INTERVAL_SECONDS = 3.0
MAX_SEGMENTS_PER_FLUSH = 200
# LiveKit caps a reliable data packet at about 15 KiB; long replays are split.
MAX_BATCH_BYTES = 12_000
# A gap this large between audio frames means the track paused, not jitter.
AUDIO_GAP_MS = 500

START_KEY_TTL_SECONDS = 24 * 3600
REDIS_TIMEOUT_SECONDS = 2.0


async def elapsed_since_first_join_ms(redis, match_id: str, now: "float | None" = None) -> int:
    """0 on the first join; the time since that join if the agent restarted.

    Without this a restarted agent would number from 1 again and overwrite the
    segments debate-api already stored for the match.
    """
    now = time.time() if now is None else now
    key = f"transcript_start:{match_id}"

    async def read() -> int:
        if await redis.set(key, now, ex=START_KEY_TTL_SECONDS, nx=True):
            return 0
        return max(0, int((now - float(await redis.get(key))) * 1000))

    try:
        return await asyncio.wait_for(read(), REDIS_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("transcript_start_unavailable", error=repr(exc))
        return 0


class AudioClock:
    """Maps STT time (seconds of audio sent) to ms since the agent joined.

    The two drift apart whenever a track stops delivering frames, so the
    offset is re-anchored at every gap.
    """

    def __init__(self, now_ms):
        self._now_ms = now_ms
        self._sent = 0.0
        self._anchors: "list[tuple[float, float]]" = []  # (audio seconds, offset ms)

    def on_frame(self, duration: float) -> None:
        offset = self._now_ms() - (self._sent + duration) * 1000
        if not self._anchors or abs(offset - self._anchors[-1][1]) > AUDIO_GAP_MS:
            self._anchors.append((self._sent, offset))
        self._sent += duration

    def to_ms(self, audio_seconds: float) -> int:
        offset = 0.0
        for position, anchor_offset in self._anchors:
            if position > audio_seconds:
                break
            offset = anchor_offset
        return max(0, int(audio_seconds * 1000 + offset))


class TranscriptFeed:
    """Numbers segments and publishes them from its own task.

    Every on_* method is synchronous and never waits, so a slow data channel
    can't hold up speech-to-text, fact-checking or moderation.
    """

    def __init__(self, send, *, on_final=None, first_seq: int = 1):
        # async send(payload, *, reliable: bool, to: str | None)
        self._send = send
        self._on_final = on_final
        self._next_seq = first_seq
        self._open: "dict[str, int]" = {}  # audio source -> seq of its unfinished segment
        self._finals: "dict[int, dict]" = {}
        self._pending_finals: "list[dict]" = []
        self._pending_interims: "dict[int, dict]" = {}  # latest per seq
        self._pending_syncs: "dict[str, int]" = {}  # identity -> after_seq
        self._wake = asyncio.Event()

    def on_interim(self, source: str, stance: str, text: str, start_ms: int, end_ms: int) -> None:
        seq = self._open.get(source)
        if seq is None:
            seq = self._open[source] = self._take_seq()
        self._pending_interims[seq] = self._segment(seq, stance, text, False, start_ms, end_ms)
        self._wake.set()

    def on_final(self, source: str, stance: str, text: str, start_ms: int, end_ms: int) -> None:
        seq = self._open.pop(source, None)
        if seq is None:
            seq = self._take_seq()
        self._pending_interims.pop(seq, None)
        segment = self._segment(seq, stance, text, True, start_ms, end_ms)
        self._finals[seq] = segment
        self._pending_finals.append(segment)
        if self._on_final is not None:
            self._on_final(segment)
        self._wake.set()

    def on_speech_end(self, source: str) -> None:
        """Speech ended without a final: that seq is abandoned, not reused."""
        self._open.pop(source, None)

    def on_sync(self, identity: str, message: dict) -> None:
        after_seq = message.get("after_seq")
        if not isinstance(after_seq, int) or isinstance(after_seq, bool):
            return
        # One pending reply per client, so repeated requests can't pile up.
        self._pending_syncs[identity] = min(
            after_seq, self._pending_syncs.get(identity, after_seq)
        )
        self._wake.set()

    async def run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._pending_finals or self._pending_interims or self._pending_syncs:
                await self._send_next()

    async def _send_next(self) -> None:
        try:
            if self._pending_finals:
                await self._send(self._pending_finals.pop(0), reliable=True, to=None)
            elif self._pending_interims:
                seq = next(iter(self._pending_interims))
                await self._send(self._pending_interims.pop(seq), reliable=False, to=None)
            else:
                identity, after_seq = self._pending_syncs.popitem()
                for batch in self._batches(after_seq):
                    await self._send(batch, reliable=True, to=identity)
        except Exception as exc:
            # A lost final is recoverable: the client's next sync replays it.
            logger.warning("transcript_publish_failed", error=repr(exc))

    def _batches(self, after_seq: int) -> "list[dict]":
        batches: "list[list[dict]]" = [[]]
        size = 0
        for seq in sorted(s for s in self._finals if s > after_seq):
            item = {k: v for k, v in self._finals[seq].items() if k != "type"}
            item_size = len(json.dumps(item).encode("utf-8")) + 2
            if batches[-1] and size + item_size > MAX_BATCH_BYTES:
                batches.append([])
                size = 0
            batches[-1].append(item)
            size += item_size
        return [{"type": "segment_batch", "segments": b} for b in batches]

    def _take_seq(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    @staticmethod
    def _segment(seq, stance, text, final, start_ms, end_ms) -> dict:
        return {
            "type": "segment",
            "seq": seq,
            "stance": stance,
            "text": text,
            "final": final,
            "start_ms": start_ms,
            "end_ms": max(start_ms, end_ms),
        }


class TranscriptFlusher:
    """Batches finals to debate-api every few seconds and once more on close."""

    def __init__(self, post, *, interval: float = FLUSH_INTERVAL_SECONDS):
        self._post = post  # async (list[dict]) -> bool; retries once itself
        self._interval = interval
        self._buffer: "list[dict]" = []
        self._closing = asyncio.Event()

    def add(self, segment: dict) -> None:
        self._buffer.append(
            {k: segment[k] for k in ("seq", "stance", "text", "start_ms", "end_ms")}
        )

    def close(self) -> None:
        """Ask run() to flush what is left and return."""
        self._closing.set()

    async def run(self) -> None:
        while not self._closing.is_set():
            try:
                await asyncio.wait_for(self._closing.wait(), self._interval)
            except asyncio.TimeoutError:
                pass
            await self.flush()

    async def flush(self) -> None:
        while self._buffer:
            batch = self._buffer[:MAX_SEGMENTS_PER_FLUSH]
            del self._buffer[:MAX_SEGMENTS_PER_FLUSH]
            try:
                await self._post(batch)
            except Exception:
                logger.exception("transcript_flush_failed", segments=len(batch))


def _bounds(alternative) -> "tuple[float, float]":
    # Word times, because livekit-plugins-deepgram 1.6.5 reports the end of the
    # *first* word as the segment's end_time.
    words = getattr(alternative, "words", None)
    if words:
        return words[0].start_time, words[-1].end_time
    return alternative.start_time, alternative.end_time


async def run_stt_events(events, *, source: str, stance: str, feed, clock, handle_final) -> None:
    """Route one speaker's STT events.

    `handle_final(text)` is the fact-check + moderation path. In auto mode it
    lasts as long as a whole fact-check, so it runs on its own in-order queue:
    live captions keep flowing, and that path still sees one final at a time.
    """
    finals: asyncio.Queue = asyncio.Queue()

    async def consume() -> None:
        while (text := await finals.get()) is not None:
            try:
                await handle_final(text)
            except Exception:
                logger.exception("final_segment_failed", stance=stance)

    consumer = asyncio.create_task(consume())
    try:
        async for event in events:
            # livekit's SpeechEventType is a str enum; compared by value to
            # keep this module free of LiveKit imports.
            if event.type == "end_of_speech":
                feed.on_speech_end(source)
                continue
            if event.type not in ("interim_transcript", "final_transcript"):
                continue
            text = event.alternatives[0].text.strip() if event.alternatives else ""
            if not text:
                continue
            start, end = _bounds(event.alternatives[0])
            args = (source, stance, text, clock.to_ms(start), clock.to_ms(end))
            if event.type == "final_transcript":
                feed.on_final(*args)
                finals.put_nowait(text)
            else:
                feed.on_interim(*args)
        finals.put_nowait(None)
        await consumer
    finally:
        consumer.cancel()
