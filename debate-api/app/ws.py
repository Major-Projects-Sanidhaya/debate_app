import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal

import redis.asyncio as aioredis
import structlog
from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from starlette.websockets import WebSocketState

from app.auth import decode_token
from app.livekit_rooms import build_room_metadata, create_match_room
from app.livekit_tokens import mint_livekit_token
from app.matchmaking import Matchmaker, Stance, opposite, resolve_fact_check_mode
from app.metrics import MATCHES_CREATED, QUEUE_ABANDONS, QUEUE_WAIT
from app.models import Match, Topic, User

logger = structlog.get_logger(__name__)

router = APIRouter()

REFRESH_INTERVAL_SECONDS = 60
PING_INTERVAL_SECONDS = 15
SUBSCRIBE_TIMEOUT_SECONDS = 10
CHANNEL_PREFIX = "ws:"
KEEPALIVE_CHANNEL = "ws-keepalive"
REPLACED = "replaced by a new connection"


class JoinMessage(BaseModel):
    type: Literal["join"]
    topic_id: int
    stance: Literal["pro", "con"]
    fact_check_mode: Literal["on_demand", "auto"]


class CancelMessage(BaseModel):
    type: Literal["cancel"]


@dataclass(eq=False)
class _Connection:
    ws: WebSocket
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    announced: bool = False  # our own announcement has come back from Redis
    queued_at: float | None = None  # monotonic; for the queue metrics

    def abandon_queue(self, reason: str) -> None:
        if self.queued_at is not None:
            self.queued_at = None
            QUEUE_ABANDONS.labels(reason).inc()


