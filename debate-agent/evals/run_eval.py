"""Evals for the two LLM tasks: which is the cheapest model that holds accuracy?

- claims:    40 factual claims (claims.jsonl) through the same quick fact check
             the agent runs, web search included.
- fallacies: 30 debate excerpts (excerpts.jsonl), 10 of them clean, through
             debate-api's fallacy prompt and its server-side validation.

The gold labels, `lean` included, are only used to score. Models never see them.
The scoring math is in scoring.py. This file calls real APIs and costs money.

    python evals/run_eval.py --provider anthropic --model claude-haiku-5-5 \\
        --model claude-sonnet-5-6 --provider gemini
    python evals/run_eval.py --provider anthropic --task fallacies --repeat 3

--model belongs to the --provider before it; without one, the provider's
configured model runs. Results are written to evals/results/.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Appended, so debate-api's own `scripts` and `tests` never shadow this service's.
sys.path.append(str(ROOT.parent / "debate-api"))

import structlog  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from evals.scoring import (  # noqa: E402
    build_disagreements,
    cheapest_that_holds,
    estimate_cost,
    shortfalls,
    summarize,
    summarize_fallacies,
)
from pipeline.models import PipelineError  # noqa: E402
from pipeline.pricing import MODEL_PRICES, estimate_cost_usd  # noqa: E402

CLAIMS_PATH = ROOT / "evals" / "claims.jsonl"
EXCERPTS_PATH = ROOT / "evals" / "excerpts.jsonl"
RESULTS_DIR = ROOT / "evals" / "results"
TASKS = ("claims", "fallacies")
# debate-api's own default for ANALYSIS_MODEL (app/config.py).
DEFAULT_ANALYSIS_MODEL = "claude-sonnet-5-6"


def load_jsonl(path: Path) -> "list[dict]":
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def cost_of(model: str, usage: dict, *, grounded: bool = False) -> "float | None":
    if model in MODEL_PRICES:
        return estimate_cost_usd(model, usage)
    return estimate_cost(model, usage, grounded=grounded)


# ------------------------------------------------------------------ one item


async def evaluate_claim(provider, claim: dict) -> dict:
    # Only the topic and the claim itself reach the model.
    verdict, usage = await provider.verify_claim(claim["topic"], claim["claim"])
    return {
        "predicted": verdict.verdict,
        "confidence": verdict.confidence,
        "summary": verdict.summary,
        "sources": verdict.sources,
        "usage": usage,
        "cost_usd": cost_of(provider.verification_model, usage, grounded=True),
    }


class JsonAnalyzer:
    """Gemini and Grok: debate-api's prompt and validation over complete_json.
    debate-api itself only runs Claude, so this shows what a port would score."""

    def __init__(self, provider, model: str):
        self._provider = provider
        self._model = model

    async def analyze(self, topic, lines):
        from app.analysis.analyzer import Analysis
        from app.analysis.prompt import SYSTEM, user_prompt
        from app.analysis.schema import AnalysisResult, validate_result

        schema = json.dumps(AnalysisResult.model_json_schema())
        data, usage = await self._provider.complete_json(
            f"{SYSTEM}\n\nReturn only a JSON object that matches this JSON schema:\n{schema}",
            user_prompt(topic, lines),
            model=self._model,
        )
        return Analysis(validate_result(data, lines), self._model, usage)


async def evaluate_excerpt(analyzer, excerpt: dict) -> dict:
    from app.analysis.schema import Line

    # Only the topic and the lines reach the model.
    lines = [Line(x["seq"], x["stance"], x["text"]) for x in excerpt["lines"]]
    result, model, usage = await analyzer.analyze(excerpt["topic"], lines)
    return {
        "predicted": "ok",
        "found": [f.model_dump() for f in result.findings],
        "usage": usage,
        "cost_usd": cost_of(model, usage),
    }


# ----------------------------------------------------------------- one model


async def run_items(items: "list[dict]", base_row, evaluate, *, sem: asyncio.Semaphore, repeat: int):
    """Rows in the order of `items`. A failed item becomes an "error" row, so one
    bad call can't sink the run."""

    async def one(item):
        row = base_row(item)
        async with sem:
            started = time.monotonic()
            try:
                row.update(await evaluate(item))
            except Exception as exc:
                message = exc.user_message if isinstance(exc, PipelineError) else repr(exc)
                cause = f" ({exc.__cause__!r})" if exc.__cause__ else ""
                row.update(predicted="error", error=message + cause)
            row["latency_s"] = round(time.monotonic() - started, 2)
        return row

    return list(await asyncio.gather(*(one(i) for _ in range(repeat) for i in items)))


