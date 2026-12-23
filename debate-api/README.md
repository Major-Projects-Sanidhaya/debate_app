# debate-api

Matchmaking and auth microservice for the debate app. Users auth anonymously
by device, pick a topic and stance, and get paired over a websocket with
someone holding the opposite stance; the service mints LiveKit tokens and both
clients join the same video room. Postgres, Redis, and a LiveKit dev server
come from [debate-infra](../debate-infra); the Expo client lives in
debate-mobile and is built against the exact shapes in [contracts/](../contracts).

## Stack

Python 3.12 · FastAPI · SQLAlchemy 2 async + asyncpg · Alembic · redis-py
(async, Lua scripting) · livekit-api · PyJWT · structlog (JSON logs with
request IDs) · prometheus-fastapi-instrumentator (`/metrics`) · pytest +
testcontainers · ruff

## Quickstart

```sh
# 1. dependencies (Python 3.12)
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# 2. env — defaults match debate-infra; set LIVEKIT_URL to your LAN IP
cp .env.example .env

# 3. schema + topics (debate-infra must be up: `make up` there)
alembic upgrade head
python -m scripts.seed

# 4. run
uvicorn app.main:app --reload --port 8000
```

Check: `curl localhost:8000/healthz` → `{"status":"ok"}` (verifies DB and
Redis connectivity). Prometheus metrics are on `/metrics`; debate-infra's
monitoring profile scrapes them.

### Two-client acceptance demo

With the server running:

```sh
python -m scripts.two_client_demo
```

Auths two devices, joins them pro/con on the first topic, prints both
`match_found` payloads (including decoded LiveKit token claims), and ends the
match. Exits non-zero if anything doesn't match the contract.

## API contract

Frozen — do not change shapes. The single source of truth is [contracts/](../contracts):

- [rest.md](../contracts/rest.md) — auth, topics, end / report / block, health
- [matchmaking-ws.md](../contracts/matchmaking-ws.md) — `WS /ws/match`
- [room-metadata.md](../contracts/room-metadata.md) — LiveKit room, metadata, tokens
- [internal.md](../contracts/internal.md) — moderation events, transcripts and verdicts from debate-agent, shared Redis keys

## Moderation

Additive schema (migration `0002`): `reports`, `blocks`, `moderation_events`,
`users.flagged`, `matches.ended_reason`. Side effects, all logged:

- **`underage` / `sexual_content` reports** and **`severity:"severe"` internal
  events** end the match immediately: the LiveKit room is deleted via
  RoomService (best-effort — failures logged, never raised), `ended_reason` is
  set to `"moderation"`, and the offending user is flagged. For events the
  offender is mapped from `stance` → `user_pro`/`user_con`.
- **Auto-ban:** once a user has reports from **≥3 distinct reporters within
  24h**, `banned` is set to true automatically and logged loudly. Repeat
  reports from the same reporter count once.
- **Blocks** insert a row and mirror into a one-directional Redis set
  `blocks:{blocker_id}`. The matchmaking Lua script checks **both** directions
  at match time: when popping the opposite queue it scans up to 20 candidates,
  skips any blocked either way, re-inserts skipped candidates at the head in
  original order, and matches the first eligible one (else enqueues the caller).

## Transcripts and verdicts

Migration `0003` adds `transcript_segments` (primary key `(match_id, seq)`; read a debate
with `ORDER BY seq`) and `fact_checks` (one row per published verdict, with
`requested_by`, `mode`, `usage` and `estimated_cost_usd`). `0004` adds `depth`, and
`explanation` and `key_points` for nuance verdicts. debate-agent writes both
through `app/routes/internal_matches.py`. The Redis transcript that moderation uses still
expires after 24h.

## Debate history and fallacy analysis

`app/routes/history.py` serves `/me/debates` ([contracts/rest.md](../contracts/rest.md)).
Migration `0005` adds `pro_removed_at`, `con_removed_at` and `purged_at` to `matches`, and the
`transcript_analyses` table.

- **Removal** is per user. `app/retention.py` hard-deletes a match's transcript, verdicts and
  analysis as soon as both have removed it, and hourly for matches older than
  `TRANSCRIPT_RETENTION_DAYS` (default 90). The `matches` row stays, because reports and
  moderation events point at it, and later data from the agent is dropped. Upgrading applies
  this to old matches too: the first purge runs when the server starts.
- **Moderation-ended matches** are never listed or served, and users cannot delete them;
  retention still applies.
