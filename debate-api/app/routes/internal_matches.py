"""Internal persistence intake from debate-agent: transcript batches and verdicts.

Contract: contracts/internal.md. Both endpoints are idempotent because the
agent retries, and both accept a match that has already ended: the last flush
arrives after /end. Once the users have deleted a transcript, late data is dropped.
"""

import secrets
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_session
from app.db import rowcount
from app.models import FactCheck, Match, TranscriptSegment, User

logger = structlog.get_logger(__name__)

PG_INT_MAX = 2**31 - 1
PgInt = Annotated[int, Field(ge=0, le=PG_INT_MAX)]
Stance = Literal["pro", "con"]


async def require_internal_key(
    request: Request, x_internal_key: str | None = Header(default=None)
) -> None:
    expected = request.app.state.settings.internal_api_key
    if not secrets.compare_digest((x_internal_key or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid internal key")


router = APIRouter(
    prefix="/internal/matches/{match_id}", dependencies=[Depends(require_internal_key)]
)


class SegmentIn(BaseModel):
    seq: PgInt
    stance: Stance
    text: str = Field(min_length=1)
    start_ms: PgInt
    end_ms: PgInt


class TranscriptIn(BaseModel):
    segments: list[SegmentIn] = Field(min_length=1, max_length=500)


class SourceIn(BaseModel):
    title: str
    url: str


class FactCheckIn(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    requested_by: uuid.UUID | None
    mode: Literal["on_demand", "auto"]
    speaker_stance: Stance
    claim: str
    verdict: Literal["true", "false", "misleading", "unverifiable"]
    confidence: Literal["high", "medium", "low"]
    summary: str
    sources: list[SourceIn]
    # Defaults keep an agent that predates nuance working.
    depth: Literal["quick", "nuance"] = "quick"
    explanation: str | None = None
    key_points: list[str] | None = None
    usage: dict[str, Any] | None
    estimated_cost_usd: Annotated[Decimal, Field(ge=0, lt=10_000)] | None
    ts: PgInt


async def _load_match(session: AsyncSession, match_id: uuid.UUID) -> Match:
    # The lock waits for a purge in progress; other inserts are not blocked.
    match = await session.scalar(
        select(Match).where(Match.id == match_id).with_for_update(read=True, key_share=True)
    )
    if match is None:
        raise HTTPException(status_code=404, detail="match not found")
    return match


@router.post("/transcript", status_code=204)
async def store_transcript(
    match_id: uuid.UUID, body: TranscriptIn, session: AsyncSession = Depends(get_session)
) -> Response:
    match = await _load_match(session, match_id)
    if match.purged_at is not None:
        return Response(status_code=204)
    # One row per seq: Postgres rejects an upsert that touches a row twice.
    rows = {s.seq: {"match_id": match_id, **s.model_dump()} for s in body.segments}
    insert = pg_insert(TranscriptSegment).values(list(rows.values()))
    await session.execute(
        insert.on_conflict_do_update(
            index_elements=["match_id", "seq"],
            set_={c: insert.excluded[c] for c in ("stance", "text", "start_ms", "end_ms")},
        )
    )
    await session.commit()
    logger.info("transcript_stored", match_id=str(match_id), segments=len(rows))
    return Response(status_code=204)


@router.post("/fact-checks", status_code=204)
async def store_fact_check(
    match_id: uuid.UUID, body: FactCheckIn, session: AsyncSession = Depends(get_session)
) -> Response:
    match = await _load_match(session, match_id)
    requested_by = body.requested_by
    if requested_by not in (None, match.user_pro, match.user_con):
        # They may have signed in since, which moved the match to their account.
        requested_by = await session.scalar(
            select(User.merged_into).where(User.id == requested_by)
        )
        if requested_by not in (match.user_pro, match.user_con):
            requested_by = None
    if body.requested_by is not None and requested_by is None:
        raise HTTPException(status_code=422, detail="requested_by is not in this match")
    if match.purged_at is not None:
        return Response(status_code=204)

    result = await session.execute(
        pg_insert(FactCheck)
        .values(
            match_id=match_id,
            created_at=datetime.fromtimestamp(body.ts, tz=UTC),
            requested_by=requested_by,
            **body.model_dump(exclude={"ts", "requested_by"}),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await session.commit()
    logger.info(
        "fact_check_stored",
        match_id=str(match_id),
        request_id=str(body.request_id),
        created=bool(rowcount(result)),
    )
    return Response(status_code=204)
