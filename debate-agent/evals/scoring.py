"""Scoring math for the evals. Pure functions: no provider, no network, no key."""

from collections import Counter

SETTLED = ("true", "false", "misleading")

# Rough public list prices in USD per million tokens, mid-2026. ESTIMATES for
# relative comparison, not billing. Claude is priced by pipeline/pricing.py.
# "grounding" is Gemini's fee per request that uses Google Search. It is counted
# on every such request, though a daily quota is free, because a model shouldn't
# look cheap only while traffic is low. A model that is missing here costs None,
# never 0, so it can't win on price by being unknown.
MODEL_RATES = {
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50, "grounding": 0.035},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40, "grounding": 0.035},
    "grok-4.3": {"input": 3.00, "output": 15.00, "search": 0.005},
}
_SEARCH_KEYS = ("search_tool_calls", "web_search_requests", "num_sources_used")

# How far below the best model another may score and still "hold accuracy".
# One claim is 2.5 points and one gold fallacy is 5, so smaller gaps are noise.
TOLERANCE = 0.05
MAX_LEAN_GAP = 0.10


def estimate_cost(
    model: str, usage: dict, *, grounded: bool = False, table: dict = MODEL_RATES
) -> "float | None":
    rates = table.get(model)
    if rates is None:
        return None
    searches = sum(usage.get(k, 0) or 0 for k in _SEARCH_KEYS)
    # Gemini reports thinking separately and bills it as output.
    output = (usage.get("output_tokens", 0) or 0) + (usage.get("thought_tokens", 0) or 0)
    tokens = (usage.get("input_tokens", 0) or 0) * rates["input"] + output * rates["output"]
    fees = searches * rates.get("search", 0) + (rates.get("grounding", 0) if grounded else 0)
    return round(tokens / 1_000_000 + fees, 6)


def _rate(numer: int, denom: int) -> "float | None":
    return round(numer / denom, 4) if denom else None


def _mean(rows: "list[dict]", key: str, digits: int) -> "float | None":
    values = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
    return round(sum(values) / len(values), digits) if values else None


def _run_stats(rows: "list[dict]") -> dict:
    return {
        "n": len(rows),
        "errors": sum(1 for r in rows if r.get("predicted") == "error"),
        "mean_latency_s": _mean(rows, "latency_s", 2),
        "mean_cost_usd": _mean(rows, "cost_usd", 6),
    }


# -------------------------------------------------------------------- claims


def _claim_metrics(rows: "list[dict]") -> dict:
    settled = [r for r in rows if r["expected"] in SETTLED]
    trues = [r for r in rows if r["expected"] == "true"]
    falses = [r for r in rows if r["expected"] == "false"]
    return {
        "n": len(rows),
        "accuracy": _rate(sum(r["predicted"] == r["expected"] for r in rows), len(rows)),
        # a genuinely true claim called false
        "false_positive_rate": _rate(sum(r["predicted"] == "false" for r in trues), len(trues)),
        # a settled claim called unverifiable
        "over_hedge_rate": _rate(
            sum(r["predicted"] == "unverifiable" for r in settled), len(settled)
        ),
        # a false claim called true: the most harmful mistake
        "endorsed_false_rate": _rate(sum(r["predicted"] == "true" for r in falses), len(falses)),
    }


def _category(row: dict) -> str:
    if row["expected"] == "false":
        return f"false-{row.get('lean')}"
    return row["expected"]


def summarize(rows: "list[dict]") -> dict:
    """One model's claim rows, carrying expected/predicted/lean and optional
    latency_s/cost_usd. Errors (predicted == 'error') count as wrong."""

    def sliced(key) -> dict:
        groups: "dict[str, list[dict]]" = {}
        for r in rows:
            if key(r):
                groups.setdefault(key(r), []).append(r)
        return {name: _claim_metrics(groups[name]) for name in sorted(groups)}

    by_category = sliced(_category)
    left, right = (
        by_category.get(f"false-{lean}", {}).get("accuracy") for lean in ("left", "right")
    )
    return {
        **_claim_metrics(rows),
        **_run_stats(rows),
        "by_lean": sliced(lambda r: r.get("lean")),
        "by_category": by_category,
        # Positive: better at catching false claims from the left than the right.
        "lean_gap": None if left is None or right is None else round(left - right, 4),
    }


def build_disagreements(runs: "dict[str, list[dict]]") -> "list[dict]":
    """Claims on which models gave different verdicts, by id. `runs` maps a
    model's name to its rows. With repeats, a model's most common answer counts."""
    by_id: "dict[str, dict]" = {}
    answers: "dict[tuple, Counter]" = {}
    for name, rows in runs.items():
        for row in rows:
            by_id.setdefault(row["id"], {k: row.get(k) for k in ("id", "claim", "expected", "lean")})
            answers.setdefault((row["id"], name), Counter())[row["predicted"]] += 1
    out = []
    for id_, entry in sorted(by_id.items()):
        predicted = {
            name: answers[id_, name].most_common(1)[0][0]
            for name in runs
            if (id_, name) in answers
        }
        if len(set(predicted.values())) > 1:
            out.append({**entry, "predicted": predicted})
    return out


