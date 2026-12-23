# Debate app

Live video debates between strangers who disagree, with an AI fact-checker in the room.
Five folders, one git repo. Trust the code over the READMEs.

## Rules

- **Wire contracts are frozen unless the prompt says otherwise.** They live in
  [contracts/](contracts), the single source of truth; READMEs link there and never
  restate shapes. When a prompt does change one, update the contract file, the
  producer, every consumer and their tests in the same change.
- Leave the matchmaking Lua (`debate-api/app/matchmaking.py`) and the session rules
  (cooldowns, single-flight slots and window constants in `debate-agent/session.py`) alone
  unless asked.
- A model id that 404s must surface as an error. Never substitute another model.
- Nothing a user said and no device id may reach Sentry or a metric label. Sentry reports are
  rebuilt from an allowlist (`error_reporting.py`, the app's `scrub-event.ts`); metric labels take
  values from short fixed lists only.
- Never commit `.env`. Every service that needs one has a `.env.example`.

## Services

**debate-api** — FastAPI service for anonymous device auth, optional Apple and Google sign-in,
account deletion, topics, matchmaking over a
websocket, reports, blocks, debate history, and the agent's moderation, transcript and verdict
intake. `app/analysis/` runs the logical-fallacy analysis with Claude as a background task
(`ANALYSIS_MODEL`). Postgres holds the data (Alembic
migrations), Redis holds the queues (atomic Lua scripts). On a match it creates the
LiveKit room, writes its metadata and mints both tokens. `match_found` goes through Redis
pub/sub, so the two users may be on different replicas. The container entrypoint still runs
the migrations, so read `DEPLOY.md` before starting more than one.

**debate-agent** — LiveKit Agents worker with no public HTTP surface; it dials out. Each debate
runs in its own process, so metrics go through `metrics.py`, which passes them to the main process
for `/metrics` on port 9108. It joins
every room as the hidden participant `fc-agent`, transcribes with Deepgram, extracts and
verifies claims with an LLM, publishes verdicts and live captions on the data channel, and
posts moderation events, transcripts and verdicts to debate-api. `LLM_PROVIDER` picks `anthropic` (default), `gemini` or
`grok`; Claude model ids come from `ANTHROPIC_EXTRACTION_MODEL` and
`ANTHROPIC_VERIFICATION_MODEL`. `session.py`, `live_transcript.py`, `pipeline/` and `moderation/` stay
free of LiveKit imports so they can be unit-tested (`moderation/frames.py` imports it
lazily, inside a function).

**debate-mobile** — Expo SDK 57 / React Native 0.86 TypeScript client: age gate, topic
and stance picker, queue, LiveKit video room, live transcript, verdict feed, debate history with fallacy check, optional sign-in, account deletion, report and block. It needs a
custom dev client; Expo Go does not work. Read its own `CLAUDE.md` before writing code
there. `EXPO_PUBLIC_*` values are inlined at build time.

**debate-web-demo** — Throwaway static page (vanilla JS, `livekit-client` from a CDN) for
demoing a full debate in two browser profiles on one laptop. Not a reference client.

**debate-infra** — Docker Compose for local Postgres 16, Redis 7 and LiveKit, plus
optional Prometheus and Grafana with dashboards and alert rules (`monitoring/`, also used by Grafana
Cloud: [MONITORING.md](MONITORING.md)). `make up` renders `livekit.yaml` with the Mac's LAN IP;
re-run `make down && make up` after changing networks or media will not flow.

## Versions actually used

| | Local | Docker | Declared |
|---|---|---|---|
| debate-api | Python 3.12 | 3.12 | `requires-python >=3.12` |
| debate-agent | Python 3.10 | 3.12 | nothing enforces it; code must run on both |
| debate-mobile | Node 20 (20.20.2) | — | none in `package.json`; React Native needs ^20.19.4, ^22.13, ^24.3 or >=25 |
| debate-web-demo | any Python 3, only to serve files | — | — |
| debate-infra | Docker and `make` | — | — |

Each Python service has its own `.venv`. They are not interchangeable.

## Run

Start in this order; each block runs from its own folder.

```sh
# debate-infra
make up

# debate-api (first time: python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]")
.venv/bin/alembic upgrade head && .venv/bin/python -m scripts.seed
.venv/bin/uvicorn app.main:app --reload --port 8000

# debate-agent (first time: python3.10 -m venv .venv && .venv/bin/pip install -r requirements.txt)
.venv/bin/python agent.py dev

# debate-web-demo
python3 -m http.server 5500

# debate-mobile
npm install && npx expo run:ios     # then `npx expo start` day to day
```

If port 5432 is taken, set `POSTGRES_PORT` in `debate-infra/.env` and match it in
debate-api's `POSTGRES_URL`.

## Test

GitHub Actions runs these per service, only when its folder changes (`.github/workflows/`).

| Service | Command | Needs |
|---|---|---|
| debate-api | `.venv/bin/pytest`, `.venv/bin/ruff check .` and `.venv/bin/mypy` | Docker running (testcontainers) |
| debate-agent | `.venv/bin/pytest`, `.venv/bin/ruff check .` and `.venv/bin/mypy` | `pip install -r requirements-dev.txt`; all external services are faked |
| debate-mobile | `npm run lint`, `npx tsc --noEmit` and `npm test` | `npm install`; tests cover plain modules only, no UI |
| debate-web-demo | by hand | — |
| debate-infra | `docker compose ps` shows every service healthy; `promtool test rules` for the alerts (command in its README) | Docker |

Checks against real services (the first two cost money or need keys):

- `debate-agent/scripts/pipeline_demo.py` — real LLM calls on a mock transcript, prints
  verdicts and an estimated cost (about $0.20 per run on Claude)
- `debate-agent/evals/run_eval.py --provider anthropic [--model ID ...]` — accuracy on 40 claims and
  30 fallacy excerpts (about $2 for Sonnet); run it after changing a model,
  `pipeline/providers/prompts.py` or debate-api's `app/analysis/prompt.py`
- `python -m scripts.two_client_demo` in debate-api — full match against a running server
- `debate-agent/scripts/room_probe.py` — agent data channel against a running worker

When you change a Claude model, add its prices to `debate-agent/pipeline/pricing.py`;
unlisted models log `estimated_cost_usd: null`.
