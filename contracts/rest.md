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

## Operational endpoints (no auth)

- `GET /healthz` → `200 {"status": "ok"}`, or `503 {"status": "error"}` when Postgres
  or Redis is unreachable
- `GET /metrics` → Prometheus text format
