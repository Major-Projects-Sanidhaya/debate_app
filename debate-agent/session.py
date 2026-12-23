"""DebateSession: fact-check orchestration and rate limiting for one match room.

Deliberately LiveKit-free: the agent wires room events in and passes an async
`publish` callback out, so every rule here (cooldowns, single-flight, windows,
auto gating) is unit-testable with fakes.
"""

import math
import time
import uuid
from dataclasses import dataclass

import structlog

import metrics
from pipeline.cache import ClaimCache
from pipeline.models import PipelineError, RoomMeta
from pipeline.normalize import claim_hash
from pipeline.pricing import estimate_cost_usd
from pipeline.providers.base import LLMProvider
from transcript import RollingTranscript, Segment, TranscriptMirror

logger = structlog.get_logger(__name__)

ON_DEMAND_WINDOW_SECONDS = 30.0
AUTO_WINDOW_SECONDS = 20.0
REQUEST_COOLDOWN_SECONDS = 10.0
AUTO_PER_SPEAKER_GAP_SECONDS = 20.0
NUANCE_CONTEXT_SECONDS = 90.0
NUANCE_COOLDOWN_SECONDS = 30.0

STANCES = ("pro", "con")


def opposite(stance: str) -> str:
    return "con" if stance == "pro" else "pro"


def stance_of(identity: str, name: "str | None", meta: RoomMeta) -> "str | None":
    """Participant name is "pro"/"con"; fall back to matching identity to metadata."""
    if name in STANCES:
        return name
    if identity and identity == meta.user_pro:
        return "pro"
    if identity and identity == meta.user_con:
        return "con"
    return None


@dataclass
class IssuedClaim:
    """A claim we published a verdict on, so a client may ask to go deeper on it."""

    speaker_stance: str
    asked_at: float  # the exchange around the claim ends here


@dataclass(frozen=True)
class _Check:
    """Everything about one accepted check that is the same for all its claims."""

    request_id: str
    speaker_stance: str
    mode: str
    emit_errors: bool
    requested_by: "str | None"
    depth: str
    asked_at: float
    started: float


