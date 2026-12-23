"""Our own metrics, served by /metrics next to the HTTP ones.

Labels take a handful of fixed values. Never label by user, match or topic: every
combination is a separate series, and Grafana Cloud's free plan has 10,000.
"""

from prometheus_client import Counter, Gauge, Histogram

QUEUE_WAIT = Histogram(
    "debate_queue_wait_seconds",
    "Time from joining the queue to match_found, per matched user",
    buckets=(0.5, 1, 5, 10, 20, 30, 60, 120, 300, 600),
)
MATCHES_CREATED = Counter("debate_matches_created", "Matches made", ["fact_check_mode"])
QUEUE_ABANDONS = Counter(
    "debate_queue_abandons", "Users who left the queue without a match", ["reason"]
)
ANALYSIS_JOBS = Counter("debate_analysis_jobs", "Finished fallacy analyses", ["outcome"])
ROOMS_WITHOUT_AGENT = Gauge(
    "debate_rooms_without_agent",
    "Rooms with a debater but no debate-agent for at least 30 seconds",
)

# Start every series at 0, or increase() misses its first event.
for _mode in ("on_demand", "auto"):
    MATCHES_CREATED.labels(_mode)
for _reason in ("cancel", "disconnect"):
    QUEUE_ABANDONS.labels(_reason)
for _outcome in ("done", "failed", "timeout", "cancelled"):
    ANALYSIS_JOBS.labels(_outcome)
