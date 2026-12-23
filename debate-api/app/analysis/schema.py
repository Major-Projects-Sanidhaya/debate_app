"""The analysis result (contracts/rest.md) and the checks each finding must pass.

The model's output is never trusted: a finding whose quote isn't verbatim speech
by the accused speaker is dropped here, whatever the prompt said.
"""

from typing import Any, Literal, NamedTuple

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError

logger = structlog.get_logger(__name__)

Stance = Literal["pro", "con"]
Fallacy = Literal[
    "strawman",
    "ad_hominem",
    "slippery_slope",
    "false_dilemma",
    "whataboutism",
    "hasty_generalization",
    "circular_reasoning",
    "red_herring",
    "moving_goalposts",
    "false_equivalence",
    "appeal_to_emotion",
    "appeal_to_authority",
    "anecdotal",
    "loaded_question",
    "bandwagon",
    "post_hoc",
]


class Line(NamedTuple):
    seq: int
    stance: str
    text: str


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Finding(_Strict):
    speaker_stance: Stance
    segment_seqs: list[int]
    quote: str
    fallacy: Fallacy
    explanation: str
    confidence: Literal["high", "medium", "low"]
    charitable_reading: str


class SpeakerSummary(_Strict):
    summary: str
    strongest_argument: str


class Summary(_Strict):
    pro: SpeakerSummary
    con: SpeakerSummary


class AnalysisResult(_Strict):
    findings: list[Finding]
    summary: Summary


def _squash(text: str) -> str:
    return " ".join(text.split())


def problem_with(finding: Finding, lines: list[Line]) -> str | None:
    """Why this finding must be dropped, or None if it stands."""
    if not (finding.quote and finding.explanation and finding.charitable_reading):
        return "empty_field"
    by_seq = {line.seq: line for line in lines}
    cited = set(finding.segment_seqs)
    if not cited or not cited <= by_seq.keys():
        return "unknown_segment"

    # Speech is split into segments mid-sentence, so a quote may run across the
    # speaker's consecutive segments. Never across a gap: that would let a quote
    # be stitched together from things said apart.
    quote = _squash(finding.quote)
    runs: list[list[Line]] = [[]]
    for line in lines:
        if line.stance != finding.speaker_stance:
            continue
        if line.seq in cited:
            runs[-1].append(line)
        elif runs[-1]:
            runs.append([])
    matching = [run for run in runs if run and quote in _squash(" ".join(x.text for x in run))]
    if not matching:
        return "quote_not_verbatim"

    if finding.fallacy == "strawman":
        # The original statement comes from the opponent, before it is misrepresented.
        originals = [s for s in cited if by_seq[s].stance != finding.speaker_stance]
        if not originals or min(originals) > max(run[-1].seq for run in matching):
            return "strawman_without_original"
    return None


def validate_result(data: Any, lines: list[Line]) -> AnalysisResult:
    """Drop bad findings one by one. Raises ValueError if the rest is unusable."""
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ValueError("findings must be a list")
    summary = Summary.model_validate(data.get("summary"))
    if not all(
        (s.summary and s.strongest_argument) for s in (summary.pro, summary.con)
    ):
        raise ValueError("empty summary")

    kept: list[Finding] = []
    seen: set[tuple] = set()
    for raw in data["findings"]:
        try:
            finding = Finding.model_validate(raw)
        except ValidationError:
            logger.warning("analysis_finding_dropped", reason="malformed")
            continue
        reason = problem_with(finding, lines)
        key = (finding.speaker_stance, finding.fallacy, _squash(finding.quote))
        if reason is None and key in seen:
            reason = "duplicate"
        if reason:
            logger.warning("analysis_finding_dropped", reason=reason, fallacy=finding.fallacy)
            continue
        seen.add(key)
        finding.segment_seqs = sorted(set(finding.segment_seqs))
        kept.append(finding)
    kept.sort(key=lambda f: f.segment_seqs[-1])
    return AnalysisResult(findings=kept, summary=summary)
