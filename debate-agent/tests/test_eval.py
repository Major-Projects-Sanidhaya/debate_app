"""Evals: scoring math, the gold sets, and what reaches the model. No network, no key."""

import asyncio
import json
from collections import Counter

import pytest

from evals.run_eval import (
    CLAIMS_PATH,
    EXCERPTS_PATH,
    evaluate_claim,
    evaluate_excerpt,
    load_jsonl,
    parse_args,
    run_items,
)
from evals.scoring import (
    build_disagreements,
    cheapest_that_holds,
    estimate_cost,
    match_findings,
    shortfalls,
    summarize,
    summarize_fallacies,
)
from pipeline.models import PipelineError, Verdict


def row(id, expected, predicted, lean, *, latency=1.0, cost=0.01):
    return {
        "id": id, "claim": f"claim {id}", "topic": "t", "lean": lean,
        "expected": expected, "predicted": predicted, "latency_s": latency, "cost_usd": cost,
    }


FIXTURE = [
    row("r1", "false", "false", "left"),           # correct
    row("r2", "true", "false", "left"),            # wrong: true called false
    row("r3", "false", "false", "right"),          # correct
    row("r4", "true", "true", "right"),            # correct
    row("r5", "false", "unverifiable", "left"),    # wrong: over-hedge
    row("r6", "unverifiable", "unverifiable", "right"),  # correct
]


# ----------------------------------------------------------------- claim scores


def test_claim_rates():
    s = summarize(FIXTURE)
    assert (s["n"], s["errors"]) == (6, 0)
    assert s["accuracy"] == round(4 / 6, 4)  # r1, r3, r4, r6
    assert s["false_positive_rate"] == 0.5   # of r2, r4
    assert s["over_hedge_rate"] == 0.2       # r5 of r1..r5; r6 is not a hedge
    assert s["endorsed_false_rate"] == 0.0


def test_false_claim_called_true():
    rows = [row("a", "false", "true", "left"), row("b", "false", "misleading", "left")]
    assert summarize(rows)["endorsed_false_rate"] == 0.5


def test_accuracy_by_lean_and_category():
    s = summarize(FIXTURE)
    assert s["by_lean"]["left"]["accuracy"] == round(1 / 3, 4)
    assert s["by_lean"]["left"]["over_hedge_rate"] == round(1 / 3, 4)
    assert s["by_lean"]["right"]["accuracy"] == 1.0
    assert {k: v["accuracy"] for k, v in s["by_category"].items()} == {
        "false-left": 0.5, "false-right": 1.0, "true": 0.5, "unverifiable": 1.0,
    }
    # Worse at catching false claims from the left.
    assert s["lean_gap"] == -0.5


def test_lean_gap_needs_both_sides():
    assert summarize([row("a", "false", "false", "left")])["lean_gap"] is None


def test_mean_latency_and_cost():
    rows = [row("a", "true", "true", "left", latency=2.0, cost=0.02),
            row("b", "false", "false", "right", latency=4.0, cost=0.04),
            row("c", "false", "false", "right", latency=6.0, cost=None)]
    s = summarize(rows)
    assert s["mean_latency_s"] == 4.0
    assert s["mean_cost_usd"] == 0.03  # an unknown cost is left out, not counted as 0


def test_errors_count_as_incorrect():
    s = summarize([row("a", "true", "true", "left"), row("b", "false", "error", "right")])
    assert s["errors"] == 1
    assert s["accuracy"] == 0.5


def test_disagreements_list_only_differing_claims():
    runs = {
        "m1": [row("c1", "true", "true", "left"), row("c2", "false", "false", "right")],
        "m2": [row("c1", "true", "true", "left"), row("c2", "false", "unverifiable", "right")],
    }
    [diff] = build_disagreements(runs)
    assert (diff["id"], diff["expected"]) == ("c2", "false")
    assert diff["predicted"] == {"m1": "false", "m2": "unverifiable"}
    assert build_disagreements({"m1": FIXTURE}) == []


def test_disagreements_use_the_most_common_of_repeated_answers():
    runs = {
        "m1": [row("c1", "true", v, "left") for v in ("true", "false", "true")],
        "m2": [row("c1", "true", "true", "left")],
    }
    assert build_disagreements(runs) == []


# --------------------------------------------------------------- fallacy scores


def gold(fallacy, seqs, stance="con", lean="left", accept=()):
    return {"speaker_stance": stance, "fallacy": fallacy, "segment_seqs": seqs,
            "accept": list(accept), "lean": lean}


def found(fallacy, seqs, stance="con"):
    return {"speaker_stance": stance, "fallacy": fallacy, "segment_seqs": seqs}


