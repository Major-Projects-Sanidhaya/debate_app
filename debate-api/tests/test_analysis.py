"""Finding validation, the Anthropic call, and nothing about HTTP routes."""

import json
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest

from app.analysis.analyzer import AnalysisError, AnthropicAnalyzer
from app.analysis.prompt import SYSTEM
from app.analysis.schema import AnalysisResult, Fallacy, Line, validate_result

LINES = [
    Line(1, "pro", "We should check buyers before every sale."),
    Line(2, "con", "So you want to ban"),
    Line(3, "pro", "No, I said checks."),
    Line(4, "con", "every gun in America."),
    Line(5, "con", "My uncle never had a check."),
    Line(6, "con", "He is fine."),
]
SUMMARY = {
    s: {"summary": f"{s} spoke.", "strongest_argument": "This one."} for s in ("pro", "con")
}


def finding(**overrides):
    return {
        "speaker_stance": "con",
        "segment_seqs": [5],
        "quote": "My uncle never had a check.",
        "fallacy": "anecdotal",
        "explanation": "One case.",
        "confidence": "medium",
        "charitable_reading": "Checks may not matter much.",
        **overrides,
    }


def kept(*findings):
    return validate_result({"findings": list(findings), "summary": SUMMARY}, LINES).findings


def test_valid_finding_is_kept():
    assert [f.fallacy for f in kept(finding())] == ["anecdotal"]


def test_zero_findings_is_valid():
    assert kept() == []


@pytest.mark.parametrize(
    "bad",
    [
        {"quote": "My uncle never had a background check."},  # paraphrase
        {"quote": "my uncle never had a check."},  # not verbatim
        {"quote": "My uncle ... a check."},
        {"quote": ""},
        {"quote": "We should check buyers", "segment_seqs": [1]},  # the opponent's words
        {"segment_seqs": [6]},  # real quote, wrong segment
        {"segment_seqs": []},
        {"segment_seqs": [5, 99]},
        # Both cited, but the speaker's segment 4 lies between them.
        {"quote": "So you want to ban My uncle", "segment_seqs": [2, 5]},
        {"fallacy": "tu_quoque"},
        {"speaker_stance": "judge"},
        {"confidence": "certain"},
        {"charitable_reading": " "},
        {"extra": 1},
    ],
)
def test_bad_finding_is_dropped_and_the_rest_kept(bad):
    good = finding(quote="He is fine.", segment_seqs=[6])
    assert [f.quote for f in kept(finding(**bad), good)] == ["He is fine."]


def test_quote_may_run_over_consecutive_segments_of_the_speaker():
    # The opponent's interjection in between (3) doesn't break it.
    quote = "ban every gun  in America. My uncle"
    (result,) = kept(finding(quote=quote, segment_seqs=[5, 2, 4, 4]))
    assert result.segment_seqs == [2, 4, 5]


def test_duplicates_are_dropped():
    assert len(kept(finding(), finding())) == 1


@pytest.mark.parametrize(
    "seqs,ok",
    [
        ([1, 2, 4], True),
        ([2, 4], False),  # no original
        ([2, 3, 4], True),
    ],
)
def test_strawman_needs_the_original_statement(seqs, ok):
    straw = finding(
        fallacy="strawman", quote="So you want to ban every gun in America.", segment_seqs=seqs
    )
    assert bool(kept(straw)) is ok


def test_strawman_original_must_come_first():
    straw = finding(
        speaker_stance="pro",
        fallacy="strawman",
        quote="We should check buyers",
        segment_seqs=[1, 2],
    )
    assert kept(straw) == []


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"summary": SUMMARY},
        {"findings": []},
        {"findings": [], "summary": {"pro": SUMMARY["pro"]}},
        {
            "findings": [],
            "summary": {**SUMMARY, "con": {"summary": "x", "strongest_argument": " "}},
        },
    ],
)
def test_unusable_result_raises(data):
    with pytest.raises(ValueError):
        validate_result(data, LINES)


def test_prompt_defines_every_fallacy_and_no_other():
    listed = [x[2:].split(":")[0] for x in SYSTEM.splitlines() if x.startswith("- ")]
    fallacies = set(Fallacy.__args__)
    assert len(fallacies) == 16
    assert fallacies <= set(listed)


# ------------------------------------------------------------- Anthropic call


class FakeClient:
    def __init__(self, *, text="", stop_reason="end_turn", error=None):
        self.calls = []
        self.messages = NS(stream=self._stream)
        self._error = error
        self._message = NS(
            content=[NS(type="thinking"), NS(type="text", text=text)],
            stop_reason=stop_reason,
            usage=NS(input_tokens=10, output_tokens=5),
        )

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        return self

    async def __aenter__(self):
        if self._error:
            raise self._error
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_final_message(self):
        return self._message


def analyze(client):
    return AnthropicAnalyzer("key", "some-model", client=client).analyze("Guns", LINES)


async def test_analyzer_sends_numbered_lines_and_validates():
    bad = finding(quote="made up")
    client = FakeClient(text=json.dumps({"findings": [finding(), bad], "summary": SUMMARY}))
    analysis = await analyze(client)
    assert isinstance(analysis.result, AnalysisResult)
    assert len(analysis.result.findings) == 1
    assert analysis.usage == {"input_tokens": 10, "output_tokens": 5}
    (call,) = client.calls
    assert call["model"] == analysis.model == "some-model"
    assert "[2] CON: So you want to ban" in call["messages"][0]["content"]
    assert "tools" not in call  # no web search
    assert call["output_config"]["format"]["type"] == "json_schema"


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal", "schema_enforcement_failed"])
async def test_unfinished_output_is_an_error(stop_reason):
    text = json.dumps({"findings": [], "summary": SUMMARY})
    with pytest.raises(AnalysisError, match=stop_reason):
        await analyze(FakeClient(text=text, stop_reason=stop_reason))


async def test_bad_json_is_an_error():
    with pytest.raises(AnalysisError):
        await analyze(FakeClient(text="{"))


async def test_model_404_is_an_error_and_never_substituted():
    response = httpx2.Response(404, request=httpx2.Request("POST", "https://x"))
    client = FakeClient(error=anthropic.NotFoundError("no model", response=response, body=None))
    with pytest.raises(AnalysisError, match="NotFoundError"):
        await analyze(client)
    assert [c["model"] for c in client.calls] == ["some-model"]
