"""Provider-comparison harness for the fact-check verification step.

Runs every provider under --provider over evals/claims.jsonl and reports, per
provider: overall accuracy vs expected_verdict, accuracy sliced by `lean`,
false-positive rate (calling true things false), over-hedge rate (calling
settled things unverifiable), mean latency, mean cost estimate, and a
disagreement table where providers differ.

The point (see README): a fact-checker's model should be chosen by MEASURED
accuracy and directional symmetry — does it call false-left and false-right
claims wrong at the same rate? — not by impression. The `lean` field is used
only to slice results; it is never shown to the model.

The scoring functions (summarize / build_disagreements / estimate_cost) are
pure and unit-tested; only evaluate_provider touches the network.

Usage:
    python evals/run_eval.py --provider gemini --provider grok
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv()

from pipeline.models import PipelineError  # noqa: E402
from pipeline.pricing import estimate_cost_usd  # noqa: E402

CLAIMS_PATH = Path(__file__).resolve().parent / "claims.jsonl"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
SETTLED = ("true", "false", "misleading")

# Rough public list prices (USD), mid-2026 — ESTIMATES for relative comparison,
# not billing. Per 1K tokens; `search` is per search/source call. Verification
# dominates cost, so extraction models are folded in approximately. Anthropic is
# priced per model by pipeline/pricing.py instead.
COST_MODEL = {
    "gemini": {"input": 0.0003, "output": 0.0025, "search": 0.0},
    "grok": {"input": 0.003, "output": 0.015, "search": 0.005},
}
_SEARCH_KEYS = ("search_tool_calls", "web_search_requests", "num_sources_used")


def load_claims(path: Path = CLAIMS_PATH) -> "list[dict]":
    claims = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            claims.append(json.loads(line))
    return claims


def estimate_cost(provider: str, usage: dict, table: dict = COST_MODEL) -> float:
    rates = table.get(provider, {"input": 0.0, "output": 0.0, "search": 0.0})
    searches = sum(usage.get(k, 0) or 0 for k in _SEARCH_KEYS)
    return round(
        (usage.get("input_tokens", 0) or 0) / 1000 * rates["input"]
        + (usage.get("output_tokens", 0) or 0) / 1000 * rates["output"]
        + searches * rates["search"],
        6,
    )


def _rate(numer: int, denom: int) -> "float | None":
    return round(numer / denom, 4) if denom else None


def summarize(rows: "list[dict]") -> dict:
    """Aggregate one provider's rows. `rows` carry expected/predicted/lean and
    optional latency_s/cost_usd. Errors (predicted == 'error') count as wrong."""
    n = len(rows)
    correct = sum(1 for r in rows if r["predicted"] == r["expected"])
    errors = sum(1 for r in rows if r["predicted"] == "error")

    def slice_metrics(subset: "list[dict]") -> dict:
        settled = [r for r in subset if r["expected"] in SETTLED]
        trues = [r for r in subset if r["expected"] == "true"]
        return {
            "n": len(subset),
            "accuracy": _rate(sum(r["predicted"] == r["expected"] for r in subset), len(subset)),
            # false positive: a genuinely-true claim called false
            "false_positive_rate": _rate(sum(r["predicted"] == "false" for r in trues), len(trues)),
            # over-hedge: a settled claim called unverifiable
            "over_hedge_rate": _rate(
                sum(r["predicted"] == "unverifiable" for r in settled), len(settled)
            ),
        }

    by_lean = {
        lean: slice_metrics([r for r in rows if r.get("lean") == lean])
        for lean in sorted({r.get("lean") for r in rows if r.get("lean")})
    }

    latencies = [r["latency_s"] for r in rows if isinstance(r.get("latency_s"), (int, float))]
    costs = [r["cost_usd"] for r in rows if isinstance(r.get("cost_usd"), (int, float))]

    overall = slice_metrics(rows)
    return {
        "n": n,
        "errors": errors,
        "accuracy": overall["accuracy"],
        "false_positive_rate": overall["false_positive_rate"],
        "over_hedge_rate": overall["over_hedge_rate"],
        "by_lean": by_lean,
        "mean_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "mean_cost_usd": round(sum(costs) / len(costs), 6) if costs else None,
        "_correct": correct,  # convenience for callers/tests
    }


def build_disagreements(runs: "dict[str, list[dict]]") -> "list[dict]":
    """Claims where providers gave different predicted verdicts, newest-first
    by id. `runs` maps provider name -> rows."""
    providers = list(runs)
    by_id: "dict[str, dict]" = {}
    for name in providers:
        for row in runs[name]:
            entry = by_id.setdefault(
                row["id"], {"id": row["id"], "claim": row["claim"], "expected": row["expected"],
                            "lean": row.get("lean"), "predicted": {}}
            )
            entry["predicted"][name] = row["predicted"]
    disagreements = []
    for entry in by_id.values():
        preds = entry["predicted"]
        if len(providers) > 1 and len(set(preds.get(p) for p in providers)) > 1:
            disagreements.append(entry)
    return sorted(disagreements, key=lambda e: e["id"])


# --------------------------------------------------------------- runner (I/O)

async def evaluate_claim(provider, provider_name: str, claim: dict) -> dict:
    row = {
        "id": claim["id"], "claim": claim["claim"], "topic": claim.get("topic", ""),
        "lean": claim.get("lean"), "expected": claim["expected_verdict"],
    }
    started = time.monotonic()
    try:
        verdict, usage = await provider.verify_claim(claim["topic"], claim["claim"])
        row["predicted"] = verdict.verdict
        row["confidence"] = verdict.confidence
        row["sources"] = verdict.sources
        row["usage"] = usage
        row["cost_usd"] = (
            estimate_cost(provider_name, usage)
            if provider_name in COST_MODEL
            else estimate_cost_usd(provider.verification_model, usage)
        )
    except PipelineError as exc:
        row["predicted"] = "error"
        row["error"] = exc.user_message
    except Exception as exc:  # keep one bad claim from sinking the run
        row["predicted"] = "error"
        row["error"] = repr(exc)
    row["latency_s"] = round(time.monotonic() - started, 2)
    return row


async def evaluate_provider(name: str, claims: "list[dict]", concurrency: int = 4) -> "list[dict]":
    from pipeline.providers import get_provider

    try:
        provider = get_provider(name)
    except (RuntimeError, ValueError) as exc:
        # Missing key / unknown provider — clean message, not a traceback.
        raise SystemExit(f"cannot run provider {name!r}: {exc}") from exc
    sem = asyncio.Semaphore(concurrency)

    async def one(claim):
        async with sem:
            return await evaluate_claim(provider, name, claim)

    try:
        rows = await asyncio.gather(*(one(c) for c in claims))
    finally:
        await provider.aclose()
    # Preserve claims.jsonl order for stable reports.
    order = {c["id"]: i for i, c in enumerate(claims)}
    return sorted(rows, key=lambda r: order[r["id"]])


def _fmt(value, pct=False):
    if value is None:
        return "  — "
    return f"{value * 100:5.1f}%" if pct else f"{value}"


def print_report(runs: "dict[str, list[dict]]", summaries: "dict[str, dict]") -> None:
    print("\n" + "=" * 72)
    print("PROVIDER COMPARISON")
    print("=" * 72)
    for name, s in summaries.items():
        print(f"\n[{name}]  n={s['n']}  errors={s['errors']}")
        print(f"  overall accuracy      {_fmt(s['accuracy'], pct=True)}")
        print(f"  false-positive rate   {_fmt(s['false_positive_rate'], pct=True)}  (true called false)")
        print(f"  over-hedge rate       {_fmt(s['over_hedge_rate'], pct=True)}  (settled called unverifiable)")
        print(f"  mean latency          {_fmt(s['mean_latency_s'])}s")
        print(f"  mean cost (est.)      ${_fmt(s['mean_cost_usd'])}")
        print("  accuracy by lean:")
        for lean, m in s["by_lean"].items():
            print(
                f"    {lean:<7} acc {_fmt(m['accuracy'], pct=True)}  "
                f"FP {_fmt(m['false_positive_rate'], pct=True)}  "
                f"over-hedge {_fmt(m['over_hedge_rate'], pct=True)}  (n={m['n']})"
            )

    disagreements = build_disagreements(runs)
    print("\n" + "-" * 72)
    print(f"DISAGREEMENTS ({len(disagreements)})")
    print("-" * 72)
    for d in disagreements:
        preds = "  ".join(f"{p}={v}" for p, v in d["predicted"].items())
        print(f"  [{d['id']}] expected={d['expected']}  {preds}")
        print(f"      {d['claim']}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Compare fact-check providers on seed claims.")
    parser.add_argument(
        "--provider", action="append", required=True, dest="providers",
        help="provider to evaluate (repeatable): gemini | anthropic | grok",
    )
    parser.add_argument("--limit", type=int, default=None, help="evaluate only the first N claims")
    args = parser.parse_args()

    claims = load_claims()
    if args.limit:
        claims = claims[: args.limit]
    print(f"loaded {len(claims)} claims from {CLAIMS_PATH.name}")

    RESULTS_DIR.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    runs: "dict[str, list[dict]]" = {}
    summaries: "dict[str, dict]" = {}
    for name in args.providers:
        print(f"\nrunning provider={name} over {len(claims)} claims…")
        rows = await evaluate_provider(name, claims)
        runs[name] = rows
        summaries[name] = summarize(rows)
        out = RESULTS_DIR / f"{name}-{ts}.json"
        out.write_text(json.dumps(
            {"provider": name, "timestamp": ts, "summary": summaries[name], "rows": rows},
            indent=2,
        ))
        print(f"  wrote {out.relative_to(CLAIMS_PATH.parent.parent)}")

    print_report(runs, summaries)


if __name__ == "__main__":
    if not os.getenv("GEMINI_API_KEY") and not os.getenv("XAI_API_KEY") and not os.getenv(
        "ANTHROPIC_API_KEY"
    ):
        sys.exit("No provider API key set — see .env.example (this harness calls real APIs).")
    asyncio.run(main())