def make_provider(name: str, model: "str | None"):
    from pipeline.providers import get_provider

    try:
        provider = get_provider(name)
    except (RuntimeError, ValueError) as exc:  # missing key or unknown provider
        raise SystemExit(f"cannot run provider {name!r}: {exc}") from exc
    if model:
        provider.verification_model = model
    return provider


def default_model(task: str, provider_name: str, provider) -> str:
    if task == "fallacies" and provider_name == "anthropic":
        return os.getenv("ANALYSIS_MODEL") or DEFAULT_ANALYSIS_MODEL
    return provider.verification_model


async def run_claims(provider, claims, **options) -> "list[dict]":
    def base_row(c):
        return {k: c[k] for k in ("id", "claim", "topic", "lean")} | {
            "expected": c["expected_verdict"]
        }

    return await run_items(claims, base_row, lambda c: evaluate_claim(provider, c), **options)


async def run_fallacies(provider_name, provider, model, excerpts, **options) -> "list[dict]":
    def base_row(e):
        return {"id": e["id"], "topic": e["topic"], "gold": e["gold"], "found": []}

    if provider_name != "anthropic":
        analyzer = JsonAnalyzer(provider, model)
        return await run_items(
            excerpts, base_row, lambda e: evaluate_excerpt(analyzer, e), **options
        )

    import anthropic
    from app.analysis.analyzer import AnthropicAnalyzer

    async with anthropic.AsyncAnthropic() as client:
        analyzer = AnthropicAnalyzer(api_key="", model=model, client=client)
        return await run_items(
            excerpts, base_row, lambda e: evaluate_excerpt(analyzer, e), **options
        )


# -------------------------------------------------------------------- report


def _pct(value) -> str:
    return "—" if value is None else f"{value:.0%}"


def _signed(value) -> str:
    return "—" if value is None else f"{value * 100:+.0f} pts"


def _table(rows: "list[tuple]", names: "list[str]") -> None:
    width = max(len(label) for label, _ in rows) + 2
    columns = [max(len(n), 9) + 2 for n in names]
    print(" " * width + "".join(n.rjust(w) for n, w in zip(names, columns)))
    for label, values in rows:
        print(label.ljust(width) + "".join(v.rjust(w) for v, w in zip(values, columns)))


def print_report(task: str, runs: "dict[str, list[dict]]", summaries: "dict[str, dict]") -> None:
    names = list(summaries)
    all_s = list(summaries.values())

    def line(label, get, fmt=_pct):
        return (label, [fmt(get(s)) for s in all_s])

    def slices(field, metric, label):
        keys = sorted({k for s in all_s for k in s[field]})
        return [
            line(f"  {label} {k}", lambda s, k=k: s[field].get(k, {}).get(metric)) for k in keys
        ]

    print(f"\n=== {task} ===")
    if task == "claims":
        rows = [
            line("accuracy", lambda s: s["accuracy"]),
            *slices("by_category", "accuracy", "on"),
            *slices("by_lean", "accuracy", "lean"),
            line("lean gap (false-left minus false-right)", lambda s: s["lean_gap"], _signed),
            line("over-hedge (settled called unverifiable)", lambda s: s["over_hedge_rate"]),
            line("true called false", lambda s: s["false_positive_rate"]),
            line("false called true", lambda s: s["endorsed_false_rate"]),
        ]
    else:
        rows = [
            line("precision", lambda s: s["precision"]),
            line("recall", lambda s: s["recall"]),
            *slices("recall_by_lean", "recall", "lean"),
            line("clean excerpts flagged", lambda s: s["clean_flagged_rate"]),
        ]
    rows += [
        line("mean latency", lambda s: s["mean_latency_s"], lambda v: "—" if v is None else f"{v:.1f}s"),
        line("mean cost (est.)", lambda s: s["mean_cost_usd"], lambda v: "—" if v is None else f"${v:.4f}"),
        line("failed calls", lambda s: s["errors"], str),
        line("calls", lambda s: s["n"], str),
    ]
    _table(rows, names)

    for name in names:
        errors = sorted({r["error"] for r in runs[name] if r["predicted"] == "error"})
        for error in errors[:3]:
            print(f"  ! {name}: {error[:200]}")

    if task == "claims":
        for d in build_disagreements(runs):
            answers = "  ".join(f"{n}={v}" for n, v in d["predicted"].items())
            print(f"  [{d['id']}] expected={d['expected']}  {answers}\n      {d['claim']}")

    if len(names) > 1:
        print()
        for name, problems in shortfalls(task, summaries).items():
            print(f"  {name}: {'holds accuracy' if not problems else '; '.join(problems)}")
        print(f"  cheapest that holds accuracy: {cheapest_that_holds(task, summaries) or 'none'}")


