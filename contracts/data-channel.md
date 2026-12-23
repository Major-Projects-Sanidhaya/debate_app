# Data channel (clients ↔ debate-agent)

LiveKit data packets, each one a UTF-8 JSON object, on two topics:

- [`fact_check`](#topic-fact_check): verdicts, always sent reliable and to the whole room
- [`transcript`](#topic-transcript): live captions of both speakers

The agent is a hidden participant: its packets reach clients with **no sender**. Filter
on topic and message shape, not on participant. Ignore unknown `type`s, on both sides.

# Topic `fact_check`

## Client → agent

```json
{"type": "fact_check_request", "depth": "nuance", "claim": "<claim from an earlier verdict>"}
```

- `depth`, optional: `"quick"` (default) or `"nuance"`, a slower check that explains its
  verdict. Any other value is rejected.
- `claim`, optional, used only with `"nuance"`: the `claim` of a `verdict` this agent sent
  in this debate, character for character. Any verdict's claim will do, whoever spoke it
  and whoever asked. The agent rejects any other text.

Without `claim`, it checks what the requester's **opponent** said in the last 30 seconds.
Available in both modes.

## Agent → room

### `agent_ready`

```json
{"type": "agent_ready"}
```

Sent when the agent is ready and again whenever a participant connects, because data
packets are not replayed to late joiners. Expect duplicates.

### `fact_check_status`

```json
{"type": "fact_check_status", "request_id": "<uuid>", "status": "checking", "target_stance": "con", "depth": "quick"}
```

On-demand only. `checking` is the only status; `target_stance` is the speaker being
checked.

### `verdict`

```json
{
  "type": "verdict",
  "request_id": "<uuid>",
  "match_id": "<uuid>",
  "claim": "<string>",
  "verdict": "true",
  "confidence": "high",
  "summary": "<string>",
  "sources": [{"title": "<string>", "url": "<string>"}],
  "speaker_stance": "con",
  "mode": "on_demand",
  "ts": 1767225600,
  "depth": "nuance",
  "explanation": "<string>",
  "key_points": ["<string>", "<string>"]
}
```

- `verdict`: `"true"` | `"false"` | `"misleading"` | `"unverifiable"` (strings, not
  booleans)
- `confidence`: `"high"` | `"medium"` | `"low"`
- `sources`: 0 to 3 entries, or 0 to 6 for nuance. With the Gemini provider the URLs are Google redirects.
- `speaker_stance`: who made the claim
- `mode`: what triggered this check, not the room's mode
- `ts`: Unix seconds, integer
- `depth`: `"quick"` | `"nuance"`
- `explanation`: nuance only, absent on quick. 3 to 6 sentences, starting with the
  strongest fair reading of the claim. The count is asked of the model, not enforced.
- `key_points`: nuance only, absent on quick. 2 to 5 short strings: what is right, what is
  missing, what the best counter-evidence says.

A verdict served from the claim cache looks the same, with a fresh `request_id` and `ts`.

### `fact_check_error`

```json
{"type": "fact_check_error", "request_id": "<uuid>", "message": "<string to show the user>", "depth": "quick"}
```

On-demand only. The text is display copy, not a code: do not match on it. `depth` is the
depth that was asked for.

**Compatibility:** `depth` is on every status, verdict and error. Treat a missing or unknown
one as `"quick"`: agents from before nuance don't send it.

## Sequences

- **On-demand, accepted:** `fact_check_status`, then one `verdict` or
  `fact_check_error` per extracted claim (at most 2), all with the same `request_id`.
  If nothing checkable is found, or extraction fails, a single `fact_check_error`.
- **Nuance, accepted:** `fact_check_status`, then exactly one `verdict` or
  `fact_check_error`. Without `claim`, only the first extracted claim is checked.
- **On-demand, rejected:** a single `fact_check_error` with no status before it. Causes:
  the sender is not a debater, the 10 second cooldown, a check already running in the
  room, or no opponent speech in the last 30 seconds. For nuance also: a `claim` the agent
  did not issue, or the daily limit.
- Messages go to the whole room and a quick and a nuance check can overlap, so tell them
  apart by `depth` and `request_id`.
- **Auto** (rooms whose resolved mode is `auto`): only `verdict` messages, with
  `mode: "auto"`. Failures are logged, never sent.

## Limits the agent enforces

Quick checks:

- 10 seconds between accepted requests per user. A rejected request does not start the
  cooldown.
- One check in flight per room, on-demand and auto combined.
- Auto checks look at the speaker's last 20 seconds, at most once per 20 seconds per
  speaker, and are dropped rather than queued.

Nuance checks, counted apart from quick ones, so neither blocks the other:

- 30 seconds between accepted requests per user
- One in flight per room
- `NUANCE_DAILY_LIMIT` answers per user per UTC day across all rooms (default 10). Answers
  from the cache count; failed checks don't.
- 60 seconds for the verification, retries included. Finding the claim, when none is given,
  comes on top.

## Client timeouts

debate-mobile gives up after 10s without `agent_ready`, 15s without any reply to a
request, and 60s (nuance: 75s) without a result after `fact_check_status`. debate-web-demo
re-enables its quick button after 20s and its nuance buttons after 75s.

# Topic `transcript`

## Agent → room: `segment`

```json
{
  "type": "segment",
  "seq": 12,
  "stance": "pro",
  "text": "Gun deaths reached 48,000 in 2022.",
  "final": true,
  "start_ms": 61240,
  "end_ms": 64900
}
```

- `seq`: integer from 1, increasing per match across both speakers, given out when a
  segment starts. It is the display order.
- `final`: `false` is an interim guess and is sent **lossy**; `true` is the finished text
  and is sent **reliable**. Interims carry the `seq` of the final that replaces them.
- `start_ms`, `end_ms`: integer milliseconds since the agent joined the room.

What clients must handle:

- **Finals can arrive out of `seq` order** when speakers overlap, so insert by `seq`.
- **Interims can arrive late or out of order.** Ignore one whose `seq` already has a
  final, whose `end_ms` is lower than the interim already shown, or whose speaker already
  has a higher `seq`.
- **Some interims never get a final**, so `seq` can have permanent gaps. Drop a speaker's
  interim when a higher `seq` arrives from the same speaker.

## Client → agent: `transcript_sync`

```json
{"type": "transcript_sync", "after_seq": 11}
```

Sent on every connect and reconnect. `after_seq` is an integer: the last `seq` before the
first gap in the client's finals (0 if it has none), not the highest one it has seen.

## Agent → requester: `segment_batch`

```json
{
  "type": "segment_batch",
  "segments": [
    {"seq": 12, "stance": "pro", "text": "...", "final": true, "start_ms": 61240, "end_ms": 64900}
  ]
}
```

- Every final with `seq` above `after_seq`, in order. Never interims. Items are `segment`s
  without `type`.
- Sent reliable, and only to the client that asked.
- Every valid sync is answered, with an empty `segments` if nothing was missed. A long
  replay is split over several batches of about 12 KB, to fit a data packet.
- A sync sent right after connecting can be lost, so clients repeat it every 2s until a
  batch arrives, up to 5 times.
- Replays can repeat segments the client has: match on `seq`.