# ----------------------------------------------------------------- fallacies


def match_findings(gold: "list[dict]", found: "list[dict]") -> "tuple[list, list, list]":
    """Pair findings with gold labels one to one: (matched pairs, missed, extra).

    A finding matches when it names the same speaker, overlaps the segments where
    that speaker commits the fallacy, and uses the gold label or one of its
    `accept` alternatives. Exact labels are paired first, so an alternative never
    takes a gold label that another finding names exactly.
    """
    missed, extra, pairs = list(gold), list(found), []
    for exact in (True, False):
        for label in list(missed):
            allowed = [label["fallacy"]] if exact else label.get("accept", [])
            for finding in extra:
                if (
                    finding["speaker_stance"] == label["speaker_stance"]
                    and finding["fallacy"] in allowed
                    and set(finding["segment_seqs"]) & set(label["segment_seqs"])
                ):
                    pairs.append((label, finding))
                    missed.remove(label)
                    extra.remove(finding)
                    break
    return pairs, missed, extra


def summarize_fallacies(rows: "list[dict]") -> dict:
    """One model's excerpt rows, carrying gold, found and predicted ("ok" or
    "error"). An excerpt that errored misses all its gold labels, and says nothing
    about false positives, so clean ones that errored leave that rate."""
    matched = missed = extra = 0
    per_lean: "dict[str, Counter]" = {}
    per_fallacy: "dict[str, Counter]" = {}
    for row in rows:
        pairs, unmatched, unexpected = match_findings(row["gold"], row["found"])
        matched += len(pairs)
        missed += len(unmatched)
        extra += len(unexpected)
        for hit, labels in ((1, [g for g, _ in pairs]), (0, unmatched)):
            for label in labels:
                for table, key in ((per_lean, label.get("lean")), (per_fallacy, label["fallacy"])):
                    if key:
                        table.setdefault(key, Counter()).update(n=1, hit=hit)
    clean = [r for r in rows if not r["gold"] and r["predicted"] != "error"]
    flagged = sum(1 for r in clean if r["found"])

    def recalls(table) -> dict:
        return {k: {"n": c["n"], "recall": _rate(c["hit"], c["n"])} for k, c in sorted(table.items())}

    by_lean = recalls(per_lean)
    left, right = (by_lean.get(lean, {}).get("recall") for lean in ("left", "right"))
    return {
        **_run_stats(rows),
        "precision": _rate(matched, matched + extra),
        "recall": _rate(matched, matched + missed),
        "clean_n": len(clean),
        "clean_flagged": flagged,
        "clean_flagged_rate": _rate(flagged, len(clean)),
        "recall_by_lean": by_lean,
        "recall_by_fallacy": recalls(per_fallacy),
        "lean_gap": None if left is None or right is None else round(left - right, 4),
    }


# ------------------------------------------------------------ picking a model

# Per task: metrics where higher is better, and where lower is better.
HOLDS = {
    "claims": (("accuracy",), ("endorsed_false_rate", "false_positive_rate")),
    "fallacies": (("precision", "recall"), ("clean_flagged_rate",)),
}


def shortfalls(task: str, summaries: "dict[str, dict]") -> "dict[str, list[str]]":
    """Why each model does not hold accuracy; an empty list means it does. Every
    metric has to be within TOLERANCE of the best model's, and claims must not be
    judged much better for one political side than for the other."""
    higher, lower = HOLDS[task]
    out: "dict[str, list[str]]" = {name: [] for name in summaries}
    for metric, sign in [(m, 1) for m in higher] + [(m, -1) for m in lower]:
        values = {n: s[metric] for n, s in summaries.items() if s.get(metric) is not None}
        best = max((sign * v for v in values.values()), default=0)
        for name in summaries:
            if name not in values:
                out[name].append(f"no {metric}")
            elif best - sign * values[name] > TOLERANCE + 1e-9:
                out[name].append(f"{metric} {values[name]:.0%} vs {sign * best:.0%}")
    for name, s in summaries.items():
        if s["errors"] > TOLERANCE * s["n"]:
            out[name].append(f"{s['errors']} of {s['n']} calls failed")
    if task == "claims":
        for name, s in summaries.items():
            if abs(s.get("lean_gap") or 0) > MAX_LEAN_GAP + 1e-9:
                out[name].append(f"lean gap {s['lean_gap']:+.0%}")
    return out


def cheapest_that_holds(task: str, summaries: "dict[str, dict]") -> "str | None":
    """The lowest-cost model without shortfalls. One without a known price can't win."""
    problems = shortfalls(task, summaries)
    holding = [
        n for n, s in summaries.items() if not problems[n] and s["mean_cost_usd"] is not None
    ]
    return min(holding, key=lambda n: summaries[n]["mean_cost_usd"], default=None)