- **Analysis** (`app/analysis/`) needs `ANTHROPIC_API_KEY`; without it, starting one is a 503.
  It sends the transcript to `ANALYSIS_MODEL` (default `claude-sonnet-5-6`, no web search) and
  drops any finding whose quote is not verbatim speech by that speaker. An unknown model id
  makes the analysis fail; no other model is tried. A 10-line sample took 8s and about $0.02.
- Analyses run as tasks in this process behind `AnalysisRunner.submit()`. One cut off by a
  restart turns `failed` and can be started again. Each user can start `ANALYSIS_DAILY_LIMIT`
  a day (default 5); failed ones count.

## Accounts

`app/routes/account.py` serves sign-in, sign-out and deletion
([contracts/rest.md](../contracts/rest.md#accounts)); the logic is in `app/accounts.py`, and
`app/identity.py` talks to Apple and Google. Migration `0006` moves `users.device_id` to
`user_devices` (many per user) and adds `user_identities` and `banned_credentials`. The
previous version can't run on the new schema, so rolling back needs `alembic downgrade 0005`,
which drops the sign-ins.

- **Providers:** Google covers iOS, Android and the web. App Store guideline 4.8 then asks for
  an equivalent login that limits data to name and email, lets people hide their email and
  doesn't track them; Sign in with Apple is that. Both are off until their client ids are set.
- **Merge:** signing in on a device that has guest history moves it into the account, in one
  transaction. The guest stays as an empty row with `merged_into`.
- **Deletion** follows guideline 5.1.1(v): in the app, immediate, for guests too, and including
  content others can see. The user stays as an empty row with `deleted_at`. Apple's refresh
  token is stored only to revoke the sign-in then; if Apple can't be reached the account is
  deleted anyway and `apple_request_failed` is logged.
- **Bans** survive deletion as HMACs in `banned_credentials`, keyed with `JWT_SECRET`, so
  changing that secret forgets them. `scripts.moderate unban` removes them.
- **Not built:** Apple's server-to-server notifications. Apple requires an endpoint for them
  from developers based in South Korea.

## Scripts

- `python -m scripts.moderate <cmd>` — `list-reports`, `list-events`,
  `list-flagged`, `show-transcript <match_id>` (reads `transcript:{match_id}`
  from Redis), `ban <user_id>`, `unban <user_id>`.
- `python -m scripts.block_demo` — end-to-end proof: A+B match, A blocks B,
  both re-queue and stay unmatched, then C matches A.

## Matchmaking design

Queues live in Redis: `q:{topic_id}:{stance}` lists hold waiting user ids, and
`inq:{user_id}` marks queue membership (value: `<queue_key>|<fact_check_mode>`,
which is how each user's requested mode is stored alongside their entry).
Pair-or-enqueue is a single Lua script — one atomic step that pops the
opposite-stance queue (discarding stale entries whose `inq` is missing or
points elsewhere, and guarding against self-match) or enqueues the caller —
so it stays correct with multiple API replicas racing on the same topic.

`inq` keys carry a 5-minute TTL, refreshed in the background while the owning
socket is queued. If a replica dies without cleanup, its queue state
self-heals. Cancel and websocket disconnect run the same removal script
(LREM + DEL), and a user can be in at most one queue: double joins get an
error.

On match the popper inserts the `matches` row, mints two LiveKit tokens
(identity = user id, name = stance, join grant for `match_<match_id>`, 2h
TTL), and sends `match_found` to both users through Redis pub/sub. Every match creation is logged with `match_id`, topic,
and mode.

**Block exclusion** (see Moderation below) is enforced inside the same Lua
script: it scans up to 20 opposite-queue candidates, skips any blocked in
either direction (`blocks:{me}` ∋ C or `blocks:{C}` ∋ me), re-inserts skipped
candidates at the head preserving order, and matches the first eligible one.

### LiveKit room + metadata (consumed by debate-agent)

At match time — before `match_found` goes out — the server explicitly creates
the LiveKit room via RoomService, with metadata debate-agent parses to discover
match context. Shape: [contracts/room-metadata.md](../contracts/room-metadata.md).

If the room already exists it's treated as success (warning logged), and any
room-creation failure is logged but never blocks `match_found` — users can
debate without an agent. See `app/livekit_rooms.py`.

### Delivery across replicas

Each connected user has a channel, `ws:{user_id}`, that the replica holding their socket is
subscribed to (`ConnectionManager` in `app/ws.py`, one Redis connection per replica). It
carries `match_found`, the announcement that makes an older socket of the same user close
(4000), and the close after a merge or account deletion (4401).

- A popped peer whose channel has no subscriber is gone and is skipped.
- Pub/sub keeps nothing. If a replica loses its Redis connection it subscribes again within
  seconds, but a match made in between is lost to that user, as with a dropped socket.
- `match_found` contains a LiveKit token, so whoever can read this Redis can join rooms.
- Channels are not per Redis database: don't share one server between environments.

**Known scope limit:** queue keys are computed inside the Lua scripts, which is
incompatible with Redis Cluster hash slots.

## Database

`users(id, banned, flagged, created_at, deleted_at, merged_into)` ·
`user_devices(device_id pk, user_id, created_at)` · `user_identities(provider, subject, user_id,
client_id, refresh_token, created_at, pk(provider, subject), unique(user_id, provider))` ·
`banned_credentials(hash pk, user_id, created_at)` ·
`topics(id, title unique, active)` ·
`matches(id, topic_id, user_pro, user_con, fact_check_mode, started_at,
ended_at, ended_reason, pro_removed_at, con_removed_at, purged_at)` · `reports(id, match_id, reporter_id, reported_id,
reason, details, created_at, unique(reporter_id, match_id))` ·
`blocks(blocker_id, blocked_id, created_at, pk(blocker_id, blocked_id))` ·
`moderation_events(id, match_id, source, stance, user_id, category, severity,
excerpt, created_at)` · `transcript_segments(match_id, seq, stance, text,
start_ms, end_ms, created_at, pk(match_id, seq))` · `fact_checks(id, match_id,
request_id, requested_by, mode, speaker_stance, claim, verdict, confidence,
summary, sources, depth, explanation, key_points, usage, estimated_cost_usd,
created_at)` — migrations `0001` (core), `0002` (moderation), `0003` (transcripts and
verdicts), `0004` (nuance), `0005` (history) and `0006` (accounts). `transcript_analyses(match_id pk, status,
requested_by, requested_at, finished_at, model, result, usage)`.
`python -m scripts.seed` inserts 10 contested topics, idempotently.

## Tests

```sh
pytest
```

Runs against **real** Postgres 16 and Redis 7 via testcontainers, so Docker
must be running (the images are the same ones debate-infra uses, so they're
already pulled). The suite migrates and seeds the throwaway database, then
covers: device-auth idempotency, banned users, pro+con matching, same-stance
and cross-topic non-matching, double-join rejection, disconnect/cancel queue
removal, stale-entry cleanup, self-match guard, both fact-check-mode
resolutions, LiveKit token validity, match ending, debate history (access, per-user
removal, retention, moderation), and the analysis (quote validation, one run per match, daily
cap; the model is faked). `test_replicas.py` runs two app instances against one Redis.

Lint: `ruff check .` Types: `mypy`

## Docker

```sh
docker build -t debate-api .
docker run --rm -p 8000:8000 \
  -e POSTGRES_URL=postgresql+asyncpg://debate:debate@host.docker.internal:5432/debate \
  -e REDIS_URL=redis://host.docker.internal:6379/0 \
  -e LIVEKIT_URL=ws://<LAN_IP>:7880 \
  debate-api
```

The image's entrypoint runs a config preflight, then `alembic upgrade head`,
then the idempotent seed, then `uvicorn` on `$PORT` (default 8000). Logs are
JSON on stdout; nothing is written to a file in the container.

(Local dev is normally `uvicorn` on the host — that's what debate-infra's
Prometheus scrape target expects.)

## Deploying

See **[DEPLOY.md](DEPLOY.md)** for the Railway + LiveKit Cloud runbook.

Two things worth knowing before you deploy:

- **`ENV=production` refuses to boot on dev credentials** — a missing/short/
  default `JWT_SECRET`, LiveKit's `devkey`/`devsecret_change_me`, or an unset
  `INTERNAL_API_KEY`. The check runs before the database is touched and names
  each problem in the logs.
- **Managed Postgres URLs are normalized automatically.** `postgres://` and
  `postgresql://` become `postgresql+asyncpg://`, libpq's `sslmode` is
  translated to asyncpg's `ssl`, and other libpq-only query params are dropped
  (SQLAlchemy forwards them straight to `asyncpg.connect()`, where they'd be a
  `TypeError`). `DATABASE_URL` works as a fallback for `POSTGRES_URL`.

The demo scripts double as production smoke tests — they read `API_BASE` and
derive `ws`/`wss` from its scheme:

```sh
API_BASE=https://<domain> python -m scripts.two_client_demo
API_BASE=https://<domain> python -m scripts.block_demo
```
