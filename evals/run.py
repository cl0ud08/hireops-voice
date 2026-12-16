"""Live LLM eval runner (run manually; SPEC §5 Phase 2). Synthetic data only.

    uv run --project backend python -m evals.run --suite scoring            # labeled pairs
    uv run --project backend python -m evals.run --suite scoring --record   # + save fixtures
    uv run --project backend python -m evals.run --suite scoring --limit 10 # cap this run
    uv run --project backend python -m evals.run --suite scoring --replay   # fixtures, no LLM

Scores only pairs the developer has labeled (evals/datasets/labels.jsonl), one request at a
time, through core/llm.py (traced, cost and latency logged). Requirements are extracted once
per JD. Rate limits back off 10 s, 30 s, 60 s; a pair that still fails is recorded as failed.
Progress is saved after every pair (data/eval_scoring_state.json, git-ignored), so a run cut
short by free-tier quotas continues where it stopped; --fresh starts over.

Refuses a paid provider unless --allow-paid: live evals are meant for the Gemini free tier.
Writes evals/results/<date>-scoring-<model>.md and .json.
"""

import argparse
import asyncio
import json
import logging
import sys
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from evals.baseline import score_pairs
from evals.dataset import EVALS_DIR, LABELS_PATH, PAIRS_PATH, Pair, load_labels, load_pairs
from evals.metrics import INDICATIVE_BELOW, Scored, percentile, ranking_report
from hireops.agent.scoring import JobInput, extract_requirements, score_application
from hireops.core.config import get_settings
from hireops.core.llm import (
    FREE_TIER_COST_LABEL,
    LLMProvider,
    LLMResult,
    LLMTransientError,
    RecordingLLM,
    ReplayLLM,
    Tracer,
    Usage,
    cost_label,
    create_llm,
    total_cost,
)
from hireops.core.pdf_text import extract_text
from hireops.core.scoring import PROMPT_VERSION, REQUIREMENTS_OPERATION, Requirement

logger = logging.getLogger("evals.run")

FIXTURES_DIR = EVALS_DIR / "fixtures" / "scoring"
RESULTS_DIR = EVALS_DIR / "results"
STATE_PATH = Path("data") / "eval_scoring_state.json"
BACKOFF_SECONDS = (10, 30, 60)
# Phase 1 parse cost per resume on gemini-3.5-flash-lite (estimated paid-tier, incl. embedding):
# evals/results/2026-12-15-phase1-parse-gemini.md. Added to give a full cost per candidate.
PARSE_COST_PER_CANDIDATE_USD = 0.00112
DISAGREEMENTS_SHOWN = 5

Sleep = Callable[[float], Awaitable[None]]


