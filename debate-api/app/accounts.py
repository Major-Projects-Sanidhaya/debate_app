"""Linking a sign-in to a user, merging a guest into an account, and deletion.

A user is an account. It has any number of devices (user_devices) and at most one
sign-in per provider (user_identities). One without a sign-in is a guest.

Users that are merged or deleted stay as empty rows: matches, reports and
moderation events point at them.
"""

import hashlib
import hmac
import uuid

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity import Identity
from app.models import (
    BannedCredential,
    Block,
    FactCheck,
    Match,
    ModerationEvent,
    Report,
    TranscriptAnalysis,
    User,
    UserDevice,
    UserIdentity,
)
from app.retention import purge_matches


class LinkRefused(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail


def credential_hash(secret: str, kind: str, value: str) -> str:
    return hmac.new(secret.encode(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


async def is_banned(session: AsyncSession, secret: str, kind: str, value: str) -> bool:
    """Whether this device or sign-in belonged to a banned account that was deleted."""
    return (
        await session.get(BannedCredential, credential_hash(secret, kind, value)) is not None
    )


async def _lock_users(session: AsyncSession, *ids: uuid.UUID) -> dict[uuid.UUID, User]:
    """In id order, so two merges can't deadlock. NO KEY: other requests may still
    insert rows that reference these users while they hold a match lock."""
    users = await session.scalars(
        select(User)
        .where(User.id.in_(ids))
        .order_by(User.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return {u.id: u for u in users}


async def link_identity(
    session: AsyncSession,
    user_id: uuid.UUID,
    identity: Identity,
    refresh_token: str | None,
    secret: str,
) -> uuid.UUID:
    """Attach the sign-in to this user, or move this guest into the account that
    already has it. Returns the resulting user's id. The caller commits."""
    # One at a time per sign-in: two devices may use it for the first time together.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"{identity.provider}:{identity.subject}"},
    )
    if await is_banned(session, secret, identity.provider, identity.subject):
        raise LinkRefused(403, "that account is suspended")
    existing = await session.get(UserIdentity, (identity.provider, identity.subject))
    owner_id = existing.user_id if existing else user_id
    users = await _lock_users(session, user_id, owner_id)
    if not all(u.active for u in users.values()):
        raise LinkRefused(401, "unknown user")
    if users[owner_id].banned:
        raise LinkRefused(403, "that account is suspended")

    if existing is None:
        taken = await session.scalar(
            select(UserIdentity).where(
                UserIdentity.user_id == user_id, UserIdentity.provider == identity.provider
            )
        )
        if taken is not None:
            raise LinkRefused(409, "this account already has another sign-in of this kind")
        session.add(
            UserIdentity(
                provider=identity.provider,
                subject=identity.subject,
                user_id=user_id,
                client_id=identity.client_id,
                refresh_token=refresh_token,
            )
        )
        return user_id

    if refresh_token:
        existing.refresh_token = refresh_token
        existing.client_id = identity.client_id
    if owner_id != user_id:
        if await session.scalar(select(UserIdentity).where(UserIdentity.user_id == user_id)):
            raise LinkRefused(409, "that sign-in belongs to another account")
        await _merge(session, users[user_id], users[owner_id])
    return owner_id


async def _merge(session: AsyncSession, guest: User, account: User) -> None:
    def move(column):
        return update(column.class_).where(column == guest.id).values({column: account.id})

    def between(a, b):
        return or_(
            and_(a == guest.id, b == account.id), and_(a == account.id, b == guest.id)
        )

    # One person who debated themselves on two devices keeps the debate once, as pro.
    await session.execute(
        update(Match)
        .where(between(Match.user_pro, Match.user_con))
        .values(con_removed_at=func.coalesce(Match.con_removed_at, func.now()))
    )
    await session.execute(delete(Report).where(between(Report.reporter_id, Report.reported_id)))
    await session.execute(delete(Block).where(between(Block.blocker_id, Block.blocked_id)))
    for column in (
        Match.user_pro,
        Match.user_con,
        Report.reporter_id,
        Report.reported_id,
        ModerationEvent.user_id,
        FactCheck.requested_by,
        TranscriptAnalysis.requested_by,
        UserDevice.user_id,
    ):
        await session.execute(move(column))

    blocks = list(await session.scalars(select(Block).where(_involves(guest.id))))
    for block in blocks:
        pair = {
            "blocker_id": account.id if block.blocker_id == guest.id else block.blocker_id,
            "blocked_id": account.id if block.blocked_id == guest.id else block.blocked_id,
        }
        await session.execute(pg_insert(Block).values(**pair).on_conflict_do_nothing())
    await session.execute(delete(Block).where(_involves(guest.id)))

    account.flagged = account.flagged or guest.flagged
    guest.merged_into = account.id


def _involves(user_id: uuid.UUID):
    return or_(Block.blocker_id == user_id, Block.blocked_id == user_id)


async def delete_user(session: AsyncSession, user_id: uuid.UUID, secret: str) -> bool:
    """Erase everything about the user but an empty row. False if already gone.
    The caller commits."""
    user = (await _lock_users(session, user_id)).get(user_id)
    if user is None or not user.active:
        return False

    # The whole transcript goes, for the opponent too: it is this user's speech.
    matches = list(
        await session.scalars(
            select(Match.id)
            .where(or_(Match.user_pro == user_id, Match.user_con == user_id))
            .order_by(Match.id)
            .with_for_update()
        )
    )
    await purge_matches(session, matches)
    await session.execute(
        update(Match)
        .where(Match.id.in_(matches), Match.ended_at.is_(None))
        .values(ended_at=func.now())
    )

    # Safety records stay, without the user's words. The law may require keeping
    # evidence in child-safety cases.
    await session.execute(
        update(ModerationEvent)
        .where(ModerationEvent.user_id == user_id, ModerationEvent.category != "minor_safety")
        .values(excerpt="")
    )
    await session.execute(
        update(Report).where(Report.reporter_id == user_id).values(details=None)
    )
    await session.execute(delete(Block).where(_involves(user_id)))

    credentials = [
        ("device", d)
        for d in await session.scalars(
            select(UserDevice.device_id).where(UserDevice.user_id == user_id)
        )
    ]
    identities = await session.execute(
        select(UserIdentity.provider, UserIdentity.subject).where(UserIdentity.user_id == user_id)
    )
    credentials += [(provider, subject) for provider, subject in identities]
    if user.banned:  # or deleting the account would lift the ban
        for kind, value in credentials:
            await session.execute(
                pg_insert(BannedCredential)
                .values(hash=credential_hash(secret, kind, value), user_id=user_id)
                .on_conflict_do_nothing()
            )
    await session.execute(delete(UserIdentity).where(UserIdentity.user_id == user_id))
    await session.execute(delete(UserDevice).where(UserDevice.user_id == user_id))
    user.deleted_at = func.now()
    return True


async def sync_blocks(session: AsyncSession, redis, gone: uuid.UUID, now: uuid.UUID | None) -> None:
    """Bring the matchmaker's block sets in line after `gone` was merged into `now`,
    or deleted. The sets of people who blocked `gone` keep a dead id, which is
    harmless: nobody has it any more."""
    if now is not None:
        blocks = (
            await session.execute(
                select(Block.blocker_id, Block.blocked_id).where(_involves(now))
            )
        ).all()
        for blocker, blocked in blocks:
            await redis.sadd(f"blocks:{blocker}", str(blocked))
    await redis.delete(f"blocks:{gone}")