class ConnectionManager:
    """Delivers messages to users' sockets, whichever replica holds them.

    Every connected user has a Redis pub/sub channel, ws:{user_id}, that their
    replica is subscribed to. Everything meant for a user goes through it, also
    when the socket is local. All subscriptions share one Redis connection.

    One socket per user, across replicas: a new connection is announced on the
    channel, and whoever holds an older one closes it. Redis delivers a
    channel's messages in one order, so of two simultaneous connections exactly
    one survives: the one announced last.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._pubsub = redis.pubsub()
        self._reader: asyncio.Task | None = None
        self._subscribe_lock = asyncio.Lock()
        self._acks: dict[str, asyncio.Future] = {}
        self._connections: dict[str, _Connection] = {}
        self._refresh_tasks: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    async def aclose(self) -> None:
        if self._tasks:  # sockets that just closed are still leaving the queue
            await asyncio.wait(self._tasks, timeout=5)
        tasks = [*self._tasks, *self._refresh_tasks.values()]
        if self._reader is not None:
            tasks.append(self._reader)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._pubsub.aclose()

    async def connect(self, user_id: str, ws: WebSocket, matchmaker: Matchmaker) -> None:
        old = self._connections.get(user_id)
        conn = self._connections[user_id] = _Connection(ws)
        self.cancel_refresh(user_id)
        if old is not None:
            old.abandon_queue("disconnect")
            self._spawn(self._close_socket(old.ws, 4000, REPLACED))
        await self._subscribe(user_id)
        await self._publish(user_id, {"op": "announce", "connection": conn.id})
        await matchmaker.leave(user_id)

    async def disconnect(self, user_id: str, ws: WebSocket, matchmaker: Matchmaker) -> None:
        """A no-op if the socket was replaced, so a reconnect can't be wiped
        out by the old connection's teardown."""
        conn = self._connections.get(user_id)
        if conn is None or conn.ws is not ws:
            return
        self._forget(user_id)
        # A task of its own: the handler that calls this may be cancelled.
        await asyncio.shield(self._spawn(self._leave(user_id, matchmaker)))

    async def _leave(self, user_id: str, matchmaker: Matchmaker) -> None:
        try:
            # More than our own subscription: they reconnected to another
            # replica, whose queue entry this would remove.
            if await self._subscribers(user_id) <= 1 and user_id not in self._connections:
                await matchmaker.leave(user_id)
        finally:
            await self._unsubscribe(user_id)

    async def drop(self, user_id: str, matchmaker: Matchmaker) -> None:
        """Take the user out of matchmaking: their id was merged away or deleted."""
        await self._publish(user_id, {"op": "close", "code": 4401})
        await matchmaker.leave(user_id)

    async def is_connected(self, user_id: str) -> bool:
        return await self._subscribers(user_id) > 0

    async def send(self, user_id: str, payload: dict[str, Any]) -> bool:
        """False if no replica holds a socket for the user."""
        return await self._publish(user_id, {"op": "send", "payload": payload}) > 0

    def queue_joined(self, user_id: str) -> None:
        if conn := self._connections.get(user_id):
            conn.queued_at = time.monotonic()

    def queue_cancelled(self, user_id: str) -> None:
        self.cancel_refresh(user_id)
        if conn := self._connections.get(user_id):
            conn.abandon_queue("cancel")

    def start_refresh(self, user_id: str, matchmaker: Matchmaker) -> None:
        self.cancel_refresh(user_id)
        self._refresh_tasks[user_id] = asyncio.create_task(self._refresh_loop(user_id, matchmaker))

    def cancel_refresh(self, user_id: str) -> None:
        task = self._refresh_tasks.pop(user_id, None)
        if task is not None:
            task.cancel()

    @staticmethod
    async def _refresh_loop(user_id: str, matchmaker: Matchmaker) -> None:
        """Ends by itself once the user is matched, on whichever replica."""
        while True:
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
            if not await matchmaker.refresh(user_id):
                return

    # --- Redis ---

    async def _publish(self, user_id: str, message: dict[str, Any]) -> int:
        return await self._redis.publish(CHANNEL_PREFIX + user_id, json.dumps(message))

    async def _subscribers(self, user_id: str) -> int:
        [(_, count)] = await self._redis.pubsub_numsub(CHANNEL_PREFIX + user_id)
        return count

    async def _subscribe(self, user_id: str) -> None:
        """Returns once Redis has confirmed, so that nothing sent later is missed."""
        channel = CHANNEL_PREFIX + user_id
        ack = self._acks.setdefault(channel, asyncio.get_running_loop().create_future())
        async with self._subscribe_lock:
            # The first one keeps the connection subscribed while nobody is here.
            await self._pubsub.subscribe(KEEPALIVE_CHANNEL, channel)
            if self._reader is None:
                self._reader = asyncio.create_task(self._read())
        await asyncio.wait_for(asyncio.shield(ack), SUBSCRIBE_TIMEOUT_SECONDS)

    async def _unsubscribe(self, user_id: str) -> None:
        async with self._subscribe_lock:
            if user_id not in self._connections:  # or they are back already
                await self._pubsub.unsubscribe(CHANNEL_PREFIX + user_id)

    async def _read(self) -> None:
        """Hand on messages for as long as the app runs. redis-py subscribes
        again to every channel when it reconnects."""
        pinged = False
        while True:
            try:
                message = await self._pubsub.get_message(timeout=PING_INTERVAL_SECONDS)
                if message is not None:
                    pinged = False
                    self._dispatch(message)
                elif not pinged:
                    pinged = True
                    await self._pubsub.ping()
                else:  # a connection that died silently would leave us deaf
                    raise ConnectionError("no reply to ping")
            except Exception as exc:
                logger.error("pubsub_error", error=f"{type(exc).__name__}: {exc}")
                pinged = False
                with contextlib.suppress(Exception):
                    if self._pubsub.connection is not None:
                        await self._pubsub.connection.disconnect(nowait=True)
                await asyncio.sleep(1)

    def _dispatch(self, message: dict[str, Any]) -> None:
        """Must not wait: one slow client would hold up everyone's messages."""
        channel = message["channel"]
        if message["type"] == "subscribe":
            ack = self._acks.pop(channel, None)
            if ack is not None and not ack.done():
                ack.set_result(None)
            # A reconnect also brings back channels we failed to leave.
            if channel.startswith(CHANNEL_PREFIX):
                user_id = channel.removeprefix(CHANNEL_PREFIX)
                if user_id not in self._connections:
                    self._spawn(self._unsubscribe(user_id))
        if message["type"] != "message":
            return
        user_id = channel.removeprefix(CHANNEL_PREFIX)
        conn = self._connections.get(user_id)
        if conn is None:
            return
        data = json.loads(message["data"])
        if data["op"] == "send":
            if data["payload"].get("type") == "match_found" and conn.queued_at is not None:
                QUEUE_WAIT.observe(time.monotonic() - conn.queued_at)
                conn.queued_at = None
            self._spawn(self._send(user_id, conn.ws, data["payload"]))
        elif data["op"] == "close":
            self._evict(user_id, conn, data["code"])
        elif data["op"] == "announce":
            if data["connection"] == conn.id:
                conn.announced = True
            elif conn.announced:
                self._evict(user_id, conn, 4000, REPLACED)

    # --- local sockets ---

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _forget(self, user_id: str) -> None:
        self._connections.pop(user_id).abandon_queue("disconnect")
        self.cancel_refresh(user_id)

    def _evict(self, user_id: str, conn: _Connection, code: int, reason: str = "") -> None:
        self._forget(user_id)
        self._spawn(self._unsubscribe(user_id))
        self._spawn(self._close_socket(conn.ws, code, reason))

    @staticmethod
    async def _close_socket(ws: WebSocket, code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await ws.close(code=code, reason=reason)

    @staticmethod
    async def _send(user_id: str, ws: WebSocket, payload: dict[str, Any]) -> None:
        try:
            await ws.send_json(payload)
        except Exception:
            logger.warning("ws_send_failed", user_id=user_id, msg_type=payload.get("type"))


async def _error(ws: WebSocket, message: str) -> None:
    await ws.send_json({"type": "error", "message": message})


def _match_found_payload(
    state: Any,
    match_id: uuid.UUID,
    topic: Topic,
    mode: str,
    your_stance: Stance,
    token: str,
) -> dict[str, Any]:
    return {
        "type": "match_found",
        "match_id": str(match_id),
        "room_name": f"match_{match_id}",
        "livekit_url": state.settings.livekit_url,
        "livekit_token": token,
        "topic": {"id": topic.id, "title": topic.title},
        "your_stance": your_stance,
        "peer_stance": opposite(your_stance),
        "fact_check_mode": mode,
    }


async def _handle_join(ws: WebSocket, user_id: str, msg: JoinMessage) -> None:
    state = ws.app.state
    matchmaker: Matchmaker = state.matchmaker
    manager: ConnectionManager = state.manager

    async with state.sessionmaker() as session:
        topic = await session.scalar(
            select(Topic).where(Topic.id == msg.topic_id, Topic.active.is_(True))
        )
    if topic is None:
        await _error(ws, f"unknown or inactive topic {msg.topic_id}")
        return

    # Friendly pre-check so a double join gets an error instead of a bogus
    # "queued" ack; the Lua script re-checks atomically.
    if await matchmaker.is_queued(user_id):
        await _error(ws, "already in queue")
        return

    # Ack before the Lua script runs: once it enqueues us, a peer on another
    # task may push match_found to this socket, and "queued" must precede it.
    await ws.send_json({"type": "queued"})
    manager.queue_joined(user_id)  # before joining: the match can arrive any time after

    while True:
        outcome = await matchmaker.join(user_id, msg.topic_id, msg.stance, msg.fact_check_mode)
        if outcome.status == "already_queued":
            await _error(ws, "already in queue")
            return
        if outcome.status == "queued":
            manager.start_refresh(user_id, matchmaker)
            logger.info(
                "queued", user_id=user_id, topic_id=msg.topic_id, stance=msg.stance,
                fact_check_mode=msg.fact_check_mode,
            )
            return

        peer_id, peer_mode = outcome.peer_id, outcome.peer_mode
        assert peer_id is not None and peer_mode is not None  # set when matched
        if not await manager.is_connected(peer_id):
            # Peer left between enqueue and pop; its entry is consumed, try the next one.
            logger.info("skipping_gone_peer", peer_id=peer_id, topic_id=msg.topic_id)
            continue

        mode = resolve_fact_check_mode(msg.fact_check_mode, peer_mode)
        user_pro, user_con = (user_id, peer_id) if msg.stance == "pro" else (peer_id, user_id)
        async with state.sessionmaker() as session:
            match = Match(
                topic_id=topic.id,
                user_pro=uuid.UUID(user_pro),
                user_con=uuid.UUID(user_con),
                fact_check_mode=mode,
            )
            session.add(match)
            await session.commit()

        MATCHES_CREATED.labels(mode).inc()
        logger.info(
            "match_created",
            match_id=str(match.id),
            topic_id=topic.id,
            topic=topic.title,
            fact_check_mode=mode,
            user_pro=user_pro,
            user_con=user_con,
        )

        # Create the LiveKit room up front so debate-agent can discover the
        # match from room metadata. Best-effort: never blocks match_found.
        await create_match_room(
            state.lkapi,
            f"match_{match.id}",
            build_room_metadata(match.id, topic, mode, user_pro, user_con),
        )

        peer_stance = opposite(msg.stance)
        for uid, stance in ((peer_id, peer_stance), (user_id, msg.stance)):
            token = mint_livekit_token(state.settings, identity=uid, name=stance,
                                       room_name=f"match_{match.id}")
            delivered = await manager.send(
                uid, _match_found_payload(state, match.id, topic, mode, stance, token)
            )
            if not delivered:
                logger.warning("match_found_undelivered", match_id=str(match.id), user_id=uid)
        return


async def _authenticate(ws: WebSocket, token: str | None) -> "tuple[User | None, str]":
    """Returns (user, error_message); error_message is set when user is None."""
    state = ws.app.state
    user_id = decode_token(token, state.settings.jwt_secret) if token else None
    if user_id is None:
        return None, "invalid token"
    async with state.sessionmaker() as session:
        user = await session.scalar(select(User).where(User.id == user_id))
    if user is None or not user.active:
        return None, "invalid token"
    if user.banned:
        return None, "account_suspended"
    return user, ""


@router.websocket("/ws/match")
async def ws_match(ws: WebSocket, token: str | None = Query(default=None)):
    # Token comes in the query string because browser WebSocket clients
    # cannot set an Authorization header.
    await ws.accept()
    user, auth_error = await _authenticate(ws, token)
    if user is None:
        await _error(ws, auth_error)
        await ws.close(code=4403 if auth_error == "account_suspended" else 4401)
        return

    user_id = str(user.id)
    state = ws.app.state
    manager: ConnectionManager = state.manager
    structlog.contextvars.bind_contextvars(user_id=user_id)
    try:
        await manager.connect(user_id, ws, state.matchmaker)
        logger.info("ws_connected")
        while True:
            try:
                raw = await ws.receive_json()
            except ValueError:
                await _error(ws, "invalid JSON")
                continue
            msg_type = raw.get("type") if isinstance(raw, dict) else None
            try:
                if msg_type == "join":
                    await _handle_join(ws, user_id, JoinMessage.model_validate(raw))
                elif msg_type == "cancel":
                    CancelMessage.model_validate(raw)
                    manager.queue_cancelled(user_id)
                    await state.matchmaker.leave(user_id)
                    logger.info("cancelled_queue")
                else:
                    await _error(ws, f"unknown message type: {msg_type!r}")
            except ValidationError as exc:
                await _error(ws, f"invalid {msg_type} message: {exc.errors()[0]['msg']}")
    except WebSocketDisconnect:
        logger.info("ws_disconnected")
    except Exception:
        if ws.application_state is WebSocketState.DISCONNECTED:
            logger.info("ws_disconnected", closed_by="server")  # replaced or dropped
        else:
            logger.exception("ws_error")
    finally:
        await manager.disconnect(user_id, ws, state.matchmaker)
        structlog.contextvars.unbind_contextvars("user_id")
