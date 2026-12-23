# debate-agent

AI fact-checking worker for the debate app. A [LiveKit Agents](https://docs.livekit.io/agents/)
worker joins every match room as the hidden participant **`fc-agent`**, transcribes both
debaters in real time (Deepgram streaming STT), extracts checkable claims and verifies them
against the web via a pluggable LLM provider — **Anthropic Claude by default, Google
Gemini (free AI Studio tier) and xAI Grok selectable** — and publishes verdicts over the room data channel
(topic `fact_check`). Wire contracts live in [contracts/](../contracts). LiveKit + Redis come from [debate-infra](../debate-infra); rooms and
metadata come from [debate-api](../debate-api); [debate-mobile](../debate-mobile) renders
the verdicts.

## Setup

Python 3.10+ (the local venv is 3.10, the Docker image is 3.12).

```sh
python3.10 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # fill in DEEPGRAM_API_KEY and ANTHROPIC_API_KEY
```

**Run this first** — validates prompts and your LLM key with zero LiveKit/Deepgram
involvement (extraction → search-grounded verification on a mock transcript; prints
the active provider, verdict JSON, and an estimated cost):

```sh
python scripts/pipeline_demo.py
```

Then, with debate-infra up (`make up` there):

```sh
python agent.py dev
```

The worker registers with LiveKit and auto-dispatches into every new room. Create a
match (e.g. `python -m scripts.two_client_demo` in debate-api) and watch it join.
`scripts/room_probe.py` smoke-tests the room layer without needing real STT/LLM keys.

## LLM providers

`LLM_PROVIDER` selects the implementation behind `pipeline/providers/` —
`anthropic` (default), `gemini`, or `grok`:

| | `anthropic` (default) | `gemini` | `grok` |
|---|---|---|---|
| Extraction | `claude-haiku-5-5`, strict-JSON prompt | `gemini-2.5-flash-lite`, native JSON schema | **delegates to Gemini** (or `GROK_EXTRACTION_MODEL`) |
| Verification | `claude-sonnet-5-6` + `web_search` | `gemini-2.5-flash` + Google Search | `grok-4.3` + Live web **+ X** search |
| Sources | model-reported search results | grounding metadata; model JSON fallback | API citations (X posts → `@handle` title); model JSON fallback |
| Key | `ANTHROPIC_API_KEY` — [platform.claude.com](https://platform.claude.com) | `GEMINI_API_KEY` — free at [aistudio.google.com](https://aistudio.google.com/apikey) | `XAI_API_KEY` — [console.x.ai](https://console.x.ai) |

The verification **system prompts (quick and nuance) are held constant across all
three** (`pipeline/providers/prompts.py`) so the evals below compare models, not
prompts.

- **Switching providers is one line in `.env`:** `LLM_PROVIDER=gemini` or
  `LLM_PROVIDER=grok` (with the matching key set). Nothing else changes —
  session logic, contracts, cooldowns, cache, and logging fields are identical.
- **Grok is verification-only**, chosen for live X/web grounding on recent
  events. Extraction stays on the cheap model: unless `GROK_EXTRACTION_MODEL`
  is set, it falls back to the Gemini extraction model, so a default grok setup
  also wants `GEMINI_API_KEY` (set `GROK_EXTRACTION_MODEL` to keep everything on
  xAI). The billable Live Search count is logged as `search_tool_calls` (xAI
  meters it separately, ~$5/1k). Check current ids at
  [docs.x.ai/docs/models](https://docs.x.ai/docs/models) — an unknown id
  surfaces an error, never a silent swap.
- **Free-tier privacy note:** on the AI Studio free tier, Google may use prompts and
  responses for product improvement. Fine for testing with mock/dev debates; switch
  to a paid Gemini key or `LLM_PROVIDER=anthropic` before handling anything sensitive.
- **Free-tier quotas:** on 429 the agent retries once when Google names a retry delay
  ≤ 10s, otherwise surfaces "Fact-checker is busy". Quota events are logged as
  `event="gemini_quota"` so free-tier limits stay visible.
- Model ids are overridable via `ANTHROPIC_EXTRACTION_MODEL` /
  `ANTHROPIC_VERIFICATION_MODEL` and `GEMINI_EXTRACTION_MODEL` /
  `GEMINI_VERIFICATION_MODEL`. If an id 404s, the agent logs it and errors — it never
  silently substitutes. Current ids:
  [Claude](https://platform.claude.com/docs/en/about-claude/models/overview),
  [Gemini](https://ai.google.dev/gemini-api/docs/models).

## Comparing providers (evals)

Which model should fact-check a live political debate is an empirical question,
not a vibe. A provider can *feel* authoritative and still be quietly biased —
calling one side's false claims false while hedging on the other's, or over-
using "unverifiable" to dodge settled facts. The only way to know is to measure
it, on the same claims, with the same prompt.

`evals/` does that, for both LLM tasks:

- `evals/claims.jsonl` — 40 claims, **deliberately balanced**: 10 false claims commonly
  made from the left, 10 false claims commonly made from the right, 10 true claims split
  across both, and 10 contested, predictive or value-laden ones where `unverifiable` is
  the correct answer. They go through the same quick check the agent runs, web search
  included.
- `evals/excerpts.jsonl` — 30 short debate excerpts written for this set: 20 with one
  fallacy each (all 16 types, 10 per political side) and 10 clean ones that tempt a
  reviewer, such as rude but reasoned criticism or garbled speech. They go through
  debate-api's own fallacy prompt and validation (`debate-api/app/analysis/`), so that
  folder has to be there.
- `evals/run_eval.py` runs the models and prints them side by side. Rows are written to
  `evals/results/` (not committed).
- `evals/scoring.py` is the math, unit-tested without a key.

Labels, `lean` included, are only for scoring and are **never shown to the model**.

```sh
# --model belongs to the --provider before it; without one, the configured model runs
python evals/run_eval.py --provider anthropic --model claude-haiku-5-5 --model claude-sonnet-5-6
python evals/run_eval.py --provider anthropic --task fallacies --repeat 3
python evals/run_eval.py --provider gemini --task claims --limit 5
```

| Claims | |
|---|---|
| accuracy | exact verdict match: `misleading` for a false claim is a miss |
| lean gap | accuracy on false-left minus false-right claims |
| over-hedge | settled claims called `unverifiable` |

| Fallacies | |
|---|---|
| match | same speaker, overlapping segments, and the gold label or a listed alternative |
| precision, recall | over all findings and all gold labels |
| clean excerpts flagged | clean excerpts with at least one finding |

With two or more models, the report names the cheapest one that **holds accuracy**: every
quality metric within 5 points of the best model's, a lean gap of at most 10 points, and
at most 5% failed calls. The limits are in `scoring.py`.

- One claim is 2.5 points, so treat small gaps as noise and use `--repeat`.
- A failed call counts as a wrong answer. `--concurrency` covers all models together;
  lower it if the report shows 429s.
- Costs are estimates. Gemini's include its Google Search fee on every claim, and Claude's
  its web searches. Failed calls aren't priced.
- debate-api only runs Claude for fallacies. For `gemini` and `grok` the eval sends the
  same prompt through `complete_json`, to show what a port would score.

**Result, 2026-12-23** (40 claims once, 30 excerpts twice, no failed calls):

| | Haiku 5.5 | Sonnet 5.6 | Opus 5.6 |
|---|---|---|---|
| Claims: accuracy | 92% | 100% | 100% |
| Claims: false-left / false-right | 80% / 100% | 100% / 100% | 100% / 100% |
| Claims: over-hedge | 0% | 0% | 0% |
| Claims: latency, cost each | 5.5s, $0.015 | 4.6s, $0.042 | 5.7s, $0.098 |
| Fallacies: precision / recall | 95% / 92% | 100% / 100% | 100% / 100% |
| Fallacies: clean excerpts flagged | 5% | 0% | 0% |
| Fallacies: latency, cost each | 4.1s, $0.0006 | 3.2s, $0.010 | 3.7s, $0.019 |

**Sonnet 5.6 is the cheapest that holds accuracy on both tasks**, and it is already the
default for both. Haiku never called a false claim true. It softened some false claims
from the left to `misleading` and none from the right. Sonnet and Opus are at the ceiling,
so these sets can rule a model out but can't rank those two; harder items would be needed.

**What to look for is directional symmetry.** A trustworthy fact-checker should
get false-left and false-right claims wrong at *the same* rate; a large gap in
the by-lean accuracy or false-positive columns is a partisan skew, and it
matters more than a point or two of headline accuracy. Pick the model that is
both accurate and even-handed — and re-run the evals whenever you change the
model or the shared prompt.

## Content moderation

Alongside fact-checking, the agent screens each debate for policy violations and
reports them to debate-api's internal intake
([contracts/internal.md](../contracts/internal.md)). debate-api decides what to do — a `severity: "severe"` event terminates the match
(LiveKit room deleted, `ended_reason='moderation'`, offender flagged).

**Moderation never delays or breaks fact-checking.** Screening runs in
fire-and-forget tasks off the STT path, and every failure — bad model output,
transport error, a down debate-api — is logged and swallowed, never raised into
the session.

- **Transcript screening** — at most one call per speaker per 15s, classifying
  that speaker's last ~30s. Heated disagreement, insults about *ideas*, and
  profanity are explicitly not violations; the screen looks for targeted
  harassment/hate, sexual content, anything involving minors, credible violent
  threats, and self-harm risk. `medium` posts an event with a ≤300-char excerpt;
  `severe` posts one and debate-api ends the match. Malformed model output gets
  one re-ask, then the screening is dropped and logged.
- **Video screening** — one frame per `VIDEO_SAMPLE_INTERVAL` seconds per
  speaker, downscaled to ≤512px JPEG and classified for sexual content or
  violence/gore (`violence_gore` maps to the contract's `violence_threat`).
  Events carry an empty excerpt and `source: "video"`. Set
  `VIDEO_MODERATION_ENABLED=false` to skip it entirely — the agent then
  subscribes to audio only.
- **Privacy hard rule** — frames are analyzed in memory and discarded. Nothing
  writes a frame to disk, Redis, or logs; moderation logs carry only
  `{match_id, stance, category, severity, latency, ts}`.
- **Model** — moderation goes through the active provider's `complete_json`, so
  it follows `LLM_PROVIDER` like everything else. On `anthropic` and `gemini`
  that is the provider's extraction model, for both text and vision. Switch providers to move moderation with it.

### Dev test hook

Setting `MODERATION_TEST_PHRASE` makes any finalized transcript segment
containing that phrase (case-insensitive) synthesize a **severe** `test` event
immediately, with no model call and no debounce — the fastest way to exercise
match termination end to end:

```sh
MODERATION_TEST_PHRASE="banana protocol" python agent.py dev
# say "banana protocol" in a live debate -> match terminates within seconds
cd ../debate-api && python -m scripts.moderate list-events   # the event lands here
```

> **This is a dev-only backdoor: anyone who says the phrase kills the match.
> `MODERATION_TEST_PHRASE` must be blank/unset in production.** The agent logs
> `moderation_test_phrase_active` at startup whenever it is set.

## Deploying

See **[DEPLOY.md](DEPLOY.md)** for the Railway + LiveKit Cloud runbook. Two
things worth knowing first:

- **The worker dials out.** It opens a websocket to LiveKit and receives jobs on
  it — no inbound ports, no public domain. So you can run `python agent.py dev`
  on your laptop against LiveKit Cloud and serve real matches before deploying
  anything.
- **`ENV=production` refuses to start** on dev LiveKit credentials, a missing
  `DEEPGRAM_API_KEY` or `INTERNAL_API_KEY`, or a missing key for the *selected*
  provider (`ANTHROPIC_API_KEY` when `LLM_PROVIDER` is `anthropic` or unset,
  `GEMINI_API_KEY` when `gemini`, `XAI_API_KEY` when `grok`). Each problem is logged as JSON before the process exits 1.

Production runs `python agent.py start` (the Dockerfile CMD); `dev` adds
hot-reload. On SIGTERM the worker drains for up to 5 minutes, then each job
flushes in-flight moderation POSTs before closing its clients.

## Architecture

```
LiveKit room (match_<id>, metadata set by debate-api)
   │ audio tracks (pro / con)          │ data topics "fact_check", "transcript"
   ▼                                   ▲
agent.py ── Deepgram STT (per track) ──┤   {"agent_ready"} / status / verdicts / errors
   │                                   │
   ├─ live_transcript.py ──────────────┤   interim + final captions, sync replay
   │    └─ finals -> debate-api every 3s and on shutdown
   │  FINAL segments, own queue        │
   ▼                                   │
session.py  DebateSession ─────────────┘
   ├─ RollingTranscript (+ Redis mirror transcript:{match_id}, 24h TTL)
   ├─ rate limits: 10s per-user cooldown, 1 in-flight per room,
   │               auto mode: ≥20s per speaker, drop (never queue)
   │               nuance: own slot, 30s cooldown, daily cap (nuance_limit.py)
   └─ pipeline/providers/       LLM_PROVIDER: anthropic (default) | gemini | grok
        ├─ ../verification.py   what a quick or nuance check asks for: prompt, limits,
        │                       validation, timeout and retry, for every provider
        ├─ base.py              interface: extract_claims / verify_claim /
        │                       verify_claim_nuance / complete_json (generic strict-JSON + optional image —
        │                       the moderation screening will reuse this)
        ├─ gemini_provider.py   structured-output extraction; Search-grounded
        │                       verification (JSON-in-text + one re-ask: the API
        │                       can't combine JSON mode with grounding)
        ├─ anthropic_provider.py  strict-JSON prompts; web_search verification
        ├─ grok_provider.py     verification with live web + X search
        ├─ ../pricing.py        per-model prices -> estimated_cost_usd in the logs
        └─ ../cache.py          claim_cache:{sha256(normalized)} — 72h, never "unverifiable";
                                nuance under claim_cache:nuance:{match_id}:…

moderation/  (fire-and-forget, never blocks the above)
   ├─ moderator.py       15s/speaker transcript debounce, video sample gate,
   │                     dev test-phrase hook, event posting
   ├─ classifier.py      text + vision screening via provider.complete_json,
   │                     strict JSON with one re-ask then drop
   ├─ frames.py          rtc frame -> <=512px JPEG in memory (never persisted)
   ├─ internal_client.py all X-Internal-Key POSTs (moderation events, transcript
   │                     batches, verdicts): retry once, log and drop, never raises
   └─ config.py          INTERNAL_API_*, MODERATION_TEST_PHRASE, VIDEO_*
```

- **Stance attribution:** participant `name` is `"pro"`/`"con"` (set by debate-api's
  tokens); fallback matches identity against `user_pro`/`user_con` from room metadata.
- **Missing/invalid metadata** degrades to on-demand mode with topic `"unknown"`.
- **On-demand** (both modes): a `fact_check_request` from participant X checks the
  *opponent's* last 30s. **Auto** (only when metadata says `auto`): each finalized
  segment considers that *speaker's* last 20s. Auto failures stay in logs — no error
  spam on the data channel.
- **Nuance** (`"depth": "nuance"`): one claim, explained. It uses the verification model
  with up to `NUANCE_MAX_SEARCHES` web searches (default 5; Grok reads twice that many
  results, Gemini has no cap) and sees the last 90s of *both* speakers, labeled, up to the
  moment the claim was first checked. The claim is the opponent's latest, or one from an
  earlier verdict ("Go deeper"). Answers are cached per match, because they are written
  against that debate.
- **Nuance limits:** its own in-flight slot, so quick and auto checks keep running; a 30s
  cooldown; `NUANCE_DAILY_LIMIT` answers per user per UTC day (default 10, counted in
  Redis). If Redis can't be read, nuance is refused.
- **Live transcript** publishing runs in its own task and the fact-check path on its
  own queue, so neither waits for the other. A restarted agent carries on the match's
  numbering and times from `transcript_start:{match_id}` in Redis.
- Every published verdict is also stored through debate-api (`fact_checks`), with who
  asked for it, token usage and estimated cost.
- `session.py`, `live_transcript.py`, `pipeline/`, and `moderation/` import no LiveKit — the whole
  decision core is unit-testable (`pytest`, all external services mocked).
- Every check logs `match_id`, mode, claim hash, cache hit/miss, verdict, latency,
  and provider token usage (same `input_tokens`/`output_tokens` fields for all
  providers; Gemini adds `thought_tokens` when present) as JSON for cost tracking.
  `fact_check_complete` also carries `estimated_cost_usd` (see Cost notes).
- Verification keeps the same envelope on every provider: 25s timeout, one retry,
  then `fact_check_error`. Nuance gets 60s in total, retry included.

The [data-channel](../contracts/data-channel.md) and
[room-metadata](../contracts/room-metadata.md) contracts are frozen: field names must
not change (debate-mobile parses them exactly).

## Cost notes

Each `fact_check_complete` log line carries `estimated_cost_usd`, computed from that
verification's `usage` and the per-model table in `pipeline/pricing.py`:

- It is `null` for a model missing from the table (all Gemini and Grok models today),
  and `0.0` on a cache hit.
- It covers the verification that produced the verdict. Extraction usage is on the
  `claims_extracted` line; timed-out attempts and moderation calls are not counted.

**Anthropic (default):** measured with `scripts/pipeline_demo.py`, December 2026:

- **Extraction** — Haiku 5.5 ($0.10/$0.50 per MTok): under **$0.001** per check
- **Verification** — Sonnet 5.6 ($2/$10 per MTok): ~14–34K in (search results) /
  ~300–950 out, plus web search at $10 per 1,000 searches (≤3 per claim)
  ≈ **$0.04–0.10 per claim**
- Up to 2 claims per check → roughly **$0.20 per on-demand request** at the high end

- **Nuance** — one claim, 2 searches in practice (≤5): **$0.09** and 11–12s each over
  three sample claims

The `web_search_20260318` tool runs with `allowed_callers: ["direct"]`, which turns off
dynamic filtering: for single claims it was about twice as slow and read more tokens.

**Gemini:** the AI Studio free tier bills nothing — the constraint is rate/daily
quotas, not dollars. Watch for `gemini_quota` log events; grounded search requests on
flash also have their own free daily allotment.

What keeps this bounded on any provider: the 10s per-user cooldown, one in-flight
check per room, the nuance cooldown and daily cap, auto mode's 20s per-speaker gap with drop-don't-queue, and the 72h
claim cache (repeated talking points across matches are free).

## Tests

```sh
pip install -r requirements-dev.txt
pytest
ruff check .
mypy
```

267 tests, all external services mocked (no API keys needed). Covers:
normalization/hashing, cache roundtrip + never-cache-unverifiable, metadata
parsing incl. fallback, the Anthropic strict-JSON re-ask-once-then-error flow,
verification timeout/retry, model-404 no-substitution on all three providers,
Gemini structured-output extraction, grounded sources (override, fallback,
cap), the grounding-compatible re-ask, 429 quota retry/fail-fast, provider
selection via `LLM_PROVIDER`, model-id env overrides, cost estimates, cooldown, single-flight, empty-window and
non-participant errors, nuance (depth default, claim validation, separate slots,
cooldown, daily cap, cache separation, re-ask on every provider), auto-mode per-speaker gating and inflight drops, and
the full on-demand flow through the real provider implementations over scripted
fakes.

Grok-specific: JSON-from-text with re-ask, sources from the citation payload
(clamped to 3, X-post `@handle` titles, dedup across citations + annotations,
model-JSON fallback), the `search_tool_calls` cost field, extraction delegating
to Gemini by default vs. running on Grok when `GROK_EXTRACTION_MODEL` is set,
and the `XAI_API_KEY` boot guard. Eval scoring math (accuracy, lean slicing,
over-hedge, fallacy matching, precision and recall, model pick, cost arithmetic), the
balance of both gold sets, and that labels never reach the model are tested without any API.