class BackoffLLM:
    """Retries a rate-limited or otherwise transient call after 10 s, 30 s and 60 s."""

    def __init__(
        self,
        inner: LLMProvider,
        delays: tuple[float, ...] = BACKOFF_SECONDS,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._delays = delays
        self._sleep = sleep
        self.name = inner.name
        self.model = inner.model

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        for delay in (*self._delays, None):
            try:
                return await self._inner.structured(
                    system=system, user=user, schema=schema, operation=operation
                )
            except LLMTransientError as exc:
                if delay is None:
                    raise
                logger.warning("%s: %s; retrying in %ss", operation, exc, delay)
                await self._sleep(delay)
        raise AssertionError("unreachable")


# --- run ---------------------------------------------------------------------------------------


def new_state(model: str, provider: str) -> dict[str, Any]:
    return {
        "suite": "scoring",
        "model": model,
        "provider": provider,
        "prompt_version": PROMPT_VERSION,
        "requirements": {},
        "results": {},
    }


def job_input(data_dir: Path, jd_file: str) -> JobInput:
    jd = json.loads((data_dir / jd_file).read_text())
    return JobInput(
        title=jd["title"],
        jd_text=jd["jd_text"],
        must_haves=jd["must_haves"],
        nice_to_haves=jd["nice_to_haves"],
    )


async def run_suite(
    pairs: list[Pair],
    *,
    data_dir: Path,
    llm: LLMProvider,
    state: dict[str, Any],
    save: Callable[[dict[str, Any]], None] = lambda _: None,
    pause_seconds: float = 0.0,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any]:
    """Score `pairs` not yet in `state`, saving after each. Returns the state."""
    todo = [p for p in pairs if p.id not in state["results"]]
    for number, pair in enumerate(todo, start=1):
        job = job_input(data_dir, pair.jd)
        record: dict[str, Any] = {"jd": pair.jd}
        try:
            if pair.jd not in state["requirements"]:
                requirements, call = await extract_requirements(llm, job)
                state["requirements"][pair.jd] = {
                    "requirements": [r.model_dump(mode="json") for r in requirements],
                    "usage": call.usage.model_dump(mode="json"),
                }
                save(state)
            requirements = [
                Requirement.model_validate(r)
                for r in state["requirements"][pair.jd]["requirements"]
            ]
            resume_text = extract_text((data_dir / pair.resume).read_bytes())
            result = await score_application(
                llm, job=job, resume_text=resume_text, requirements=requirements
            )
            record |= {
                "status": "ok",
                "score": result.rationale.score,
                "rationale": result.rationale.model_dump(mode="json"),
                "calls": [c.model_dump(mode="json") for c in result.calls],
            }
        except Exception as exc:  # recorded and reported; the run continues
            logger.error("pair %s failed: %s: %s", pair.id, type(exc).__name__, exc)
            record |= {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        state["results"][pair.id] = record
        save(state)
        score = record.get("score", "-")
        logger.info("[%d/%d] %s score=%s", number, len(todo), pair.id, score)
        if pause_seconds and number < len(todo):
            await sleep(pause_seconds)
    return state


# --- report ------------------------------------------------------------------------------------


def _fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _usage(raw: dict[str, Any]) -> Usage:
    return Usage.model_validate(raw)


def label_on_score_scale(label: int) -> float:
    """A 1-5 label on the scorer's 0-100 scale: 1 -> 0, 2 -> 25, ... 5 -> 100."""
    return (label - 1) * 25.0


def disagreements(
    ok: dict[str, dict[str, Any]],
    labels: dict[str, int],
    baseline: dict[str, float] | None,
    n: int = DISAGREEMENTS_SHOWN,
) -> list[dict[str, Any]]:
    """The `n` pairs where the LLM score is furthest from the developer's label (0-100 scale)."""
    rows = []
    for pid, r in ok.items():
        gap = r["score"] - label_on_score_scale(labels[pid])
        rows.append(
            {
                "pair_id": pid,
                "label": labels[pid],
                "llm_score": r["score"],
                "keyword_baseline_score": None if baseline is None else baseline.get(pid),
                "gap": gap,
                "llm_summary": r["rationale"]["summary"],
            }
        )
    rows.sort(key=lambda row: (-abs(row["gap"]), row["pair_id"]))
    return rows[:n]


def build_report(
    state: dict[str, Any],
    labels: dict[str, int],
    *,
    date: str,
    baseline: dict[str, float] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Markdown and JSON reports for the labeled pairs in `state`. Pure: no I/O.

    `baseline` (pair id -> keyword baseline score) adds the keyword baseline's metrics,
    computed on exactly the pairs the LLM scored, so the two are comparable.
    """
    results = {pid: r for pid, r in state["results"].items() if pid in labels}
    ok = {pid: r for pid, r in results.items() if r["status"] == "ok"}
    failed = {pid: r for pid, r in results.items() if r["status"] != "ok"}

    ranking = ranking_report(
        [Scored(pid, r["jd"], labels[pid], r["score"]) for pid, r in sorted(ok.items())]
    )

    # Latency per candidate = sum of its scoring calls; per call by operation.
    pair_latency = [sum(c["usage"]["latency_ms"] for c in r["calls"]) for r in ok.values()]
    by_operation: dict[str, list[int]] = defaultdict(list)
    for r in ok.values():
        for c in r["calls"]:
            by_operation[c["operation"]].append(c["usage"]["latency_ms"])
    for req in state["requirements"].values():
        by_operation[REQUIREMENTS_OPERATION].append(req["usage"]["latency_ms"])

    # Cost per candidate = its scoring calls + its JD's requirement extraction / pairs scored
    # for that JD (+ the Phase 1 parse cost, shown separately).
    pairs_per_jd: dict[str, int] = defaultdict(int)
    for r in ok.values():
        pairs_per_jd[r["jd"]] += 1
    usages = [_usage(c["usage"]) for r in ok.values() for c in r["calls"]]
    req_usages = [_usage(v["usage"]) for v in state["requirements"].values()]
    label = cost_label(*usages, *req_usages) if usages or req_usages else "cost_usd"
    scoring_costs, unknown_cost = [], False
    for r in ok.values():
        calls = total_cost(*[_usage(c["usage"]) for c in r["calls"]])
        req = state["requirements"].get(r["jd"])
        share = total_cost(_usage(req["usage"])) if req else 0.0
        if calls is None or share is None:
            unknown_cost = True
            continue
        scoring_costs.append(calls + share / pairs_per_jd[r["jd"]])
    mean_scoring = (
        None if unknown_cost or not scoring_costs else sum(scoring_costs) / len(scoring_costs)
    )

    quotes: dict[str, int] = defaultdict(int)
    for r in ok.values():
        for key, value in r["rationale"]["quote_stats"].items():
            quotes[key] += value
    verdicts: dict[str, int] = defaultdict(int)
    for r in ok.values():
        for item in r["rationale"]["requirements"]:
            verdicts[item["verdict"]] += 1

    tokens_in = sum(u.input_tokens for u in usages + req_usages)
    tokens_out = sum(u.output_tokens for u in usages + req_usages)
    estimated = label == FREE_TIER_COST_LABEL

    data = {
        "suite": "scoring",
        "date": date,
        "provider": state["provider"],
        "model": state["model"],
        "prompt_version": state["prompt_version"],
        "pairs_labeled": len(labels),
        "pairs_scored": len(ok),
        "pairs_failed": len(failed),
        "relevant_min_label": 4,
        "precision_at_5": {
            "mean": ranking.mean_precision,
            "indicative_only": ranking.indicative_only,
            "per_jd": {
                jd: {
                    "value": p.value,
                    "k": p.k,
                    "relevant_in_top": p.relevant_in_top,
                    "labeled": p.labeled,
                    "relevant_labeled": p.relevant_labeled,
                }
                for jd, (p, _) in ranking.per_jd.items()
            },
        },
        "spearman": {
            "pooled": ranking.pooled_spearman,
            "per_jd": {jd: rho for jd, (_, rho) in ranking.per_jd.items()},
        },
        "latency_ms": {
            "per_candidate": {
                "p50": percentile(pair_latency, 0.5) if pair_latency else None,
                "p95": percentile(pair_latency, 0.95) if pair_latency else None,
            },
            "per_call": {
                op: {"n": len(v), "p50": percentile(v, 0.5), "p95": percentile(v, 0.95)}
                for op, v in sorted(by_operation.items())
            },
        },
        "cost": {
            "label": label,
            "scoring_per_candidate_usd": mean_scoring,
            "parse_per_candidate_usd": PARSE_COST_PER_CANDIDATE_USD,
            "total_per_candidate_usd": None
            if mean_scoring is None
            else mean_scoring + PARSE_COST_PER_CANDIDATE_USD,
            "run_total_usd": total_cost(*usages, *req_usages),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
        },
        "evidence_quotes": dict(sorted(quotes.items())),
        "verdicts": dict(sorted(verdicts.items())),
        "failures": {pid: r["error"] for pid, r in sorted(failed.items())},
        "keyword_baseline": None,
        "disagreements": disagreements(ok, labels, baseline),
        "pairs": {
            pid: {
                "jd": r["jd"],
                "label": labels[pid],
                "llm_score": r["score"],
                "keyword_baseline_score": None if baseline is None else baseline.get(pid),
            }
            for pid, r in sorted(ok.items())
        },
    }
    if baseline is not None:
        compared = {pid: baseline[pid] for pid in ok if pid in baseline}
        base = ranking_report(
            [Scored(pid, ok[pid]["jd"], labels[pid], s) for pid, s in sorted(compared.items())]
        )
        data["keyword_baseline"] = {
            "pairs": len(compared),
            "precision_at_5": {
                "mean": base.mean_precision,
                "indicative_only": base.indicative_only,
                "per_jd": {
                    jd: {"value": p.value, "k": p.k, "relevant_in_top": p.relevant_in_top}
                    for jd, (p, _) in base.per_jd.items()
                },
            },
            "spearman": {
                "pooled": base.pooled_spearman,
                "per_jd": {jd: rho for jd, (_, rho) in base.per_jd.items()},
            },
        }
    return render_markdown(data, estimated), data


def render_markdown(data: dict[str, Any], estimated: bool) -> str:
    p5, rho = data["precision_at_5"], data["spearman"]
    lat, cost, q = data["latency_ms"], data["cost"], data["evidence_quotes"]
    cost_word = "Estimated paid-tier cost" if estimated else "Cost"
    indicative = (
        f" **(indicative only: fewer than {INDICATIVE_BELOW} labeled pairs per JD)**"
        if p5["indicative_only"]
        else ""
    )
    lines = [
        f"# Scoring eval: {data['model']} ({data['date']})",
        "",
        f"- Provider `{data['provider']}`, model `{data['model']}`, prompts "
        f"`{data['prompt_version']}`",
        f"- Pairs: {data['pairs_scored']} scored, {data['pairs_failed']} failed, of "
        f"{data['pairs_labeled']} labeled by the developer (labels 1-5; relevant = 4 or 5)",
        "- Data: synthetic resumes and JDs only (generator seed 42). "
        + (
            "Free tier: nothing was billed; costs are what the paid tier would charge."
            if estimated
            else "Billed at list prices."
        ),
        "",
        "## Ranking quality",
        "",
        f"Mean precision@5: **{_fmt(p5['mean'])}**{indicative}",
        "",
        f"Spearman rank correlation, pooled: **{_fmt(rho['pooled'])}**",
        "",
        "| JD | labeled | relevant labeled | precision@k | k | Spearman |",
        "|---|---|---|---|---|---|",
    ]
    for jd, p in p5["per_jd"].items():
        lines.append(
            f"| {Path(jd).stem} | {p['labeled']} | {p['relevant_labeled']} | "
            f"{_fmt(p['value'])} | {p['k']} | {_fmt(rho['per_jd'][jd])} |"
        )
    pc = lat["per_candidate"]
    lines += [
        "",
        "## Latency",
        "",
        f"Per candidate (sum of its scoring calls): p50 {pc['p50']} ms, p95 {pc['p95']} ms",
        "",
        "| Call | n | p50 ms | p95 ms |",
        "|---|---|---|---|",
    ]
    for op, v in lat["per_call"].items():
        lines.append(f"| `{op}` | {v['n']} | {v['p50']} | {v['p95']} |")
    lines += [
        "",
        f"## {cost_word} per candidate",
        "",
        "| Part | USD |",
        "|---|---|",
        f"| Scoring (incl. share of the JD's requirement extraction) | "
        f"{_fmt(cost['scoring_per_candidate_usd'], 6)} |",
        f"| Parsing (Phase 1 measurement) | {_fmt(cost['parse_per_candidate_usd'], 6)} |",
        f"| **Total** | **{_fmt(cost['total_per_candidate_usd'], 6)}** |",
        "",
        f"Whole run: {_fmt(cost['run_total_usd'], 4)} USD, {cost['input_tokens']} input and "
        f"{cost['output_tokens']} output tokens (output includes thinking).",
        "",
        "## Evidence quotes",
        "",
        f"- Quotes proposed: {q.get('proposed', 0)}; not verbatim on first pass: "
        f"{q.get('invalid_first_pass', 0)}",
        f"- Requirements sent for the one repair round: {q.get('repaired_requirements', 0)}",
        f"- Invalid quotes dropped: {q.get('dropped', 0)}; met/partial verdicts rejected "
        f"for lack of evidence: {q.get('rejected_requirements', 0)}",
        f"- Verdicts: {', '.join(f'{k} {v}' for k, v in data['verdicts'].items()) or 'none'}",
        "- Every stored quote appears verbatim in the resume text (validated in code).",
    ]
    base = data.get("keyword_baseline")
    if base:
        bp, brho = base["precision_at_5"], base["spearman"]
        lines += [
            "",
            "## LLM scorer vs keyword baseline",
            "",
            "Keyword baseline (no LLM): 1 per must-have found in a work-experience bullet, "
            "0.5 if only in skills or profile, 0 if missing; same weights as the LLM scorer "
            f"(evals/baseline.py). Same {base['pairs']} pairs, same labels."
            + (" Precision@5 is indicative only." if bp["indicative_only"] else ""),
            "",
            "| JD | LLM precision@k | keyword baseline precision@k "
            "| LLM Spearman | keyword baseline Spearman |",
            "|---|---|---|---|---|",
        ]
        for jd, p in p5["per_jd"].items():
            b = bp["per_jd"].get(jd, {"value": None})
            lines.append(
                f"| {Path(jd).stem} | {_fmt(p['value'])} | {_fmt(b['value'])} | "
                f"{_fmt(rho['per_jd'][jd])} | {_fmt(brho['per_jd'].get(jd))} |"
            )
        lines.append(
            f"| **mean / pooled** | **{_fmt(p5['mean'])}** | **{_fmt(bp['mean'])}** | "
            f"**{_fmt(rho['pooled'])}** | **{_fmt(brho['pooled'])}** |"
        )
    if data["disagreements"]:
        lines += [
            "",
            f"## Top {len(data['disagreements'])} disagreements with the developer's labels",
            "",
            "Label mapped to the 0-100 score scale (1 -> 0, 2 -> 25, 3 -> 50, 4 -> 75, 5 -> 100); "
            "gap = LLM score - mapped label, largest |gap| first.",
            "",
            "| Pair | label | LLM score | keyword baseline | gap | LLM summary |",
            "|---|---|---|---|---|---|",
        ]
        for d in data["disagreements"]:
            kb = d["keyword_baseline_score"]
            lines.append(
                f"| {d['pair_id']} | {d['label']} | {d['llm_score']:.1f} | "
                f"{'n/a' if kb is None else f'{kb:.1f}'} | {d['gap']:+.1f} | "
                f"{d['llm_summary'].replace('|', '/')} |"
            )
    if data["failures"]:
        lines += ["", "## Failures", ""]
        lines += [f"- `{pid}`: {err}" for pid, err in data["failures"].items()]
    return "\n".join(lines) + "\n"


def write_report(markdown: str, data: dict[str, Any], out_dir: Path) -> Path:
    model = data["model"].replace("/", "-")
    # Not Path.with_suffix: model names contain dots ("gemini-3.5-flash-lite").
    stem = f"{data['date']}-scoring-{model}"
    (out_dir / f"{stem}.json").write_text(json.dumps(data, indent=2) + "\n")
    path = out_dir / f"{stem}.md"
    path.write_text(markdown)
    return path


# --- CLI ---------------------------------------------------------------------------------------


def recorded_model(fixtures: Path) -> tuple[str, str]:
    """(provider, model) of the recorded responses (a replay reports as the recorded run)."""
    models = {
        (u["provider"], u["model"])
        for f in sorted(fixtures.glob("*.json"))
        for u in [json.loads(f.read_text())["usage"]]
    }
    if len(models) != 1:
        sys.exit(f"{fixtures}: expected fixtures from one model, found {sorted(models) or 'none'}")
    return models.pop()


def _load_state(path: Path, model: str, provider: str, fresh: bool) -> dict[str, Any]:
    if fresh or not path.exists():
        return new_state(model, provider)
    state = json.loads(path.read_text())
    if (state["model"], state["prompt_version"]) != (model, PROMPT_VERSION):
        sys.exit(
            f"{path} holds a run for {state['model']} / {state['prompt_version']}; "
            "use --fresh to start a new run"
        )
    return state


async def main_async(args: argparse.Namespace) -> None:
    labels = load_labels(args.labels)
    pairs = [p for p in load_pairs(args.pairs) if p.id in labels]
    if not pairs:
        sys.exit("no labeled pairs: label some first with `python -m evals.label`")

    tracer = None
    if args.replay:
        provider, model = recorded_model(args.fixtures)
        llm: LLMProvider = ReplayLLM(args.fixtures, model=model)
        state = new_state(model, provider)
    else:
        settings = get_settings()
        tracer = Tracer.from_settings(settings)
        real = create_llm(settings, tracer)
        if not getattr(real, "free_tier", False) and not args.allow_paid:
            sys.exit(f"{real.name}/{real.model} is billed; pass --allow-paid to run it anyway")
        llm = RecordingLLM(real, args.fixtures) if args.record else real
        llm = BackoffLLM(llm)
        state = _load_state(args.state, llm.model, real.name, args.fresh)

    if args.limit:
        pairs = [p for p in pairs if p.id not in state["results"]][: args.limit] + [
            p for p in pairs if p.id in state["results"]
        ]

    def save(current: dict[str, Any]) -> None:
        if not args.replay:
            args.state.parent.mkdir(parents=True, exist_ok=True)
            args.state.write_text(json.dumps(current, indent=2) + "\n")

    try:
        await run_suite(
            pairs, data_dir=args.data, llm=llm, state=state, save=save, pause_seconds=args.pause
        )
    finally:
        if tracer is not None:
            tracer.shutdown()
    markdown, data = build_report(
        state,
        labels,
        date=datetime.now(UTC).date().isoformat(),
        baseline=score_pairs(pairs, args.data),
    )
    print(markdown)
    if not args.replay:  # a replay reproduces a committed report; it never overwrites one
        print(f"report: {write_report(markdown, data, args.out)} (+ .json)")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the live LLM evals (manual).")
    parser.add_argument("--suite", choices=["scoring"], required=True)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--pairs", type=Path, default=PAIRS_PATH)
    parser.add_argument("--labels", type=Path, default=LABELS_PATH)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    parser.add_argument("--fixtures", type=Path, default=FIXTURES_DIR)
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    parser.add_argument("--limit", type=int, help="score at most N new pairs in this run")
    parser.add_argument("--pause", type=float, default=2.0, help="seconds between pairs")
    parser.add_argument("--record", action="store_true", help="save responses as fixtures")
    parser.add_argument("--replay", action="store_true", help="answer from fixtures only")
    parser.add_argument("--fresh", action="store_true", help="ignore saved progress")
    parser.add_argument("--allow-paid", action="store_true", help="allow a billed provider")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
