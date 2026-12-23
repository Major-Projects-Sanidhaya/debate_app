# LiveKit room, metadata and tokens (debate-api → debate-agent, clients)

## Room

debate-api creates the room at match time, before it sends `match_found`:

- name: `match_<match_id>`
- empty timeout: 300 seconds
- metadata: the JSON string below

```json
{
  "match_id": "<uuid>",
  "topic_id": 1,
  "topic": "Gun control",
  "fact_check_mode": "on_demand",
  "user_pro": "<uuid>",
  "user_con": "<uuid>"
}
```

All six keys are always present. `topic` is the title, `topic_id` is an integer, and
`fact_check_mode` is the resolved mode.

**Creation is best-effort.** If it fails, or the room already exists, debate-api logs
it and still sends `match_found`. The agent must therefore tolerate missing metadata.
When metadata is absent, is not a JSON object, lacks a key or has an unknown mode, the
agent falls back as a whole to: `match_id` from the room name, `topic_id` null, `topic`
`"unknown"`, `fact_check_mode` `"on_demand"`, and no user ids.

**Deletion** happens only through moderation (a `severe` event, or an `underage` /
`sexual_content` report). Clients see a `ROOM_DELETED` disconnect reason, and
debate-mobile shows that as "ended by moderation". `POST /matches/{id}/end` does not
delete the room.

## Participants

| | Debater | Agent |
|---|---|---|
| identity | the user id | `fc-agent` |
| name | `"pro"` or `"con"` | `Fact Checker` |
| visible | yes | no (hidden) |
| can publish | tracks and data | data only |

Debater tokens are LiveKit JWTs with a `roomJoin` grant for that one room and a 2 hour
TTL.

The agent works out a speaker's stance from the participant **name**, and falls back to
matching the identity against `user_pro` / `user_con`. Clients filter out the identity
`fc-agent` wherever they list participants.
