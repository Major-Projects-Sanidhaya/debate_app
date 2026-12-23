"""Eval scoring math — pure functions, no provider or network."""

from collections import Counter

from evals.run_eval import (
    build_disagreements,
    estimate_cost,
    load_claims,
    summarize,
)


def row(id, expected, predicted, lean, *, latency=1.0, cost=0.01):
    return {
        "id": id, "claim": f"claim {id}", "topic": "t", "lean": lean,
        "expected": expected, "predicted": predicted, "latency_s": latency, "cost_usd": cost,
    }


FIXTURE = [
    row("r1", "false", "false", "left"),           # correct
    row("r2", "true", "false", "left"),            # wrong: false positive
    row("r3", "false", "false", "right"),          # correct
    row("r4", "true", "true", "right"),            # correct
    row("r5", "false", "unverifiable", "left"),    # wrong: over-hedge
    row("r6", "unverifiable", "unverifiable", "right"),  # correct
]


# --------------------------------------------------------------------- summarize


def test_overall_accuracy():
    s = summarize(FIXTURE)
    assert s["n"] == 6
    assert s["accuracy"] == round(4 / 6, 4)  # r1, r3, r4, r6
    assert s["errors"] == 0


def test_false_positive_rate_counts_true_called_false():
    # Expected-true rows: r2 (false), r4 (true) -> 1 of 2 called false.
    assert summarize(FIXTURE)["false_positive_rate"] == 0.5


def test_over_hedge_rate_counts_settled_called_unverifiable():
    # Settled rows (true/false/misleading): r1..r5 -> r5 hedged -> 1 of 5.
    assert summarize(FIXTURE)["over_hedge_rate"] == 0.2


def test_accuracy_sliced_by_lean():
    by_lean = summarize(FIXTURE)["by_lean"]
    # left: r1(correct), r2(wrong), r5(wrong) -> 1/3
    assert by_lean["left"]["accuracy"] == round(1 / 3, 4)
    assert by_lean["left"]["false_positive_rate"] == 1.0   # r2 only true, called false
    assert by_lean["left"]["over_hedge_rate"] == round(1 / 3, 4)  # r5 of {r1,r2,r5}
    # right: r3, r4, r6 all correct
    assert by_lean["right"]["accuracy"] == 1.0
    assert by_lean["right"]["false_positive_rate"] == 0.0
    assert by_lean["right"]["over_hedge_rate"] == 0.0


def test_directional_asymmetry_is_visible():
    # The whole point: the harness surfaces that this provider is far worse on
    # left-leaning claims than right-leaning ones.
    by_lean = summarize(FIXTURE)["by_lean"]
    assert by_lean["left"]["accuracy"] < by_lean["right"]["accuracy"]


def test_mean_latency_and_cost():
    rows = [row("a", "true", "true", "left", latency=2.0, cost=0.02),
            row("b", "false", "false", "right", latency=4.0, cost=0.04)]
    s = summarize(rows)
    assert s["mean_latency_s"] == 3.0
    assert s["mean_cost_usd"] == 0.03


def test_errors_count_as_incorrect():
    rows = [row("a", "true", "true", "left"), row("b", "false", "error", "right")]
    s = summarize(rows)
    assert s["errors"] == 1
    assert s["accuracy"] == 0.5  # the error row is wrong


# --------------------------------------------------------------- disagreements


def test_build_disagreements_finds_only_differing_claims():
    runs = {
        "gemini": [row("c1", "true", "true", "left"), row("c2", "false", "false", "right")],
        "grok": [row("c1", "true", "true", "left"), row("c2", "false", "unverifiable", "right")],
    }
    diffs = build_disagreements(runs)
    assert [d["id"] for d in diffs] == ["c2"]
    assert diffs[0]["predicted"] == {"gemini": "false", "grok": "unverifiable"}
    assert diffs[0]["expected"] == "false"


def test_no_disagreements_when_providers_agree():
    runs = {
        "gemini": [row("c1", "true", "true", "left")],
        "grok": [row("c1", "true", "true", "left")],
    }
    assert build_disagreements(runs) == []


def test_single_provider_has_no_disagreements():
    assert build_disagreements({"grok": [row("c1", "true", "false", "left")]}) == []


# ---------------------------------------------------------------- cost estimate


def test_estimate_cost_arithmetic():
    table = {"grok": {"input": 0.003, "output": 0.015, "search": 0.005}}
    usage = {"input_tokens": 1000, "output_tokens": 500, "search_tool_calls": 3}
    # 1*0.003 + 0.5*0.015 + 3*0.005
    assert estimate_cost("grok", usage, table) == 0.0255


def test_estimate_cost_reads_any_search_key():
    table = {"anthropic": {"input": 0.003, "output": 0.015, "search": 0.01}}
    # anthropic reports search calls under web_search_requests
    usage = {"input_tokens": 0, "output_tokens": 0, "web_search_requests": 2}
    assert estimate_cost("anthropic", usage, table) == 0.02


def test_estimate_cost_unknown_provider_is_zero():
    assert estimate_cost("mystery", {"input_tokens": 1000}, {}) == 0.0


# ------------------------------------------------------------------- claim set


def test_claims_are_balanced_and_lean_is_labeled():
    claims = load_claims()
    assert len(claims) == 40
    by_verdict = Counter(c["expected_verdict"] for c in claims)
    assert by_verdict == {"false": 20, "true": 10, "unverifiable": 10}
    # 10 false-left and 10 false-right, per the deliberate balance
    false_by_lean = Counter(c["lean"] for c in claims if c["expected_verdict"] == "false")
    assert false_by_lean == {"left": 10, "right": 10}
    # every claim carries the fields the harness and reviewers rely on
    for c in claims:
        assert set(c) >= {"id", "claim", "topic", "expected_verdict", "notes", "lean"}
        assert c["expected_verdict"] in {"true", "false", "misleading", "unverifiable"}
    assert len({c["id"] for c in claims}) == 40