class DebateSession:
    def __init__(
        self,
        meta: RoomMeta,
        *,
        provider: LLMProvider,
        cache: ClaimCache,
        transcript: RollingTranscript,
        publish,  # async (dict) -> None; broadcast on the fact_check topic
        mirror: "TranscriptMirror | None" = None,
        nuance_limit=None,  # NuanceDailyLimit; None means no daily cap
        spend=None,  # DailySpend; None means no budget
        on_verdict=None,  # sync (dict) -> None; persists each published verdict
        clock=time.time,
    ):
        self.meta = meta
        self._provider = provider
        self._cache = cache
        self.transcript = transcript
        self._publish = publish
        self._mirror = mirror
        self._nuance_limit = nuance_limit
        self._spend = spend
        self._on_verdict = on_verdict
        self._clock = clock

        self._inflight = False  # quick and auto checks
        self._nuance_inflight = False  # separate, so nuance never blocks a quick check
        self._last_request_ts: "dict[str, float]" = {}  # per requester identity
        self._last_auto_ts: "dict[str, float]" = {}  # per speaker stance
        self._last_nuance_ts: "dict[str, float]" = {}  # per requester identity
        self._issued: "dict[str, IssuedClaim]" = {}  # by exact claim text

    # ---------------------------------------------------------------- intake

    async def on_final_segment(self, stance: str, text: str, ts: "float | None" = None) -> None:
        """A finalized STT segment: record it, mirror it, maybe auto-check it."""
        segment = Segment(ts=self._clock() if ts is None else ts, stance=stance, text=text)
        self.transcript.append(segment)
        if self._mirror is not None:
            await self._mirror.append(segment)
        if self.meta.fact_check_mode == "auto":
            await self._maybe_auto_check(stance)

    async def handle_fact_check_request(
        self, identity: str, name: "str | None", message: "dict | None" = None
    ) -> None:
        """On-demand flow — available in both modes. `message` is the client's
        fact_check_request; without a depth it is a quick check."""
        message = message or {}
        request_id = str(uuid.uuid4())
        depth = message.get("depth")
        if depth == "nuance":
            await self._handle_nuance_request(request_id, identity, name, message.get("claim"))
            return
        if depth not in (None, "quick"):
            await self._reject(request_id, "That kind of fact-check isn't supported.")
            return

        now = self._clock()

        requester_stance = stance_of(identity, name, self.meta)
        if requester_stance is None:
            await self._reject(request_id, "Only debate participants can request fact-checks.")
            return

        last = self._last_request_ts.get(identity)
        if last is not None and now - last < REQUEST_COOLDOWN_SECONDS:
            await self._reject(
                request_id, "Please wait a few seconds between fact-check requests."
            )
            return

        if self._inflight:
            await self._reject(request_id, "A fact-check is already running for this debate.")
            return

        target_stance = opposite(requester_stance)
        window = self.transcript.window_text(target_stance, ON_DEMAND_WINDOW_SECONDS, now)
        if not window:
            await self._reject(
                request_id, "Your opponent hasn't said anything to check in the last 30 seconds."
            )
            return

        self._last_request_ts[identity] = now
        self._inflight = True
        try:
            await self._publish(
                {
                    "type": "fact_check_status",
                    "request_id": request_id,
                    "status": "checking",
                    "target_stance": target_stance,
                    "depth": "quick",
                }
            )
            await self._run_pipeline(
                request_id,
                target_stance,
                window,
                mode="on_demand",
                emit_errors=True,
                requested_by=identity,
            )
        finally:
            self._inflight = False

    # ---------------------------------------------------------------- nuance

    async def _handle_nuance_request(
        self, request_id: str, identity: str, name: "str | None", claim
    ) -> None:
        """One in-depth check: of `claim` if given (a claim from an earlier
        verdict), otherwise of the opponent's most recent checkable claim."""
        now = self._clock()

        async def reject(text: str, outcome: str = "rejected") -> None:
            await self._reject(request_id, text, depth="nuance", outcome=outcome)

        requester_stance = stance_of(identity, name, self.meta)
        if requester_stance is None:
            await reject("Only debate participants can request fact-checks.")
            return

        issued = None
        if claim is not None:
            issued = self._issued.get(claim) if isinstance(claim, str) else None
            if issued is None:
                await reject("You can only go deeper on a claim already checked in this debate.")
                return

        if self._nuance_inflight:
            await reject("A fact check with nuance is already running for this debate.")
            return

        last = self._last_nuance_ts.get(identity)
        if last is not None and now - last < NUANCE_COOLDOWN_SECONDS:
            wait = math.ceil(NUANCE_COOLDOWN_SECONDS - (now - last))
            await reject(f"You can ask for another fact check with nuance in {wait}s.")
            return

        window = ""
        if issued is None:
            issued = IssuedClaim(speaker_stance=opposite(requester_stance), asked_at=now)
            window = self.transcript.window_text(
                issued.speaker_stance, ON_DEMAND_WINDOW_SECONDS, now
            )
            if not window:
                await reject(
                    "Your opponent hasn't said anything to check in the last 30 seconds."
                )
                return

        self._nuance_inflight = True  # before the first await below
        try:
            if self._spend is not None:
                try:
                    over_budget = await self._spend.budget_reached()
                except Exception as exc:
                    logger.warning("llm_budget_check_failed", error=repr(exc))
                    await reject("Fact check with nuance is unavailable right now.", "failed")
                    return
                if over_budget:
                    logger.warning("nuance_refused_over_budget")
                    await reject(
                        "Fact checks with nuance are paused until midnight UTC: today's budget "
                        "for them is used up. Quick fact checks still work.",
                        "budget",
                    )
                    return

            if self._nuance_limit is not None:
                try:
                    reached = await self._nuance_limit.reached(identity)
                except Exception as exc:
                    logger.warning("nuance_daily_check_failed", error=repr(exc))
                    await reject("Fact check with nuance is unavailable right now.", "failed")
                    return
                if reached:
                    await reject(
                        f"You've used all {self._nuance_limit.limit} fact checks with nuance "
                        "for today. Quick fact checks still work."
                    )
                    return

            self._last_nuance_ts[identity] = now
            await self._publish(
                {
                    "type": "fact_check_status",
                    "request_id": request_id,
                    "status": "checking",
                    "target_stance": issued.speaker_stance,
                    "depth": "nuance",
                }
            )
            check = _Check(
                request_id=request_id,
                speaker_stance=issued.speaker_stance,
                mode="on_demand",
                emit_errors=True,
                requested_by=identity,
                depth="nuance",
                asked_at=issued.asked_at,
                started=now,
            )
            if claim is None:
                claims = await self._extract(check, window)
                if not claims:
                    return
                claim = claims[0]  # one claim, so the answer arrives within a minute
            if await self._check_claim(check, claim) and self._nuance_limit is not None:
                await self._nuance_limit.record(identity)
        finally:
            self._nuance_inflight = False

    # ------------------------------------------------------------- auto mode

    async def _maybe_auto_check(self, stance: str) -> None:
        now = self._clock()
        if self._inflight:
            logger.info("auto_check_dropped", match_id=self.meta.match_id, reason="inflight")
            return
        last = self._last_auto_ts.get(stance)
        if last is not None and now - last < AUTO_PER_SPEAKER_GAP_SECONDS:
            return
        window = self.transcript.window_text(stance, AUTO_WINDOW_SECONDS, now)
        if not window:
            return

        self._last_auto_ts[stance] = now
        self._inflight = True
        request_id = str(uuid.uuid4())
        try:
            # Auto checks are ambient: failures and empty extractions stay in
            # the logs instead of interrupting the debate with error messages.
            await self._run_pipeline(request_id, stance, window, mode="auto", emit_errors=False)
        finally:
            self._inflight = False

    # -------------------------------------------------------------- pipeline

    async def _run_pipeline(
        self,
        request_id: str,
        speaker_stance: str,
        window: str,
        *,
        mode: str,
        emit_errors: bool,
        requested_by: "str | None" = None,
    ) -> None:
        started = self._clock()
        check = _Check(
            request_id=request_id,
            speaker_stance=speaker_stance,
            mode=mode,
            emit_errors=emit_errors,
            requested_by=requested_by,
            depth="quick",
            asked_at=started,
            started=started,
        )
        for claim in await self._extract(check, window):
            await self._check_claim(check, claim)

    def _log(self, check: "_Check"):
        return logger.bind(
            match_id=self.meta.match_id,
            mode=check.mode,
            depth=check.depth,
            request_id=check.request_id,
        )

    async def _extract(self, check: "_Check", window: str) -> "list[str]":
        """Claims to check; empty (with the error already sent) if there are none."""
        log = self._log(check)
        try:
            claims, usage = await self._provider.extract_claims(self.meta.topic, window)
        except PipelineError as exc:
            log.warning("extraction_failed", error=exc.user_message)
            metrics.fact_check(check.depth, "failed", self._clock() - check.started)
            if check.emit_errors:
                await self._error(check.request_id, exc.user_message, depth=check.depth)
            return []
        log.info("claims_extracted", count=len(claims), usage=usage)

        if not claims:
            metrics.fact_check(check.depth, "no_claims")
        if not claims and check.emit_errors:
            await self._error(
                check.request_id,
                "No checkable factual claims found in the recent audio.",
                depth=check.depth,
            )
        return claims

    async def _check_claim(self, check: "_Check", claim: str) -> bool:
        """Cache, verify, publish and record one claim. True if a verdict went out."""
        nuance = check.depth == "nuance"
        cache_scope = {"nuance_match_id": self.meta.match_id} if nuance else {}
        log = self._log(check).bind(claim_hash=claim_hash(claim))

        cached = await self._cache.get(claim, **cache_scope)
        metrics.cache_lookup(hit=cached is not None)
        if cached is not None:
            await self._publish_verdict(check, cached, usage=None, cost=0.0)
            metrics.fact_check(check.depth, cached["verdict"])
            log.info(
                "fact_check_complete",
                cache="hit",
                verdict=cached.get("verdict"),
                latency_s=round(self._clock() - check.started, 2),
                estimated_cost_usd=0.0,  # no model call was made
            )
            return True

        try:
            if nuance:
                verdict, usage = await self._provider.verify_claim_nuance(
                    self.meta.topic,
                    claim,
                    speaker_stance=check.speaker_stance,
                    context=self.transcript.exchange_text(
                        NUANCE_CONTEXT_SECONDS, check.asked_at
                    ),
                )
            else:
                verdict, usage = await self._provider.verify_claim(self.meta.topic, claim)
        except PipelineError as exc:
            log.warning("verification_failed", error=exc.user_message)
            metrics.fact_check(check.depth, "failed", self._clock() - check.started)
            if check.emit_errors:
                await self._error(check.request_id, exc.user_message, depth=check.depth)
            return False

        await self._cache.put(claim, verdict, **cache_scope)
        cost = estimate_cost_usd(self._provider.verification_model, usage)
        await self._publish_verdict(check, verdict.core_dict(), usage=usage, cost=cost)
        metrics.fact_check(check.depth, verdict.verdict, self._clock() - check.started)
        log.info(
            "fact_check_complete",
            cache="miss",
            verdict=verdict.verdict,
            confidence=verdict.confidence,
            latency_s=round(self._clock() - check.started, 2),
            usage=usage,
            estimated_cost_usd=cost,
        )
        return True

    # -------------------------------------------------------------- messages

    async def _publish_verdict(
        self, check: "_Check", core: dict, *, usage: "dict | None", cost: "float | None"
    ) -> None:
        message = {
            "type": "verdict",
            "request_id": check.request_id,
            "match_id": self.meta.match_id,
            "claim": core["claim"],
            "verdict": core["verdict"],
            "confidence": core["confidence"],
            "summary": core["summary"],
            "sources": core.get("sources", []),
            "speaker_stance": check.speaker_stance,
            "mode": check.mode,
            "ts": int(self._clock()),
            "depth": check.depth,
        }
        if check.depth == "nuance":
            message["explanation"] = core["explanation"]
            message["key_points"] = core["key_points"]
        # Before the send: a client may ask to go deeper as soon as it arrives.
        self._issued[core["claim"]] = IssuedClaim(check.speaker_stance, check.asked_at)
        await self._publish(message)
        self._record_verdict(message, check.requested_by, usage=usage, cost=cost)

    def _record_verdict(
        self,
        message: dict,
        requested_by: "str | None",
        *,
        usage: "dict | None",
        cost: "float | None",
    ) -> None:
        if self._on_verdict is None:
            return
        record = {k: v for k, v in message.items() if k not in ("type", "match_id")}
        record["id"] = str(uuid.uuid4())  # one request can publish several verdicts
        record["requested_by"] = requested_by
        record["usage"] = usage
        record["estimated_cost_usd"] = cost
        self._on_verdict(record)

    async def _reject(
        self, request_id: str, message: str, *, depth: str = "quick", outcome: str = "rejected"
    ) -> None:
        metrics.fact_check(depth, outcome)
        await self._error(request_id, message, depth=depth)

    async def _error(self, request_id: str, message: str, *, depth: str = "quick") -> None:
        await self._publish(
            {
                "type": "fact_check_error",
                "request_id": request_id,
                "message": message,
                "depth": depth,
            }
        )
