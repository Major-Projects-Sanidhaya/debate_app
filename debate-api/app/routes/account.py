"""Optional sign-in, sign-out and account deletion. Contract: contracts/rest.md."""

import uuid
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import LinkRefused, delete_user, link_identity, sync_blocks
from app.auth import get_current_user, get_session, mint_token
from app.identity import IdentityService, SignInError, SignInUnavailable
from app.models import User, UserDevice, UserIdentity
from app.routes.auth_routes import DeviceAuthOut

logger = structlog.get_logger(__name__)

router = APIRouter()


class SignInIn(BaseModel):
    provider: Literal["apple", "google"]
    id_token: str = Field(min_length=1, max_length=10_000)
    nonce: str | None = Field(default=None, max_length=255)
    authorization_code: str | None = Field(default=None, max_length=2_000)
    redirect_uri: str | None = Field(default=None, max_length=2_000)


class DeviceIn(BaseModel):
    device_id: str = Field(min_length=1, max_length=255)


class MeOut(BaseModel):
    user_id: uuid.UUID
    providers: list[str]


async def _leave_matchmaking(request: Request, user_id: uuid.UUID) -> None:
    """The user id is about to go away: no match may be made with it any more."""
    state = request.app.state
    await state.manager.drop(str(user_id), state.matchmaker)


@router.get("/me")
async def me(
    session: AsyncSession = Depends(get_session), user: User = Depends(get_current_user)
) -> MeOut:
    providers = await session.scalars(
        select(UserIdentity.provider)
        .where(UserIdentity.user_id == user.id)
        .order_by(UserIdentity.provider)
    )
    return MeOut(user_id=user.id, providers=list(providers))


@router.post("/auth/sign-in")
async def sign_in(
    body: SignInIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(get_current_user),
) -> DeviceAuthOut:
    state = request.app.state
    identities: IdentityService = state.identities
    user_id = user.id
    await session.rollback()  # don't hold a connection during the calls below
    try:
        identity = await identities.verify(body.provider, body.id_token, body.nonce)
    except SignInUnavailable as exc:
        logger.error("sign_in_unavailable", provider=body.provider, error=str(exc))
        raise HTTPException(status_code=503, detail="sign-in is not available") from exc
    except SignInError as exc:
        logger.warning("sign_in_rejected", provider=body.provider, error=str(exc))
        raise HTTPException(status_code=400, detail="sign-in could not be verified") from exc
    refresh_token = None
    if identity.provider == "apple" and body.authorization_code:
        refresh_token = await identities.apple_refresh_token(
            body.authorization_code, identity.client_id, body.redirect_uri
        )

    secret = state.settings.jwt_secret
    try:
        account_id = await link_identity(session, user_id, identity, refresh_token, secret)
    except LinkRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    await session.commit()
    if account_id != user_id:
        await _leave_matchmaking(request, user_id)
        await sync_blocks(session, state.redis, user_id, account_id)
    logger.info(
        "signed_in", user_id=str(account_id), provider=identity.provider,
        merged_from=str(user_id) if account_id != user_id else None,
    )
    return DeviceAuthOut(token=mint_token(account_id, secret), user_id=str(account_id))


@router.post("/auth/sign-out", status_code=204)
async def sign_out(body: DeviceIn, session: AsyncSession = Depends(get_session)) -> Response:
    device = await session.get(UserDevice, body.device_id)
    if device is None:
        return Response(status_code=204)
    user = await session.get(User, device.user_id)
    assert user is not None  # foreign key
    if user.banned:
        raise HTTPException(status_code=403, detail="account_suspended")
    linked = select(UserIdentity).where(UserIdentity.user_id == user.id)
    if not await session.scalar(linked):
        # A guest has no other way back to their history.
        raise HTTPException(status_code=409, detail="not signed in")
    await session.delete(device)
    await session.commit()
    logger.info("signed_out", user_id=str(user.id))
    return Response(status_code=204)


@router.post("/auth/delete-account", status_code=204)
async def delete_account(
    body: DeviceIn, request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    """Takes the device id instead of a token, because a suspended user can't get one."""
    state = request.app.state
    device = await session.get(UserDevice, body.device_id)
    if device is None:
        return Response(status_code=204)
    user_id = device.user_id
    apple = await session.scalar(
        select(UserIdentity).where(
            UserIdentity.user_id == user_id,
            UserIdentity.provider == "apple",
            UserIdentity.refresh_token.is_not(None),
        )
    )
    token = (apple.refresh_token, apple.client_id) if apple else None
    await session.rollback()  # don't hold a connection during the call below
    if token:
        await state.identities.revoke_apple(*token)
    await _leave_matchmaking(request, user_id)

    deleted = await delete_user(session, user_id, state.settings.jwt_secret)
    await session.commit()
    if deleted:
        await sync_blocks(session, state.redis, user_id, None)
        logger.info("account_deleted", user_id=str(user_id))
    return Response(status_code=204)
