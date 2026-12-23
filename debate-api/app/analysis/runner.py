import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import func, select, update

from app.analysis.analyzer import AnalysisError, Analyzer
from app.analysis.schema import Line
from app.metrics import ANALYSIS_JOBS
from app.models import Match, Topic, TranscriptAnalysis, TranscriptSegment

logger = structlog.get_logger(__name__)

RUN_TIMEOUT_SECONDS = 300
# A run that outlived its timeout by this much died with its process.
STALE_AFTER = timedelta(seconds=2 * RUN_TIMEOUT_SECONDS)
# The agent's last transcript batch arrives a moment after the match ends.
SETTLE_SECONDS = 10


async def run_analysis(
    sessionmaker,
    analyzer: Analyzer,
    match_id: uuid.UUID,
    requested_at: datetime,
    *,
    settle_seconds: float = SETTLE_SECONDS,
) -> None:
    """Analyze one match and store the outcome.

    requested_at identifies the run: if the row was purged or taken over by a
    newer run in the meantime, the outcome is discarded.
    """
    log = logger.bind(match_id=str(match_id))
    values: dict = {"status": "failed"}
    outcome = "cancelled"
    try:
        async with asyncio.timeout(RUN_TIMEOUT_SECONDS):
            async with sessionmaker() as session:
                topic, ended_at = (
                    await session.execute(
                        select(Topic.title, Match.ended_at)
                        .join(Topic, Topic.id == Match.topic_id)
                        .where(Match.id == match_id)
                    )
                ).one()
            if ended_at is not None:
                age = (datetime.now(UTC) - ended_at).total_seconds()
                await asyncio.sleep(max(0.0, settle_seconds - age))
            async with sessionmaker() as session:
                rows = await session.execute(
                    select(TranscriptSegment.seq, TranscriptSegment.stance, TranscriptSegment.text)
                    .where(TranscriptSegment.match_id == match_id)
                    .order_by(TranscriptSegment.seq)
                )
                lines = [Line(*row) for row in rows]
            if not lines:  # purged while waiting
                raise AnalysisError("no transcript")
            analysis = await analyzer.analyze(topic, lines)
        values = {
            "status": "done",
            "model": analysis.model,
            "result": analysis.result.model_dump(),
            "usage": analysis.usage,
        }
        outcome = "done"
        log.info(
            "analysis_complete",
            model=analysis.model,
            findings=len(analysis.result.findings),
            usage=analysis.usage,
        )
    except (AnalysisError, TimeoutError) as exc:
        outcome = "timeout" if isinstance(exc, TimeoutError) else "failed"
        log.error("analysis_failed", error=str(exc) or type(exc).__name__)
    except Exception:
        outcome = "failed"
        log.exception("analysis_failed")
    finally:  # also on cancellation, so a restart doesn't leave it pending
        ANALYSIS_JOBS.labels(outcome).inc()
        async with sessionmaker() as session:
            await session.execute(
                update(TranscriptAnalysis)
                .where(
                    TranscriptAnalysis.match_id == match_id,
                    TranscriptAnalysis.requested_at == requested_at,
                )
                .values(finished_at=func.now(), **values)
            )
            await session.commit()


class AnalysisRunner:
    """Runs analyses as tasks in this process."""

    def __init__(self, sessionmaker, analyzer: Analyzer, *, settle_seconds: float = SETTLE_SECONDS):
        self._sessionmaker = sessionmaker
        self._analyzer = analyzer
        self._settle_seconds = settle_seconds
        self._tasks: set[asyncio.Task] = set()

    def submit(self, match_id: uuid.UUID, requested_at: datetime) -> None:
        task = asyncio.create_task(
            run_analysis(
                self._sessionmaker,
                self._analyzer,
                match_id,
                requested_at,
                settle_seconds=self._settle_seconds,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
