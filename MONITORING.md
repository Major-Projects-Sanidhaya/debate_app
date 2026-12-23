# Monitoring

| What | Tells you | Free plan |
|---|---|---|
| Sentry | which errors happen, and where in the code | 5,000 errors a month, 1 user |
| Grafana Cloud | how matchmaking, fact checks, cost and safety are doing; sends the alerts | 10,000 active series, 14 days, 3 users |
| UptimeRobot | that debate-api is unreachable, even if everything else is down too | 50 monitors, one check per 5 minutes |

All three are optional. Without their settings nothing is sent.

## On your Mac

`make monitoring` in debate-infra starts Prometheus (<http://localhost:9090>) and Grafana
(<http://localhost:3000>, folder *Debate*), with the same dashboards and alert rules as in
production. Alerts show at <http://localhost:9090/alerts>; nobody is notified.

## Sentry

1. Create three projects: `debate-api` and `debate-agent` (Python), `debate-mobile` (React Native).
2. Set `SENTRY_DSN` to each project's own DSN: on Railway for the two services, in the EAS
   environment (or `eas.json`) for the app. The app needs a **new native build** the first time,
   because the Sentry package contains native code.
3. For readable stack traces from the app, also set `SENTRY_ORG`, `SENTRY_PROJECT` and
   `SENTRY_AUTH_TOKEN` in EAS. The token is a secret; never commit it.

Every report has the tags `service` and, inside a debate, `match_id`, plus the release: Railway's
commit id for the services, the app version for the app.

**What is left out on purpose.** A report is rebuilt from a short list of fields: error type, stack
trace, tags. No transcript, claim, device id, user, request, local variable or log line. Also no
**error message**, since a database or JSON error can quote what was said. To see the message,
search the Railway logs for the `match_id` at that time. For the same reason the app doesn't report
**native crashes**: Sentry's native SDK sends those itself, with an installation id. Crashes are in
App Store Connect and the Play Console.

A repeated error is sent once per 10 minutes per process (once per start in the app), so that a
failing loop doesn't use up the month. Sentry's event counts are therefore lower than the real ones.

## Grafana Cloud

Grafana Cloud can't reach the agent, which has no public address. A small extra service, Grafana
Alloy, collects the metrics inside Railway's private network and sends them on.

1. In Grafana Cloud, open your stack's **Prometheus** details. Note the remote write URL and the
   user name (a number), and create an access policy token with `metrics:write`, `rules:read` and
   `rules:write`.
2. In the Railway project: **+ New → GitHub Repo**, this repo, root directory
   `debate-infra/monitoring/alloy`, no domain. Variables:

   | Variable | Value |
   |---|---|
   | `API_TARGET` | `<debate-api service>.railway.internal:8080` |
   | `AGENT_TARGET` | `<debate-agent service>.railway.internal:9108` |
   | `GRAFANA_CLOUD_URL` | the remote write URL, ending in `/api/prom/push` |
   | `GRAFANA_CLOUD_USER` | the user name |
   | `GRAFANA_CLOUD_TOKEN` | the token |

   Set `PORT=8080` on debate-api, so that its port is fixed. Railway environments created before
   16 October 2025 have an IPv6-only private network, where debate-api can't be reached because it
   listens on IPv4. Create a new environment, or change `--host 0.0.0.0` to `--host ::` in
   `debate-api/docker-entrypoint.sh`.
3. In Grafana, **Explore**: `up` shows `debate-api` and `debate-agent`, both 1.
4. Dashboards: **Dashboards → New → Import** for each file in
   `debate-infra/monitoring/grafana/dashboards/`, then pick your Prometheus data source at the top.
5. Alert rules, from `debate-infra/monitoring`. The address is the remote write URL without
   `/api/prom/push`:

   ```sh
   docker run --rm -v "$PWD:/m" grafana/mimirtool rules load /m/alerts.yml \
     --address=<address> --id=<user name> --key=<token>
   ```

   Run it again after changing the file. They appear under **Alerting → Alert rules**.
6. **Alerting → Contact points**: add your email. Then make it the default in **Notification
   policies**. Without this the alerts fire but nobody hears of it.

Keep one replica of each service, or give Alloy one target per replica. Behind a single address,
each scrape reaches a different replica and the counters jump.

**Staying free.** Both services together have a few hundred series. Labels only take values from
short fixed lists. Never add a user, match, topic or claim as a label. Alloy scrapes once a minute,
which is what the free plan includes.

## UptimeRobot

Add an **HTTP(s)** monitor for `https://<debate-api domain>/healthz`, every 5 minutes, and an
alert contact. `/healthz` answers 200, or 503 when Postgres or Redis is unreachable. The free plan
checks with `HEAD`, which works.

It is the only check that still works when Railway or Alloy is down. An outage shorter than 5
minutes can go unnoticed.

## Daily LLM budget

`LLM_DAILY_BUDGET_USD` on debate-agent caps the estimated spend per UTC day, over all rooms and
workers. Once reached, nuance checks are refused with a message; quick checks and moderation go on,
so the day's total can still end above the budget.

It does not see:

- models without a price in `debate-agent/pipeline/pricing.py`, which includes **all Gemini and Grok
  models**. The agent logs `llm_budget_blind` for these, and the cost dashboard counts the calls;
- debate-api's fallacy analysis, limited by `ANALYSIS_DAILY_LIMIT` per user;
- Deepgram. The cost dashboard shows its minutes.

For a hard limit, also set a spend limit in the Claude Console.

## When an alert fires

The rules are in [debate-infra/monitoring/alerts.yml](debate-infra/monitoring/alerts.yml).

### ApiDown

*debate-api hasn't answered a metric scrape for 2 minutes.*

1. Open `https://<domain>/healthz`. If it answers 200, only monitoring is broken: check the Alloy
   service and `API_TARGET`.
2. On 503, Postgres or Redis is down. Look at both in Railway; the API log says `healthz_failed`.
3. No answer: look at the last deploy. `fatal_config_error` in the log names a wrong setting,
   and an error from `alembic` means a failed migration. Roll back to the previous deploy.

Debates in progress go on without the API, but their transcripts, verdicts and moderation events
can be lost, and nobody can be matched.

### ApiErrorRateHigh

*Over 10 minutes, more than 5% of requests failed with a 5xx, and at least 3 of them.*

1. Sentry, project `debate-api`: the newest error, and its transaction, which is the route.
2. Did it start with a deploy? Roll back first, look into it afterwards.
3. No deploy: check Postgres (connections, disk) and Redis (memory) in Railway.
4. `livekit` in the stack trace: see the LiveKit Cloud status page and your plan's limits.

### RoomWithoutAgent

*For 30 seconds, a debater has been in a room without debate-agent. That debate has no fact checks
and **no moderation**.* The alert arrives up to about two minutes after that.

1. Is debate-agent running in Railway? Restart it if not. It rejoins only new debates.
2. Its log should say `registered worker`. If not, `LIVEKIT_URL` or the keys are wrong, or belong to
   another project than debate-api's.
3. Registered, but no `received job request`: the worker is overloaded and declines jobs. Look at its
   CPU and memory in Railway and at *Rooms the agent is in*, then add resources.
4. If it can't be fixed soon, stop debate-api, so that no unmoderated debates start.

*Rooms without agent* shows "unknown" when debate-api can't ask LiveKit; look for
`room_check_failed`. The alert can't fire then.

### FactCheckSlow

*Over 15 minutes, the slowest 5% of quick or nuance checks took more than 45 seconds, with at least
5 checks.*

1. The *fact checks* dashboard: which kind, and are many `failed`? Failures count with the time
   they took.
2. Check the status page of the LLM provider. Slow for them means slow for us; wait.
3. In the agent's log, `verification_failed` and `extraction_failed` say why. Rate limits mean a
   higher tier is needed.
4. Did you change a model or a prompt? Go back to the previous one.

A nuance check may take up to 60 seconds plus the search for claims, so a few slow ones are normal.
If this fires for nuance while everybody is content, raise the number in the rule.

### LlmBudgetReached

*Today's estimated LLM spend has reached `LLM_DAILY_BUDGET_USD`. Nuance checks are off until
midnight UTC.*

1. The *cost* dashboard: did matches grow as well? Then this is success; raise the budget and
   redeploy the agent. That ends debates which last longer than 5 more minutes.
2. Cost grew without matches: *cost by model* and *tokens by type* show where. Look for a changed
   model or prompt, or for one user's many requests in the log (`fact_check_request`).
3. Compare with the Claude Console. The estimate uses list prices.
