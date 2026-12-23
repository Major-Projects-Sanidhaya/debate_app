"""Notices debates that debate-agent is not in: no fact checks and no moderation.

The agent can't report its own absence, so this asks LiveKit who is in each room.
Every replica looks at every room; combine them with max(), not sum().
"""

import asyncio
import time

import structlog
from livekit import api

from app.metrics import ROOMS_WITHOUT_AGENT

logger = structlog.get_logger(__name__)

AGENT_IDENTITY = "fc-agent"  # contracts/room-metadata.md
CHECK_INTERVAL_SECONDS = 10
GRACE_SECONDS = 30
TIMEOUT_SECONDS = 20


class RoomMonitor:
    def __init__(self, lkapi: api.LiveKitAPI, clock=time.monotonic):
        self._lkapi = lkapi
        self._clock = clock
        self._missing_since: dict[str, float] = {}

    async def check(self) -> int:
        """How many rooms have had a debater but no agent for GRACE_SECONDS."""
        listed = await self._lkapi.room.list_rooms(api.ListRoomsRequest())
        missing: dict[str, float] = {}
        for room in listed.rooms:
            if not room.name.startswith("match_"):
                continue
            try:
                found = await self._lkapi.room.list_participants(
                    api.ListParticipantsRequest(room=room.name)
                )
            except api.TwirpError as exc:
                if exc.code == api.TwirpErrorCode.NOT_FOUND:  # closed in the meantime
                    continue
                raise
            identities = {p.identity for p in found.participants}
            if identities and AGENT_IDENTITY not in identities:
                missing[room.name] = self._missing_since.get(room.name, self._clock())
        self._missing_since = missing
        now = self._clock()
        return sum(now - since >= GRACE_SECONDS for since in missing.values())

    async def run(self) -> None:
        failing = False
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                count = await asyncio.wait_for(self.check(), TIMEOUT_SECONDS)
            except Exception:
                if not failing:  # once, not every ten seconds
                    logger.exception("room_check_failed")
                failing = True
                ROOMS_WITHOUT_AGENT.set(float("nan"))  # unknown, not zero
                continue
            failing = False
            ROOMS_WITHOUT_AGENT.set(count)
