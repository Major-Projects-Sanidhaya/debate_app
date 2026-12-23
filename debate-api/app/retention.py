"""Hard deletion of transcripts, verdicts and analyses.

The match row stays (reports and moderation events point at it) and is marked
with purged_at, which hides it from history and makes the intake endpoints drop
anything the agent still sends.
"""

import asyncio
import uuid
from datetime import timedelta

import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import FactCheck, Match, TranscriptAnalysis, TranscriptSegment

logger = structlog.get_logger(__name__)

PURGE_INTERVAL_SECONDS = 3600
BATCH_SIZE = 200


async def purge_matches(session: AsyncSession, match_ids: list[uuid.UUID]) -> None:
    """The caller must hold FOR UPDATE on the match rows, and commits. That lock
    keeps out an intake that is storing rows for the same match."""
    for table in (TranscriptAnalysis, FactCheck, TranscriptSegment):
        await session.execute(delete(table).where(table.match_id.in_(match_ids)))
    await session.execute(
        update(Match).where(Match.id.in_(match_ids)).values(purged_at=func.now())
    )


async def purge_expired(sessionmaker, retention_days: int) -> int:
    """Purge matches past retention, and any that both users removed."""
    due = and_(
        Match.purged_at.is_(None),
        or_(
            func.coalesce(Match.ended_at, Match.started_at)
            < func.now() - timedelta(days=retention_days),
            and_(Match.pro_removed_at.is_not(None), Match.con_removed_at.is_not(None)),
        ),
    )
    total = 0
    while True:
        async with sessionmaker() as session:
            ids = list(
                await session.scalars(
                    select(Match.id).where(due).limit(BATCH_SIZE).with_for_update(skip_locked=True)
                )
            )
            if not ids:
                return total
            await purge_matches(session, ids)
            await session.commit()
            total += len(ids)


async def purge_loop(sessionmaker, retention_days: int) -> None:
    while True:
        try:
            purged = await purge_expired(sessionmaker, retention_days)
            if purged:
                logger.info("transcripts_purged", matches=purged, retention_days=retention_days)
        except Exception:
            logger.exception("transcript_purge_failed")
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)
