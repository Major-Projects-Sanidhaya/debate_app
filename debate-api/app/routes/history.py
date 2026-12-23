"""A user's debate history: list, transcript with verdicts, removal, analysis.

Contract: contracts/rest.md. A match that moderation ended, that the caller
removed, or whose transcript was purged is a 404, like one that never existed.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.runner import STALE_AFTER
from app.auth import get_current_user, get_session
from app.models import FactCheck, Match, Topic, TranscriptAnalysis, TranscriptSegment, User
from app.retention import purge_matches

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/me/debates")

Stance = Literal["pro", "con"]
AnalysisStatus = Literal["none", "pending", "done", "failed"]

# Someone who loses their connection never calls /end. Without new speech for
# this long, the debate counts as over.
ABANDONED_AFTER = timedelta(minutes=10)


class TopicOut(BaseModel):
    id: int
    title: str


class DebateOut(BaseModel):
    match_id: uuid.UUID
    topic: TopicOut
    your_stance: Stance
    started_at: datetime
    ended_at: datetime | None
    segment_count: int
    fact_check_count: int
    analysis_status: AnalysisStatus


class DebatePage(BaseModel):
    debates: list[DebateOut]
    next_before: uuid.UUID | None


class SegmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    stance: Stance
    text: str
    start_ms: int
    end_ms: int


class FactCheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    after_seq: int | None = None
    speaker_stance: Stance
    mode: str
    depth: str
    claim: str
    verdict: str
    confidence: str
    summary: str
    sources: list[dict[str, str]]
    explanation: str | None
    key_points: list[str] | None


class DebateDetail(DebateOut):
    segments: list[SegmentOut]
    fact_checks: list[FactCheckOut]


class AnalysisOut(BaseModel):
    status: AnalysisStatus
    result: dict[str, Any] | None


def _visible_to(user: User):
    """Matches in this user's history."""
    return and_(
        or_(
            and_(Match.user_pro == user.id, Match.pro_removed_at.is_(None)),
            and_(Match.user_con == user.id, Match.con_removed_at.is_(None)),
        ),
        Match.ended_reason.is_distinct_from("moderation"),
        Match.purged_at.is_(None),
    )


def _debates(user: User):
    """One row per visible match, with what DebateOut needs."""

    def count_of(table):
        return (
            select(func.count())
            .select_from(table)
            .where(table.match_id == Match.id)
            .scalar_subquery()
        )

    return (
        select(
            Match,
            Topic,
            TranscriptAnalysis,
            count_of(TranscriptSegment),
            count_of(FactCheck),
        )
        .join(Topic, Topic.id == Match.topic_id)
        .outerjoin(TranscriptAnalysis, TranscriptAnalysis.match_id == Match.id)
        .where(_visible_to(user))
    )


def _status(analysis: TranscriptAnalysis | None) -> AnalysisStatus:
    if analysis is None:
        return "none"
    if analysis.status == "pending" and datetime.now(UTC) - analysis.requested_at > STALE_AFTER:
        return "failed"
    return cast(AnalysisStatus, analysis.status)


def _debate_fields(user: User, row) -> dict[str, Any]:
    match, topic, analysis, segments, fact_checks = row
    return {
        "match_id": match.id,
        "topic": {"id": topic.id, "title": topic.title},
        "your_stance": "pro" if match.user_pro == user.id else "con",
        "started_at": match.started_at,
        "ended_at": match.ended_at,
        "segment_count": segments,
        "fact_check_count": fact_checks,
        "analysis_status": _status(analysis),
    }


async def _load_visible(
    session: AsyncSession, match_id: uuid.UUID, user: User, *, lock: bool = False
) -> Match:
    query = select(Match).where(Match.id == match_id)
    match = await session.scalar(query.with_for_update() if lock else query)
    if match is None:
        raise HTTPException(status_code=404, detail="match not found")
    if user.id not in (match.user_pro, match.user_con):
        raise HTTPException(status_code=403, detail="not a participant of this match")
    removed_at = match.pro_removed_at if user.id == match.user_pro else match.con_removed_at
    if match.ended_reason == "moderation" or match.purged_at or removed_at:
        raise HTTPException(status_code=404, detail="match not found")
    return match


def _place(
    fact_checks: list[FactCheck], segments: list[TranscriptSegment]
) -> list[FactCheckOut]:
    """Set after_seq: the claim speaker's last segment stored when the verdict
    came. "Go deeper" comes later, so it goes with the first check of its claim."""
    placed: dict[tuple[str, str], int | None] = {}
    out = []
    for check in fact_checks:
        key = (check.speaker_stance, check.claim)
        if key not in placed:
            placed[key] = max(
                (
                    s.seq
                    for s in segments
                    # A verdict's time is cut to the whole second.
                    if s.stance == check.speaker_stance
                    and s.created_at < check.created_at + timedelta(seconds=1)
                ),
                default=None,
            )
        item = FactCheckOut.model_validate(check)
        item.after_seq = placed[key]
        out.append(item)
    return out


