"""Live transcript: seq rules, publishing, sync replay, timing, persistence."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from live_transcript import (
    MAX_BATCH_BYTES,
    AudioClock,
    TranscriptFeed,
    TranscriptFlusher,
    elapsed_since_first_join_ms,
    run_stt_events,
)
from moderation.internal_client import InternalModerationClient
from session import DebateSession
from tests.test_session import build_session, make_provider, seed


class Sent:
    def __init__(self, fail_times=0):
        self.items = []  # (payload, reliable, to)
        self.fail_times = fail_times

    async def __call__(self, payload, *, reliable, to):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("engine closed")
        self.items.append((payload, reliable, to))


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def drain(feed):
    task = asyncio.create_task(feed.run())
    await settle()
    task.cancel()


def event(kind, text="", start=0.0, end=0.0):
    if kind == "end_of_speech":
        return SimpleNamespace(type=kind, alternatives=[])
    words = [
        SimpleNamespace(start_time=start, end_time=start + 0.1),
        SimpleNamespace(start_time=end - 0.1, end_time=end),
    ]
    # end_time deliberately wrong, as livekit-plugins-deepgram 1.6.5 reports it.
    alternative = SimpleNamespace(
        text=text, words=words, start_time=start, end_time=start + 0.1
    )
    return SimpleNamespace(type=kind, alternatives=[alternative])


async def stream(*events):
    for e in events:
        await asyncio.sleep(0)
        yield e


# ------------------------------------------------------------------ numbering


async def test_interim_is_replaced_by_final_with_the_same_seq():
    sent = Sent()
    feed = TranscriptFeed(sent)
    task = asyncio.create_task(feed.run())
    feed.on_interim("a", "pro", "gun", 100, 300)
    await settle()
    feed.on_interim("a", "pro", "gun deaths", 100, 600)
    await settle()
    feed.on_final("a", "pro", "Gun deaths rose.", 100, 900)
    await settle()
    task.cancel()

    assert [(p["seq"], p["final"], reliable, to) for p, reliable, to in sent.items] == [
        (1, False, False, None),
        (1, False, False, None),
        (1, True, True, None),
    ]
    assert sent.items[-1][0] == {
        "type": "segment", "seq": 1, "stance": "pro", "text": "Gun deaths rose.",
        "final": True, "start_ms": 100, "end_ms": 900,
    }


async def test_seq_increases_across_overlapping_speakers():
    finals = []
    feed = TranscriptFeed(Sent(), on_final=finals.append)
    feed.on_interim("a", "pro", "p1", 0, 1)
    feed.on_interim("b", "con", "c1", 0, 1)
    feed.on_final("b", "con", "c1.", 0, 1)  # finishes first, started second
    feed.on_final("a", "pro", "p1.", 0, 1)
    feed.on_final("a", "pro", "p2.", 1, 2)  # no interim came first
    assert [(f["seq"], f["stance"]) for f in finals] == [(2, "con"), (1, "pro"), (3, "pro")]


async def test_abandoned_interim_seq_is_never_reused():
    finals = []
    feed = TranscriptFeed(Sent(), on_final=finals.append)
    feed.on_interim("a", "pro", "uh", 0, 1)
    feed.on_speech_end("a")
    feed.on_final("a", "pro", "Real words.", 5, 6)
    assert [f["seq"] for f in finals] == [2]


async def test_late_interims_are_not_sent_after_the_final():
    sent = Sent()
    feed = TranscriptFeed(sent)
    feed.on_interim("a", "pro", "half", 0, 1)  # still queued when the final lands
    feed.on_final("a", "pro", "Half a line.", 0, 2)
    await drain(feed)
    assert [p["final"] for p, _, _ in sent.items] == [True]


# ----------------------------------------------------------------------- sync


async def test_sync_replays_only_later_finals_in_order_to_the_requester():
    sent = Sent()
    feed = TranscriptFeed(sent)
    feed.on_interim("a", "pro", "one", 0, 1)
    feed.on_final("b", "con", "Two.", 0, 1)
    feed.on_final("a", "pro", "One.", 0, 1)
    feed.on_final("a", "pro", "Three.", 1, 2)
    feed.on_interim("b", "con", "four, unfinished", 1, 2)
    await drain(feed)
    sent.items.clear()

    feed.on_sync("uid-pro", {"type": "transcript_sync", "after_seq": 1})
    await drain(feed)
    [(reply, reliable, to)] = sent.items
    assert (reliable, to) == (True, "uid-pro")
    assert reply["type"] == "segment_batch"
    assert reply["segments"] == [
        {"seq": 2, "stance": "con", "text": "Two.", "final": True, "start_ms": 0, "end_ms": 1},
        {"seq": 3, "stance": "pro", "text": "Three.", "final": True, "start_ms": 1, "end_ms": 2},
    ]


async def test_sync_with_nothing_new_gets_an_empty_batch():
    sent = Sent()
    feed = TranscriptFeed(sent)
    feed.on_sync("u", {"after_seq": 0})
    await drain(feed)
    assert sent.items == [({"type": "segment_batch", "segments": []}, True, "u")]


async def test_long_sync_is_split_to_fit_data_packets():
    sent = Sent()
    feed = TranscriptFeed(sent)
    for i in range(300):
        feed.on_final("a", "pro", f"línea {i} " + "x" * 100, i, i + 1)
    await drain(feed)
    task = asyncio.create_task(feed.run())
    while len([s for s in sent.items if s[1]]) < 300:
        await asyncio.sleep(0)
    sent.items.clear()
    feed.on_sync("u", {"after_seq": 0})
    await settle()
    task.cancel()
    batches = [p for p, _, _ in sent.items]
    assert len(batches) > 1
    assert all(len(json.dumps(b).encode()) < MAX_BATCH_BYTES + 200 for b in batches)
    assert [s["seq"] for b in batches for s in b["segments"]] == list(range(1, 301))


@pytest.mark.parametrize("after_seq", [None, "3", 1.5, True])
async def test_malformed_sync_ignored(after_seq):
    sent = Sent()
    feed = TranscriptFeed(sent)
    feed.on_sync("u", {"after_seq": after_seq})
    await drain(feed)
    assert sent.items == []


async def test_repeated_syncs_collapse_to_one_reply():
    sent = Sent()
    feed = TranscriptFeed(sent)
    feed.on_final("a", "pro", "One.", 0, 1)
    for after_seq in (5, 0, 3):
        feed.on_sync("u", {"after_seq": after_seq})
    await drain(feed)
    replies = [p for p, _, to in sent.items if to == "u"]
    assert len(replies) == 1 and [s["seq"] for s in replies[0]["segments"]] == [1]


async def test_publish_failure_does_not_stop_the_feed():
    sent = Sent(fail_times=1)
    feed = TranscriptFeed(sent)
    feed.on_final("a", "pro", "Lost live.", 0, 1)
    feed.on_final("a", "pro", "Delivered.", 1, 2)
    feed.on_sync("u", {"after_seq": 0})
    await drain(feed)
    assert [p["text"] for p, _, _ in sent.items if p["type"] == "segment"] == ["Delivered."]
    assert [s["seq"] for s in sent.items[-1][0]["segments"]] == [1, 2]  # recoverable


# ---------------------------------------------------------------- STT routing


def make_clock():
    clock = AudioClock(lambda: 0.0)
    clock.on_frame(0.0)
    return clock


async def test_transcript_flows_while_fact_checking_is_blocked():
    sent, handled, release = Sent(), [], asyncio.Event()

    async def slow_fact_check(text):
        handled.append(text)
        await release.wait()

    feed = TranscriptFeed(sent)
    sender = asyncio.create_task(feed.run())
    events = stream(
        event("final_transcript", "First.", 0.0, 1.0),
        event("interim_transcript", "sec", 1.0, 1.5),
        event("final_transcript", "Second.", 1.0, 2.5),
    )
    routing = asyncio.create_task(
        run_stt_events(
            events, source="a", stance="pro", feed=feed, clock=make_clock(),
            handle_final=slow_fact_check,
        )
    )
    await settle()
    assert [p["text"] for p, _, _ in sent.items] == ["First.", "sec", "Second."]
    assert handled == ["First."]  # the fact-check path still sees one at a time

    release.set()
    await routing
    sender.cancel()
    assert handled == ["First.", "Second."]


async def test_blocked_data_channel_does_not_delay_fact_checking():
    async def stuck_send(payload, *, reliable, to):
        await asyncio.Event().wait()

    handled = []

    async def handle_final(text):
        handled.append(text)

    feed = TranscriptFeed(stuck_send)
    sender = asyncio.create_task(feed.run())
    await asyncio.wait_for(
        run_stt_events(
            stream(
                event("final_transcript", "One.", 0, 1),
                event("interim_transcript", "tw", 1, 1.2),
                event("final_transcript", "Two.", 1, 2),
            ),
            source="a", stance="pro", feed=feed, clock=make_clock(), handle_final=handle_final,
        ),
        1,
    )
    sender.cancel()
    assert handled == ["One.", "Two."]


async def test_only_nonempty_finals_reach_fact_checking_and_times_use_last_word():
    handled, finals = [], []

    async def handle_final(text):
        handled.append(text)

    feed = TranscriptFeed(Sent(), on_final=finals.append)
    await run_stt_events(
        stream(
            event("start_of_speech", "x", 0, 1),
            event("interim_transcript", "um", 0, 1),
            event("final_transcript", "  ", 0, 1),
            event("end_of_speech"),
            event("final_transcript", "Real.", 2.0, 4.5),
        ),
        source="a", stance="pro", feed=feed, clock=make_clock(), handle_final=handle_final,
    )
    assert handled == ["Real."]
    assert [(f["seq"], f["start_ms"], f["end_ms"]) for f in finals] == [(2, 2000, 4500)]


async def test_failing_fact_check_does_not_end_transcription():
    finals = []

    async def handle_final(text):
        raise RuntimeError("boom")

    feed = TranscriptFeed(Sent(), on_final=finals.append)
    await run_stt_events(
        stream(event("final_transcript", "A.", 0, 1), event("final_transcript", "B.", 1, 2)),
        source="a", stance="pro", feed=feed, clock=make_clock(), handle_final=handle_final,
    )
    assert [f["text"] for f in finals] == ["A.", "B."]


# --------------------------------------------------------------------- timing


def test_audio_clock_offsets_and_reanchors_after_a_gap():
    now = 5000.0
    clock = AudioClock(lambda: now)
    for _ in range(100):  # one second of audio, first frame ending at 5010ms
        now += 10
        clock.on_frame(0.01)
    assert clock.to_ms(0.5) == 5500
    now += 30_000  # muted: no frames
    for _ in range(100):
        now += 10
        clock.on_frame(0.01)
    assert clock.to_ms(0.5) == 5500  # earlier audio keeps its mapping
    assert clock.to_ms(1.5) == 36500


async def test_restarted_agent_continues_time_and_seq():
    class Redis:
        store = {}

        async def set(self, key, value, ex=None, nx=False):
            if nx and key in self.store:
                return None
            self.store[key] = str(value)
            return True

        async def get(self, key):
            return self.store[key]

    redis = Redis()
    assert await elapsed_since_first_join_ms(redis, "m", now=1000.0) == 0
    assert await elapsed_since_first_join_ms(redis, "m", now=1060.0) == 60_000

    class Down:
        async def set(self, *a, **k):
            raise ConnectionError

    assert await elapsed_since_first_join_ms(Down(), "m") == 0


# ---------------------------------------------------------------- persistence


def final(seq):
    return {
        "type": "segment", "seq": seq, "stance": "pro", "text": f"t{seq}",
        "final": True, "start_ms": seq, "end_ms": seq + 1,
    }


async def test_flusher_batches_on_interval_and_on_close():
    posted = []

    async def post(segments):
        posted.append([s["seq"] for s in segments])
        return True

    flusher = TranscriptFlusher(post, interval=0.01)
    task = asyncio.create_task(flusher.run())
    flusher.add(final(1))
    flusher.add(final(2))
    await asyncio.sleep(0.05)
    assert posted == [[1, 2]]  # one batch, and nothing posted while idle

    flusher._interval = 60
    await asyncio.sleep(0.02)
    flusher.add(final(3))
    flusher.close()
    await asyncio.wait_for(task, 1)
    assert posted == [[1, 2], [3]]


class Http:
    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(status_code=item)


async def test_transcript_post_shape_and_retry_resends_the_same_batch():
    http = Http(ConnectionError(), 204)
    client = InternalModerationClient("http://api.test/", "k", http=http)
    flusher = TranscriptFlusher(lambda s: client.post_transcript("m1", s))
    flusher.add(final(1))
    await flusher.flush()
    assert http.calls[0] == http.calls[1]
    assert http.calls[0] == (
        "http://api.test/internal/matches/m1/transcript",
        {"segments": [{"seq": 1, "stance": "pro", "text": "t1", "start_ms": 1, "end_ms": 2}]},
        {"X-Internal-Key": "k"},
    )


async def test_flush_failure_never_breaks_the_session():
    http = Http(500, ConnectionError(), 204)  # first batch dropped, next one lands
    client = InternalModerationClient("http://api.test", "k", http=http)
    flusher = TranscriptFlusher(lambda s: client.post_transcript("m1", s), interval=0.01)
    sent, handled = Sent(), []

    async def handle_final(text):
        handled.append(text)

    feed = TranscriptFeed(sent, on_final=flusher.add)
    sender = asyncio.create_task(feed.run())
    flushing = asyncio.create_task(flusher.run())

    async def events():
        yield event("final_transcript", "One.", 0, 1)
        while len(http.calls) < 2:
            await asyncio.sleep(0.005)
        yield event("final_transcript", "Two.", 1, 2)

    await run_stt_events(
        events(), source="a", stance="pro", feed=feed, clock=make_clock(),
        handle_final=handle_final,
    )
    await settle()
    flusher.close()
    await asyncio.wait_for(flushing, 1)
    sender.cancel()

    assert handled == ["One.", "Two."]
    assert [p["text"] for p, _, _ in sent.items] == ["One.", "Two."]
    assert [s["seq"] for s in http.calls[-1][1]["segments"]] == [2]


async def test_flusher_survives_a_raising_post():
    async def post(segments):
        raise RuntimeError("unexpected")

    flusher = TranscriptFlusher(post)
    flusher.add(final(1))
    await flusher.flush()


# ------------------------------------------------------------ verdict records


async def test_every_published_verdict_is_recorded(meta, fake_redis, clock):
    published, records = [], []
    session: DebateSession = build_session(
        meta, fake_redis, clock, published, make_provider(claims=("A", "B"))
    )
    session._on_verdict = records.append
    seed(session, "con", "con talk", clock.now - 1)

    await session.handle_fact_check_request("uid-pro", "pro")
    clock.advance(11)
    await session.handle_fact_check_request("uid-pro", "pro")  # both now cached

    verdicts = [m for m in published if m["type"] == "verdict"]
    assert len(verdicts) == len(records) == 4
    assert len({r["id"] for r in records}) == 4
    assert {r["requested_by"] for r in records} == {"uid-pro"}
    assert [(r["usage"], r["estimated_cost_usd"]) for r in records] == [
        ({}, None), ({}, None), (None, 0.0), (None, 0.0),
    ]
    for message, record in zip(verdicts, records):
        assert {k: record[k] for k in message if k not in ("type", "match_id")} == {
            k: v for k, v in message.items() if k not in ("type", "match_id")
        }


async def test_auto_verdicts_have_no_requester(meta, fake_redis, clock):
    published, records = [], []
    session = build_session(meta, fake_redis, clock, published, make_provider(), mode="auto")
    session._on_verdict = records.append
    await session.on_final_segment("con", "auto talk")
    assert [(r["mode"], r["requested_by"]) for r in records] == [("auto", None)]
