"""The live runner's logic with a fake LLM: resume, failures, backoff, the report."""

import json
from pathlib import Path

import pytest

from evals import run
from evals.dataset import load_pairs
from evals.run import BackoffLLM, build_report, new_state, run_suite
from evals.tests.fake_llm import HonestLLM
from hireops.core.llm import LLMTransientError
from hireops.core.scoring import REQUIREMENTS_OPERATION, Verdicts

pytestmark = pytest.mark.anyio

PAIRS = load_pairs()[:10]  # 2 per JD


def _labels(pairs=PAIRS) -> dict[str, int]:
    return {p.id: 1 + i % 5 for i, p in enumerate(pairs)}


async def test_run_scores_pairs_extracting_requirements_once_per_jd(data_dir: Path) -> None:
    llm, saves = HonestLLM(), []

    state = await run_suite(
        PAIRS, data_dir=data_dir, llm=llm, state=new_state("fake-model", "fake"), save=saves.append
    )

    assert llm.calls.count(REQUIREMENTS_OPERATION) == 5
    assert {r["status"] for r in state["results"].values()} == {"ok"}
    assert len(saves) == 10 + 5  # after every pair and every requirement list
    for result in state["results"].values():
        assert 0 <= result["score"] <= 100


async def test_run_resumes_and_skips_scored_pairs(data_dir: Path) -> None:
    state = await run_suite(
        PAIRS[:4], data_dir=data_dir, llm=HonestLLM(), state=new_state("fake-model", "fake")
    )
    llm = HonestLLM()

    await run_suite(PAIRS, data_dir=data_dir, llm=llm, state=state)

    assert len(state["results"]) == 10
    assert llm.calls.count("application.score.verdicts") == 6
    assert llm.calls.count(REQUIREMENTS_OPERATION) == 1  # 4 JDs already extracted


async def test_a_failing_pair_is_recorded_and_the_run_continues(data_dir: Path) -> None:
    target = PAIRS[3]
    resume_name = json.loads((data_dir / "manifest.json").read_text())["resumes"][
        int(Path(target.resume).stem.split("_")[1]) - 1
    ]["name"]
    state = await run_suite(
        PAIRS,
        data_dir=data_dir,
        llm=HonestLLM(fail_pairs_containing=resume_name),
        state=new_state("fake-model", "fake"),
    )

    failed = [pid for pid, r in state["results"].items() if r["status"] == "failed"]
    assert target.id in failed
    assert "LLMTransientError" in state["results"][target.id]["error"]
    assert len(state["results"]) == 10


async def test_backoff_waits_10_30_60_then_gives_up() -> None:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    class AlwaysLimited:
        name, model = "fake", "fake-model"

        async def structured(self, **_):
            raise LLMTransientError("429 RESOURCE_EXHAUSTED")

    with pytest.raises(LLMTransientError):
        await BackoffLLM(AlwaysLimited(), sleep=sleep).structured(
            system="s", user="u", schema=Verdicts, operation="op"
        )
    assert slept == [10, 30, 60]


async def test_report_has_every_metric_section_and_amortized_cost(data_dir: Path) -> None:
    state = await run_suite(
        PAIRS, data_dir=data_dir, llm=HonestLLM(cost=0.001), state=new_state("fake-model", "fake")
    )

    markdown, data = build_report(state, _labels(), date="2026-12-15")

    for heading in ("## Ranking quality", "## Latency", "per candidate", "## Evidence quotes"):
        assert heading in markdown
    assert "indicative only" in markdown and data["precision_at_5"]["indicative_only"]
    assert set(data["precision_at_5"]["per_jd"]) == {p.jd for p in PAIRS}
    assert data["pairs_scored"] == 10 and data["pairs_failed"] == 0
    # one scoring call per pair (0.001) + its JD's extraction (0.001) shared by 2 pairs
    assert data["cost"]["scoring_per_candidate_usd"] == pytest.approx(0.0015)
    assert data["cost"]["total_per_candidate_usd"] == pytest.approx(
        0.0015 + run.PARSE_COST_PER_CANDIDATE_USD
    )
    assert data["cost"]["label"] == "estimated_paid_tier_cost_usd"
    assert "Estimated paid-tier cost per candidate" in markdown
    assert data["latency_ms"]["per_candidate"]["p50"] is not None


