# Wire contracts

The single source of truth for every message that crosses a service boundary,
extracted from the code. **Frozen:** do not change a shape, name, enum value,
status code or close code unless the task explicitly says so. If it does, change
this folder, the producer, every consumer and their tests together.

| File | Between | Producer code | Consumer code |
|---|---|---|---|
| [rest.md](rest.md) | clients → debate-api | `debate-api/app/routes/`, `app/auth.py` | `debate-mobile/src/api/client.ts`, `types.ts`, `history.ts`, `account.ts`; `debate-web-demo/app.js` |
| [matchmaking-ws.md](matchmaking-ws.md) | clients ↔ debate-api | `debate-api/app/ws.py` | `debate-mobile/src/hooks/use-matchmaking.ts`, `src/api/types.ts`; `debate-web-demo/app.js` |
| [room-metadata.md](room-metadata.md) | debate-api → debate-agent, clients | `debate-api/app/livekit_rooms.py`, `livekit_tokens.py` | `debate-agent/pipeline/models.py`, `session.py` |
| [data-channel.md](data-channel.md) | clients ↔ debate-agent | `debate-agent/agent.py`, `session.py`, `live_transcript.py` | `debate-mobile/src/api/fact-check.ts`, `transcript.ts`; `debate-web-demo/app.js` |
| [internal.md](internal.md) | debate-agent → debate-api | `debate-agent/moderation/`, `transcript.py`, `session.py`, `live_transcript.py` | `debate-api/app/routes/moderation.py`, `internal_matches.py`, `scripts/moderate.py` |

Values used throughout: **stance** is `"pro"` or `"con"`; **fact_check_mode** is
`"on_demand"` or `"auto"`. Ids are UUID strings unless stated otherwise.