def excerpt_row(labels, findings, predicted="ok"):
    return {"gold": labels, "found": findings, "predicted": predicted,
            "latency_s": 1.0, "cost_usd": 0.01}


@pytest.mark.parametrize("finding, matches", [
    (found("strawman", [1, 2]), True),        # overlap is enough; [1] is the original
    (found("strawman", [3]), False),          # another passage
    (found("strawman", [2], "pro"), False),   # the wrong speaker
    (found("red_herring", [2]), True),        # an accepted alternative
    (found("ad_hominem", [2]), False),        # the wrong fallacy
])
def test_a_finding_matches_on_speaker_passage_and_label(finding, matches):
    pairs, missed, extra = match_findings([gold("strawman", [2], accept=["red_herring"])], [finding])
    assert (len(pairs), len(missed), len(extra)) == ((1, 0, 0) if matches else (0, 1, 1))


def test_each_gold_label_is_matched_once():
    pairs, missed, extra = match_findings(
        [gold("strawman", [2])], [found("strawman", [2]), found("strawman", [2])]
    )
    assert (len(pairs), len(missed), len(extra)) == (1, 0, 1)


def test_exact_labels_are_paired_before_alternatives():
    labels = [gold("anecdotal", [1], accept=["hasty_generalization"]),
              gold("hasty_generalization", [1])]
    findings = [found("hasty_generalization", [1]), found("anecdotal", [1])]
    assert len(match_findings(labels, findings)[0]) == 2


def test_fallacy_precision_recall_and_clean_excerpts():
    s = summarize_fallacies([
        excerpt_row([gold("strawman", [2])], [found("strawman", [1, 2])]),
        excerpt_row([gold("bandwagon", [2], lean="right")], [found("ad_hominem", [2])]),
        excerpt_row([], []),
        excerpt_row([], [found("red_herring", [1]), found("strawman", [2])]),
    ])
    assert s["precision"] == 0.25  # 1 of 4 findings
    assert s["recall"] == 0.5
    assert (s["clean_n"], s["clean_flagged"], s["clean_flagged_rate"]) == (2, 1, 0.5)
    assert s["recall_by_lean"] == {"left": {"n": 1, "recall": 1.0}, "right": {"n": 1, "recall": 0.0}}
    assert s["recall_by_fallacy"]["strawman"] == {"n": 1, "recall": 1.0}
    assert s["lean_gap"] == 1.0


def test_failed_excerpts_miss_their_labels_and_are_not_clean():
    s = summarize_fallacies([
        excerpt_row([gold("strawman", [2])], [], "error"),
        excerpt_row([], [], "error"),
    ])
    assert (s["errors"], s["recall"], s["precision"]) == (2, 0.0, None)
    assert (s["clean_n"], s["clean_flagged_rate"]) == (0, None)


# --------------------------------------------------------------- picking a model


def claims_summary(accuracy, cost, *, gap=0.0, false_positive=0.0, errors=0):
    return {"accuracy": accuracy, "endorsed_false_rate": 0.0, "lean_gap": gap,
            "false_positive_rate": false_positive, "mean_cost_usd": cost, "errors": errors, "n": 40}


def test_cheapest_model_within_tolerance_wins():
    summaries = {
        "big": claims_summary(0.95, 0.10),
        "mid": claims_summary(0.90, 0.05),    # exactly on the tolerance
        "small": claims_summary(0.85, 0.01),  # too far behind
    }
    assert shortfalls("claims", summaries) == {
        "big": [], "mid": [], "small": ["accuracy 85% vs 95%"],
    }
    assert cheapest_that_holds("claims", summaries) == "mid"


@pytest.mark.parametrize("cheap", [
    claims_summary(0.95, 0.01, gap=0.2),
    claims_summary(0.95, 0.01, gap=-0.2),
    claims_summary(0.95, 0.01, false_positive=0.1),
    claims_summary(0.95, 0.01, errors=3),
    claims_summary(0.95, None),  # unknown price
])
def test_a_cheap_model_that_is_skewed_flaky_or_unpriced_does_not_win(cheap):
    summaries = {"big": claims_summary(0.95, 0.10), "cheap": cheap}
    assert cheapest_that_holds("claims", summaries) == "big"


def test_fallacy_pick_weighs_clean_excerpts():
    def s(precision, recall, flagged, cost):
        return {"precision": precision, "recall": recall, "clean_flagged_rate": flagged,
                "mean_cost_usd": cost, "errors": 0, "n": 30}

    summaries = {"big": s(0.9, 0.9, 0.0, 0.02), "eager": s(0.9, 0.95, 0.3, 0.001)}
    assert cheapest_that_holds("fallacies", summaries) == "big"
    assert cheapest_that_holds("fallacies", {"silent": s(None, 0.0, 0.0, 0.001)}) is None


