import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import is_banned
from app.auth import get_session, mint_token
from app.db import rowcount
from app.models import User, UserDevice

logger = structlog.get_logger(__name__)

router = APIRouter()


class DeviceAuthIn(BaseModel):
    device_id: str = Field(min_length=1, max_length=255)
    over_18: bool


class DeviceAuthOut(BaseModel):
    token: str
    user_id: str


@router.post("/auth/device", response_model=DeviceAuthOut, status_code=201)
async def auth_device(
    body: DeviceAuthIn, request: Request, session: AsyncSession = Depends(get_session)
) -> DeviceAuthOut:
    if body.over_18 is not True:
        raise HTTPException(status_code=403, detail="must be over 18")

    secret = request.app.state.settings.jwt_secret
    if await is_banned(session, secret, "device", body.device_id):
        raise HTTPException(status_code=403, detail="account_suspended")

    # Idempotent per device_id, race-safe across replicas.
    query = select(User).join(UserDevice).where(UserDevice.device_id == body.device_id)
    user = await session.scalar(query)
    created = False
    if user is None:
        user = User()
        session.add(user)
        await session.flush()
        result = await session.execute(
            pg_insert(UserDevice)
            .values(device_id=body.device_id, user_id=user.id)
            .on_conflict_do_nothing()
        )
        created = rowcount(result) == 1
        if created:
            await session.commit()
        else:  # someone else just created it
            await session.rollback()
            user = await session.scalar(query)
    assert user is not None
    if user.banned:
        raise HTTPException(status_code=403, detail="account_suspended")

    logger.info("device_authed", user_id=str(user.id), created=created)
    token = mint_token(user.id, secret)
    return DeviceAuthOut(token=token, user_id=str(user.id))