@router.get("")
async def list_debates(
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> DebatePage:
    query = _debates(user).order_by(Match.started_at.desc(), Match.id.desc()).limit(limit + 1)
    if before is not None:
        # Looked up even if removed since, so paging survives a delete.
        cursor = select(Match.started_at, Match.id).where(
            Match.id == before, or_(Match.user_pro == user.id, Match.user_con == user.id)
        )
        position = (await session.execute(cursor)).one_or_none()
        if position is None:
            raise HTTPException(status_code=404, detail="match not found")
        query = query.where(tuple_(Match.started_at, Match.id) < tuple_(*position))
    rows = (await session.execute(query)).all()
    debates = [DebateOut(**_debate_fields(user, row)) for row in rows[:limit]]
    return DebatePage(
        debates=debates, next_before=debates[-1].match_id if len(rows) > limit else None
    )


@router.get("/{match_id}")
async def get_debate(
    match_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> DebateDetail:
    await _load_visible(session, match_id, user)
    row = (await session.execute(_debates(user).where(Match.id == match_id))).one_or_none()
    if row is None:  # removed or purged since the line above
        raise HTTPException(status_code=404, detail="match not found")
    segments = list(
        await session.scalars(
            select(TranscriptSegment)
            .where(TranscriptSegment.match_id == match_id)
            .order_by(TranscriptSegment.seq)
        )
    )
    fact_checks = list(
        await session.scalars(
            select(FactCheck)
            .where(FactCheck.match_id == match_id)
            .order_by(FactCheck.created_at, FactCheck.id)
        )
    )
    return DebateDetail(
        **_debate_fields(user, row),
        segments=[SegmentOut.model_validate(s) for s in segments],
        fact_checks=_place(fact_checks, segments),
    )


@router.delete("/{match_id}", status_code=204)
async def remove_debate(
    match_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> Response:
    match = await session.scalar(select(Match).where(Match.id == match_id).with_for_update())
    if match is None:
        raise HTTPException(status_code=404, detail="match not found")
    if user.id not in (match.user_pro, match.user_con):
        raise HTTPException(status_code=403, detail="not a participant of this match")
    if match.ended_reason == "moderation":
        raise HTTPException(status_code=404, detail="match not found")

    mine = Match.pro_removed_at if user.id == match.user_pro else Match.con_removed_at
    await session.execute(
        update(Match).where(Match.id == match_id).values({mine: func.coalesce(mine, func.now())})
    )
    await session.refresh(match)
    if match.pro_removed_at and match.con_removed_at and match.purged_at is None:
        await purge_matches(session, [match_id])
        logger.info("transcripts_purged", match_id=str(match_id), reason="both_removed")
    await session.commit()
    return Response(status_code=204)


@router.get("/{match_id}/analysis")
async def get_analysis(
    match_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> AnalysisOut:
    await _load_visible(session, match_id, user)
    analysis = await session.get(TranscriptAnalysis, match_id)
    return AnalysisOut(status=_status(analysis), result=analysis.result if analysis else None)


@router.post("/{match_id}/analysis", status_code=202)
async def start_analysis(
    match_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> AnalysisOut:
    # The lock makes two simultaneous starts, one per participant, take turns.
    match = await _load_visible(session, match_id, user, lock=True)
    existing = await session.get(TranscriptAnalysis, match_id)
    status = _status(existing)
    if existing is not None and status in ("pending", "done"):
        return AnalysisOut(status=status, result=existing.result)

    runner = request.app.state.analysis
    if runner is None:
        raise HTTPException(status_code=503, detail="analysis is not available")
    last_speech = await session.scalar(
        select(func.max(TranscriptSegment.created_at)).where(
            TranscriptSegment.match_id == match_id
        )
    )
    if last_speech is None:
        raise HTTPException(status_code=409, detail="this debate has no transcript")
    now = datetime.now(UTC)
    if match.ended_at is None and now - last_speech < ABANDONED_AFTER:
        raise HTTPException(status_code=409, detail="this debate is still going on")

    limit = request.app.state.settings.analysis_daily_limit
    if not await _count_against_daily_limit(request.app.state.redis, user.id, now, limit):
        raise HTTPException(
            status_code=429,
            detail=f"You have used all {limit} fallacy checks for today. Try again tomorrow.",
        )

    fresh = {
        "status": "pending",
        "requested_by": user.id,
        "requested_at": now,
        "finished_at": None,
    }
    await session.execute(
        pg_insert(TranscriptAnalysis)
        .values(match_id=match_id, **fresh)
        .on_conflict_do_update(index_elements=["match_id"], set_=fresh)
    )
    await session.commit()
    runner.submit(match_id, now)
    logger.info("analysis_started", match_id=str(match_id), requested_by=str(user.id))
    return AnalysisOut(status="pending", result=None)


async def _count_against_daily_limit(redis, user_id: uuid.UUID, now: datetime, limit: int) -> bool:
    key = f"analysis_daily:{user_id}:{now:%Y-%m-%d}"
    async with redis.pipeline(transaction=True) as pipe:
        used, _ = await pipe.incr(key).expire(key, 24 * 3600).execute()
    return used <= limit
