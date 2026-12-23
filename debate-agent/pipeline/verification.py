"""What a verification call asks for, at each depth, independent of provider.

A VerifyJob carries the prompt, limits and validation; each provider only knows
how to send one. That keeps quick and nuance on the same call, re-ask and retry
path in all three providers.
"""

import asyncio
import os
from dataclasses import dataclass
from typing import Callable

import structlog

from pipeline.llm_json import (
    MAX_SOURCES,
    NUANCE_MAX_SOURCES,
    validate_nuance_payload,
    validate_verdict_payload,
)
from pipeline.models import PipelineError, Verdict
from pipeline.providers.prompts import NUANCE_SYSTEM, VERIFICATION_SYSTEM

logger = structlog.get_logger(__name__)

QUICK_TIMEOUT_SECONDS = 25.0
QUICK_MAX_SEARCHES = 3

# The whole nuance call, re-ask and retry included: a second full attempt after
# a timeout would take the answer past a minute.
NUANCE_TIMEOUT_SECONDS = 60.0
DEFAULT_NUANCE_MAX_SEARCHES = 5


@dataclass(frozen=True)
class VerifyJob:
    depth: str  # "quick" | "nuance"
    claim: str
    system: str
    prompt: str
    validate: "Callable[[dict], dict]"
    max_searches: int
    max_sources: int
    attempt_timeout: float
    total_timeout: float

    def verdict(self, data: dict, sources: "list | None" = None) -> Verdict:
        """Build the result from validated data; `sources` overrides the model's."""
        return Verdict(
            claim=self.claim,
            verdict=data["verdict"],
            confidence=data["confidence"],
            summary=data["summary"],
            sources=(data["sources"] if sources is None else sources)[: self.max_sources],
            depth=self.depth,
            explanation=data.get("explanation"),
            key_points=data.get("key_points", []),
        )


def quick_job(topic: str, claim: str, *, timeout: float = QUICK_TIMEOUT_SECONDS) -> VerifyJob:
    return VerifyJob(
        depth="quick",
        claim=claim,
        system=VERIFICATION_SYSTEM,
        prompt=f"Debate topic: {topic}\n\nClaim to verify: {claim}",
        validate=validate_verdict_payload,
        max_searches=QUICK_MAX_SEARCHES,
        max_sources=MAX_SOURCES,
        attempt_timeout=timeout,
        total_timeout=2 * timeout,
    )


def nuance_job(
    topic: str,
    claim: str,
    *,
    speaker_stance: str,
    context: str,
    timeout: float = NUANCE_TIMEOUT_SECONDS,
) -> VerifyJob:
    return VerifyJob(
        depth="nuance",
        claim=claim,
        system=NUANCE_SYSTEM,
        prompt=(
            f"Debate topic: {topic}\n\n"
            f"Recent exchange, for context:\n<transcript>\n{context or '(not available)'}\n"
            f"</transcript>\n\n"
            f"Claim to verify, made by {speaker_stance.upper()}: {claim}"
        ),
        validate=validate_nuance_payload,
        max_searches=_nuance_max_searches(),
        max_sources=NUANCE_MAX_SOURCES,
        attempt_timeout=timeout,
        total_timeout=timeout,
    )


def _nuance_max_searches() -> int:
    try:
        return max(1, int(os.getenv("NUANCE_MAX_SEARCHES") or DEFAULT_NUANCE_MAX_SEARCHES))
    except ValueError:
        return DEFAULT_NUANCE_MAX_SEARCHES


async def run_with_retry(attempt, job: VerifyJob, *, retry_on: tuple) -> "tuple[Verdict, dict]":
    """One retry on timeouts and API errors, within the job's total time."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + job.total_timeout
    last_error: "Exception | None" = None
    for number in (1, 2):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            return await asyncio.wait_for(attempt(), min(job.attempt_timeout, remaining))
        except (asyncio.TimeoutError, *retry_on) as exc:
            logger.warning(
                "verification_attempt_failed", attempt=number, depth=job.depth, error=repr(exc)
            )
            last_error = exc
    raise PipelineError("The fact-check took too long. Try again in a moment.") from last_error
