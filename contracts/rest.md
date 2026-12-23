# REST API (clients → debate-api)

JSON over HTTP. Mobile takes the base URL from `EXPO_PUBLIC_API_URL`.

## Conventions

- **Auth:** `Authorization: Bearer <jwt>` on every endpoint marked *authed*. The JWT
  is HS256 with `sub` (user id), `iat`, and `exp` (30 days). No refresh endpoint: call
  `POST /auth/device` again.
- **Errors:** `{"detail": "<string>"}`. The exception is 422 (request validation),
  where `detail` is FastAPI's list of error objects.
- **Every authed endpoint can return**
  - 401: `missing bearer token`, `invalid or expired token`, `unknown user`
  - 403: `account_suspended` (the user is banned). Clients match this exact string.
- 204 responses have no body.
- `X-Request-ID` is echoed back if sent, otherwise generated.

## `POST /auth/device`

```json
{"device_id": "<string, 1-255 chars>", "over_18": true}
```

→ `201 {"token": "<jwt>", "user_id": "<uuid>"}`

Idempotent per `device_id`: the same device always gets the same `user_id`, with a
fresh token and still a 201. Clients send a UUID, but the server does not require one.

- 403 `must be over 18` when `over_18` is false
- 403 `account_suspended` when the device's user is banned

## `GET /topics` (authed)

→ `200 [{"id": 1, "title": "Gun control"}, ...]`

Active topics only, ordered by `id`. `id` is an integer.

## `POST /matches/{match_id}/end` (authed)

No body. → 204. Either participant may call it; repeat calls are no-ops. It records
the end time only: it does not close the LiveKit room or notify the peer.

- 404 `match not found`
- 403 `not a participant of this match`

## `POST /matches/{match_id}/report` (authed)

```json
{"reason": "harassment", "details": "<string, <=500 chars, optional or null>"}
```

`reason`: `harassment` | `hate_speech` | `sexual_content` | `violence_threat` |
`underage` | `spam_other`

→ 204. Reports the other participant. One report is stored per (reporter, match);
repeats return 204 and keep the first. Same 404/403 as `end`.

Side effects:

- `underage` and `sexual_content` end the match at once, even on a repeat report: the
  LiveKit room is deleted, `matches.ended_reason` becomes `moderation`, and the
  reported user is flagged.
- 3 distinct reporters against one user within 24h bans that user.

## `POST /matches/{match_id}/block` (authed)

No body. → 204, idempotent. Blocks the other participant; the two are not matched
again, whichever of them did the blocking. Same 404/403 as `end`.

## Debate history

What a user keeps after a debate. Both participants read the same transcript, verdicts and
analysis.

All five endpoints are authed and answer

- 404 `match not found` when the match does not exist, moderation ended it
  (`ended_reason` is `moderation`), the caller removed it, or its data was deleted
- 403 `not a participant of this match`

**Lifetime:** transcript, verdicts and analysis are hard-deleted once both participants have
removed the match, or `TRANSCRIPT_RETENTION_DAYS` (default 90) after it ended, checked
hourly. That includes matches moderation ended. Reports and moderation events are kept.

### `GET /me/debates` (authed)

Query: `limit` (1 to 100, default 20) and `before` (a `next_before` from the previous page).

→ `200`, newest first:

```json
{
  "debates": [
    {
      "match_id": "<uuid>",
      "topic": {"id": 1, "title": "Gun control"},
      "your_stance": "pro",
      "started_at": "2026-12-23T14:02:11.120000Z",
      "ended_at": "2026-12-23T14:20:40.003000Z",
      "segment_count": 84,
      "fact_check_count": 3,
      "analysis_status": "none"
    }
  ],
  "next_before": "<uuid, or null on the last page>"
}
```

- `ended_at`: null while the debate runs, and for good if neither side called `end`.
- `segment_count` is 0 when nothing was transcribed.
- `analysis_status`: `none` | `pending` | `done` | `failed`

### `GET /me/debates/{match_id}` (authed)

→ `200`: the fields above, plus

```json
{
  "segments": [
    {"seq": 1, "stance": "pro", "text": "<string>", "start_ms": 1200, "end_ms": 4100}
  ],
  "fact_checks": [
    {
      "id": "<uuid>",
      "after_seq": 12,
      "speaker_stance": "con",
      "mode": "on_demand",
      "depth": "quick",
      "claim": "<string>",
      "verdict": "false",
      "confidence": "high",
      "summary": "<string>",
      "sources": [{"title": "<string>", "url": "<string>"}],
      "explanation": null,
      "key_points": null
    }
  ]
}
```

- `segments`: by `seq`. Fields as in [data-channel.md](data-channel.md#topic-transcript).
- `fact_checks`: oldest first. Fields as in [data-channel.md](data-channel.md#verdict), but
  `explanation` and `key_points` are null rather than absent for quick ones.
- `after_seq`: show the verdict after this segment. It is the claim speaker's last segment
  stored when the verdict came, so it is approximate; null if there was none.

### `DELETE /me/debates/{match_id}` (authed)

→ 204, idempotent, also after the data was deleted. Removes the match from the caller's
history only. It cannot be undone.

### `POST /me/debates/{match_id}/analysis` (authed)

No body. → 202 with the body of the GET below. Starts the logical-fallacy analysis.

Idempotent: there is one analysis per match, shared by both participants. If it is `pending`
or `done`, whoever started it, nothing new starts and nothing counts against the limit. After
`failed`, either may start it again.

- 409 `this debate is still going on`: `end` was not called and someone spoke in the last 10
  minutes
- 409 `this debate has no transcript`
- 429 when the caller has started `ANALYSIS_DAILY_LIMIT` (default 5) analyses this UTC day,
  failed ones included
- 503 `analysis is not available`: the server has no Anthropic API key

The 409 and 429 texts may be shown to the user.

### `GET /me/debates/{match_id}/analysis` (authed)

→ `200 {"status": "pending", "result": null}`. Poll while `pending`. `result` is set only when
`done`:

```json
{
  "status": "done",
  "result": {
    "findings": [
      {
        "speaker_stance": "con",
        "segment_seqs": [1, 2, 4],
        "quote": "<string>",
        "fallacy": "strawman",
        "explanation": "<string>",
        "confidence": "high",
        "charitable_reading": "<string>"
      }
    ],
    "summary": {
      "pro": {"summary": "<2-3 sentences>", "strongest_argument": "<string>"},
      "con": {"summary": "<2-3 sentences>", "strongest_argument": "<string>"}
    }
  }
}
```

- `findings`: possibly empty, in transcript order.
- `fallacy`: `strawman` | `ad_hominem` | `slippery_slope` | `false_dilemma` |
  `whataboutism` | `hasty_generalization` | `circular_reasoning` | `red_herring` |
  `moving_goalposts` | `false_equivalence` | `appeal_to_emotion` | `appeal_to_authority` |
  `anecdotal` | `loaded_question` | `bandwagon` | `post_hoc`
- `quote`: the speaker's words, verbatim from the segments of theirs in `segment_seqs`. It can
  run over consecutive ones, joined by a space; compare with whitespace collapsed. The server
  drops findings that fail this.
- `segment_seqs`: for `strawman`, also the opponent's segment with the original statement.
- `confidence`: `high` | `medium` | `low`

## Operational endpoints (no auth)

- `GET /healthz` → `200 {"status": "ok"}`, or `503 {"status": "error"}` when Postgres
  or Redis is unreachable
- `GET /metrics` → Prometheus text format