async def test_report_counts_only_labeled_pairs(data_dir: Path) -> None:
    state = await run_suite(
        PAIRS, data_dir=data_dir, llm=HonestLLM(), state=new_state("fake-model", "fake")
    )

    _, data = build_report(state, _labels(PAIRS[:5]), date="2026-12-15")

    assert data["pairs_scored"] == 5


def test_cli_refuses_a_billed_provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    labels = tmp_path / "labels.jsonl"
    labels.write_text(json.dumps({"pair_id": PAIRS[0].id, "label": 4}) + "\n")
    monkeypatch.setattr(run, "create_llm", lambda settings, tracer: HonestLLM())

    with pytest.raises(SystemExit, match="billed"):
        run.main(["--suite", "scoring", "--labels", str(labels), "--state", str(tmp_path / "s")])


def test_cli_needs_labels(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="no labeled pairs"):
        run.main(["--suite", "scoring", "--labels", str(tmp_path / "none.jsonl")])


async def test_report_puts_the_keyword_baseline_beside_the_llm(data_dir: Path) -> None:
    from evals.baseline import score_pairs

    state = await run_suite(
        PAIRS, data_dir=data_dir, llm=HonestLLM(), state=new_state("fake-model", "fake")
    )
    labels = _labels()

    markdown, data = build_report(
        state, labels, date="2026-12-15", baseline=score_pairs(PAIRS, data_dir)
    )

    assert "## LLM scorer vs keyword baseline" in markdown
    assert "keyword baseline precision@k" in markdown and "keyword baseline Spearman" in markdown
    base = data["keyword_baseline"]
    assert base["pairs"] == 10
    assert set(base["precision_at_5"]["per_jd"]) == set(data["precision_at_5"]["per_jd"])
    assert build_report(state, labels, date="2026-12-15")[1]["keyword_baseline"] is None


async def test_report_lists_the_largest_label_disagreements(data_dir: Path) -> None:
    state = await run_suite(
        PAIRS, data_dir=data_dir, llm=HonestLLM(), state=new_state("fake-model", "fake")
    )
    labels = _labels()

    markdown, data = build_report(state, labels, date="2026-12-15")

    rows = data["disagreements"]
    assert len(rows) == run.DISAGREEMENTS_SHOWN
    gaps = [abs(r["gap"]) for r in rows]
    assert gaps == sorted(gaps, reverse=True)
    every = [abs(r["score"] - (labels[pid] - 1) * 25) for pid, r in state["results"].items()]
    assert gaps[0] == max(every)
    for row in rows:
        assert row["gap"] == state["results"][row["pair_id"]]["score"] - (row["label"] - 1) * 25
    assert "## Top 5 disagreements with the developer's labels" in markdown
    assert rows[0]["pair_id"] in markdown


def test_label_maps_onto_the_score_scale() -> None:
    assert [run.label_on_score_scale(n) for n in (1, 2, 3, 4, 5)] == [0, 25, 50, 75, 100]


def test_report_file_names_keep_dotted_model_names(tmp_path: Path) -> None:
    data = {"date": "2026-12-16", "model": "gemini-3.5-flash-lite"}

    path = run.write_report("# r\n", data, tmp_path)

    assert path.name == "2026-12-16-scoring-gemini-3.5-flash-lite.md"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "2026-12-16-scoring-gemini-3.5-flash-lite.json",
        "2026-12-16-scoring-gemini-3.5-flash-lite.md",
    ]