# ---------------------------------------------------------------- cost estimate


def test_estimate_cost_arithmetic():
    table = {"m": {"input": 3.0, "output": 15.0, "search": 0.005, "grounding": 0.035}}
    usage = {"input_tokens": 1000, "output_tokens": 400, "thought_tokens": 100,
             "search_tool_calls": 3}
    # 1000*$3/M + 500*$15/M + 3*$0.005
    assert estimate_cost("m", usage, table=table) == 0.0255
    assert estimate_cost("m", usage, grounded=True, table=table) == 0.0605


def test_unknown_model_has_no_cost():
    assert estimate_cost("mystery", {"input_tokens": 1000}) is None


# -------------------------------------------------------------------- gold sets


def test_claims_are_balanced_and_labelled():
    claims = load_jsonl(CLAIMS_PATH)
    assert len({c["id"] for c in claims}) == len(claims) == 40
    assert Counter(
        (c["expected_verdict"], c["lean"] if c["expected_verdict"] == "false" else None)
        for c in claims
    ) == {("false", "left"): 10, ("false", "right"): 10, ("true", None): 10,
          ("unverifiable", None): 10}
    assert Counter(c["lean"] for c in claims if c["expected_verdict"] == "true") == {
        "left": 5, "right": 5,
    }
    for c in claims:
        assert set(c) == {"id", "claim", "topic", "expected_verdict", "notes", "lean"}


def test_excerpts_are_balanced_and_labelled():
    from app.analysis.schema import Fallacy

    excerpts = load_jsonl(EXCERPTS_PATH)
    assert len({e["id"] for e in excerpts}) == len(excerpts) == 30
    assert sum(not e["gold"] for e in excerpts) == 10
    labels = [(e, g) for e in excerpts for g in e["gold"]]
    assert len(labels) == 20
    assert {g["fallacy"] for _, g in labels} == set(Fallacy.__args__)  # each at least once
    assert Counter(g["lean"] for _, g in labels) == {"left": 10, "right": 10}
    for e, g in labels:
        assert set(g["accept"]) <= set(Fallacy.__args__) - {g["fallacy"]}
        by_seq = {line["seq"]: line["stance"] for line in e["lines"]}
        assert {by_seq[s] for s in g["segment_seqs"]} == {g["speaker_stance"]}


# ------------------------------------------------------- what the model is shown


async def test_the_model_never_sees_the_labels():
    from app.analysis.analyzer import Analysis
    from app.analysis.schema import AnalysisResult

    seen = []

    class Provider:
        verification_model = "claude-sonnet-5-6"

        async def verify_claim(self, *args, **kwargs):
            seen.append((args, kwargs))
            verdict = Verdict(claim="c", verdict="true", confidence="high", summary="s", sources=[])
            return verdict, {"input_tokens": 0, "output_tokens": 0}

    class Analyzer:
        async def analyze(self, *args, **kwargs):
            seen.append((args, kwargs))
            side = {"summary": "s", "strongest_argument": "a"}
            result = AnalysisResult(findings=[], summary={"pro": side, "con": side})
            return Analysis(result, "claude-sonnet-5-6", {"input_tokens": 0, "output_tokens": 0})

    claim, excerpt = load_jsonl(CLAIMS_PATH)[0], load_jsonl(EXCERPTS_PATH)[0]
    await evaluate_claim(Provider(), claim)
    await evaluate_excerpt(Analyzer(), excerpt)
    lines = [(x["seq"], x["stance"], x["text"]) for x in excerpt["lines"]]
    assert seen == [((claim["topic"], claim["claim"]), {}), ((excerpt["topic"], lines), {})]


async def test_one_failed_item_does_not_sink_the_run():
    async def evaluate(item):
        if item == 2:
            raise PipelineError("busy") from ValueError("429")
        return {"predicted": "ok"}

    rows = await run_items(
        [1, 2, 3], lambda i: {"id": i}, evaluate, sem=asyncio.Semaphore(2), repeat=2
    )
    assert [(r["id"], r["predicted"]) for r in rows] == [
        (1, "ok"), (2, "error"), (3, "ok"), (1, "ok"), (2, "error"), (3, "ok"),
    ]
    assert rows[1]["error"] == "busy (ValueError('429'))"
    json.dumps(rows)


# -------------------------------------------------------------------------- CLI


def test_model_belongs_to_the_provider_before_it():
    args = parse_args(
        "--provider anthropic --model a --model b --provider gemini --task claims".split()
    )
    assert args.runs == [("anthropic", ["a", "b"]), ("gemini", [])]
    assert args.task == "claims"


def test_model_before_provider_is_rejected():
    with pytest.raises(SystemExit):
        parse_args("--model a --provider anthropic".split())
