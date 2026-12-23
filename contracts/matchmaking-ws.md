# Matchmaking websocket (clients ↔ debate-api)

`WS /ws/match?token=<jwt>`: the token from `POST /auth/device`, in the query string
because browser websocket clients cannot set headers. Messages are JSON text frames.

## Client → server

```json
{"type": "join", "topic_id": 1, "stance": "pro", "fact_check_mode": "on_demand"}
{"type": "cancel"}
```

All `join` fields are required. `cancel` leaves the queue; it is safe when not queued
and is **not acknowledged**.

## Server → client

```json
{"type": "queued"}
```

```json
{
  "type": "match_found",
  "match_id": "<uuid>",
  "room_name": "match_<match_id>",
  "livekit_url": "ws://...",
  "livekit_token": "<LiveKit JWT>",
  "topic": {"id": 1, "title": "Gun control"},
  "your_stance": "pro",
  "peer_stance": "con",
  "fact_check_mode": "on_demand"
}
```

```json
{"type": "error", "message": "<string>"}
```

- `queued` acknowledges a `join` and always precedes its `match_found`, including when
  a peer was already waiting and the match is immediate.
- `fact_check_mode` in `match_found` is the resolved mode: `auto` only if **both**
  users asked for `auto`, otherwise `on_demand`.
- `livekit_token`: see [room-metadata.md](room-metadata.md).
- The server does not close the socket after `match_found`; clients do.

## Errors

Errors leave the socket open, except the two authentication errors.

| `message` | When | Then |
|---|---|---|
| `invalid token` | token missing, invalid, expired, or for an unknown user | close 4401 |
| `account_suspended` | user is banned (clients match this exact string) | close 4403 |
| `already in queue` | `join` while already queued | stays open |
| `unknown or inactive topic <id>` | `join` with a bad `topic_id` | stays open |
| `invalid JSON` | frame is not JSON | stays open |
| `invalid <type> message: <reason>` | `join` / `cancel` fails validation | stays open |
| `unknown message type: <repr>` | any other `type` | stays open |

The authentication check runs after the handshake is accepted, so the client receives
the error message first and then the close.

## Connection rules

- The server closes the socket with 4401 when the user deletes their account, or signs in to
  an account that exists.
- One socket per user. A new connection closes the old one with code **4000**
  (`replaced by a new connection`) and removes the user from the queue.
- Disconnecting leaves the queue.
- A user is in at most one queue, and is never matched with themselves or with anyone
  blocked in either direction.