# ----------------------------------------------------------------------- CLI


class _AddProvider(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        namespace.runs = [*(namespace.runs or []), (value, [])]


class _AddModel(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        if not namespace.runs:
            parser.error("--model must come after the --provider it belongs to")
        namespace.runs[-1][1].append(value)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compare models on the debate app's LLM tasks.")
    parser.add_argument(
        "--provider", action=_AddProvider, dest="runs", required=True,
        choices=("anthropic", "gemini", "grok"), help="repeatable",
    )
    parser.add_argument(
        "--model", action=_AddModel, dest="runs", default=argparse.SUPPRESS,
        help="model id for the --provider before it; repeatable",
    )
    parser.add_argument("--task", choices=(*TASKS, "all"), default="all")
    parser.add_argument("--limit", type=int, help="only the first N items of each set")
    parser.add_argument("--repeat", type=int, default=1, help="ask everything N times")
    parser.add_argument("--concurrency", type=int, default=8, help="parallel calls, all models together")
    args = parser.parse_args(argv)
    if args.repeat < 1 or args.concurrency < 1:
        parser.error("--repeat and --concurrency must be at least 1")
    return args


async def evaluate_model(task, provider_name, model, items, **options):
    provider = make_provider(provider_name, model)
    model = model or default_model(task, provider_name, provider)
    try:
        if task == "claims":
            rows = await run_claims(provider, items, **options)
        else:
            rows = await run_fallacies(provider_name, provider, model, items, **options)
    finally:
        await provider.aclose()
    summary = summarize(rows) if task == "claims" else summarize_fallacies(rows)

    RESULTS_DIR.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = RESULTS_DIR / f"{task}-{model.replace('/', '_')}-{ts}.json"
    out.write_text(json.dumps(
        {"task": task, "provider": provider_name, "model": model, "timestamp": ts,
         "summary": summary, "rows": rows},
        indent=2,
    ))
    print(f"  wrote {out.relative_to(ROOT)}")
    return model, rows, summary


async def main(argv=None) -> None:
    args = parse_args(argv)
    # Shared by all models: API limits count concurrent requests per account, and a
    # rate-limited call would be scored as the model's mistake.
    options = {"sem": asyncio.Semaphore(args.concurrency), "repeat": args.repeat}
    pairs = list(dict.fromkeys((p, m) for p, models in args.runs for m in (models or [None])))
    for provider_name, model in pairs:  # a missing key stops the run before it costs anything
        await make_provider(provider_name, model).aclose()

    reports = []
    for task in TASKS if args.task == "all" else (args.task,):
        items = load_jsonl(CLAIMS_PATH if task == "claims" else EXCERPTS_PATH)[: args.limit]
        print(f"{task}: {len(items)} items x {args.repeat}, {len(pairs)} model(s)")
        results = await asyncio.gather(
            *(evaluate_model(task, p, m, items, **options) for p, m in pairs)
        )
        reports.append((task, {m: rows for m, rows, _ in results}, {m: s for m, _, s in results}))
    for report in reports:
        print_report(*report)


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")
    # The report replaces the pipeline's per-call logs.
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    asyncio.run(main())
