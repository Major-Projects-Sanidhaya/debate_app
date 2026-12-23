# Internal contracts (debate-agent ↔ debate-api)

Service to service only. Clients never use these.

Every endpoint needs the header `X-Internal-Key: <INTERNAL_API_KEY>`; the value must be
the same in both services. The agent treats anything but a 204 as a failure: it retries
once (5 second timeout per attempt), then logs and drops the data.

## `POST /internal/moderation/events`

```json
{
  "match_id": "<uuid>",
  "source": "transcript",
  "stance": "pro",
  "category": "violence_threat",
  "severity": "severe",
  "excerpt": "<string, <=300 chars>",
  "ts": 1767225600
}
```

- `source`: `transcript` | `video`
- `stance`: the offending speaker; debate-api maps it to `user_pro` / `user_con`
- `category`: `harassment_hate` | `sexual_content` | `minor_safety` |
  `violence_threat` | `self_harm` | `test`. The agent's internal video label
  `violence_gore` is sent as `violence_threat`. `test` comes only from the dev
  `MODERATION_TEST_PHRASE` hook.
- `severity`: `medium` | `severe`
- `excerpt`: required, and empty for `video`
- `ts`: Unix seconds. The agent sends an integer; the API accepts a float.

| Status | Meaning |
|---|---|
| 204 | stored |
| 401 | `invalid internal key` (missing or wrong) |
| 404 | `match not found` |
| 422 | body failed validation |

`severe` also ends the match: the LiveKit room is deleted, `matches.ended_reason`
becomes `moderation`, and the offender is flagged. `medium` is only recorded.

**Not idempotent:** each accepted POST stores an event.

## `POST /internal/matches/{match_id}/transcript`

```json
{
  "segments": [
    {"seq": 12, "stance": "pro", "text": "<string>", "start_ms": 61240, "end_ms": 64900}
  ]
}
```

Final segments only, 1 to 500 per request; fields as in
[data-channel.md](data-channel.md#topic-transcript). The agent sends a batch about every
3 seconds and a last one at shutdown, so this is accepted after the match has ended.

**Idempotent:** an upsert into `transcript_segments` on `(match_id, seq)`.

## `POST /internal/matches/{match_id}/fact-checks`

One request per verdict published on the data channel, including cached and auto ones.

```json
{
  "id": "<uuid>",
  "request_id": "<uuid>",
  "requested_by": "<user id, or null>",
  "mode": "on_demand",
  "speaker_stance": "con",
  "claim": "<string>",
  "verdict": "false",
  "confidence": "high",
  "summary": "<string>",
  "sources": [{"title": "<string>", "url": "<string>"}],
  "usage": {"input_tokens": 2119, "output_tokens": 410, "web_search_requests": 1},
  "estimated_cost_usd": 0.046372,
  "ts": 1767225600,
  "depth": "nuance",
  "explanation": "<string>",
  "key_points": ["<string>", "<string>"]
}
```

- `id`: made by the agent, one per verdict, because one `request_id` can carry several.
- `requested_by`: who tapped fact-check; null when `mode` is `auto`. If that user has signed in
  to an existing account since, the verdict is stored for the account.
- `usage`, `estimated_cost_usd`: verification only, as in the agent's
  `fact_check_complete` log. `usage` is a free-form object, null for a cached verdict (cost
  0). The cost is null for a model without a known price.
- `depth`: optional, default `"quick"`. `explanation` and `key_points` are sent for nuance
  only and stored as null otherwise.
- The rest is the published `verdict` message.

**Idempotent:** a repeated `id` is ignored.

## Responses of both match endpoints

| Status | Meaning |
|---|---|
| 204 | stored, or dropped because the match's transcript was already deleted (see [rest.md](rest.md#debate-history)) |
| 401 | `invalid internal key` (missing or wrong) |
| 404 | `match not found` |
| 422 | body failed validation, or `requested_by` is not in this match |

## Shared Redis keys

Both services use the same Redis database.

| Key | Type | Written by | Read by |
|---|---|---|---|
| `transcript:{match_id}` | list, 24h TTL refreshed on each append | debate-agent | debate-api `scripts/moderate.py show-transcript` |

Each list entry is a JSON string, in the order spoken:

```json
{"ts": 1767225600.12, "stance": "pro", "text": "<finalized speech segment>"}
```

Private to one service, listed so that nobody reuses the prefixes:

- debate-api: `q:{topic_id}:{stance}`, `inq:{user_id}`, `blocks:{user_id}`,
  `analysis_daily:{user_id}:{YYYY-MM-DD, UTC}` (24h TTL)
- debate-agent: `claim_cache:{sha256 of the normalized claim}` (72h TTL),
  `claim_cache:nuance:{match_id}:{same hash}` (72h TTL),
  `nuance_daily:{user_id}:{YYYY-MM-DD, UTC}` (24h TTL),
  `transcript_start:{match_id}` (24h TTL; lets a restarted agent carry on `seq` and times)
