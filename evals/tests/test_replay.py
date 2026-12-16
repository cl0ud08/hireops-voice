"""Deterministic evals on real model output: the committed live-run fixtures
(evals/fixtures/scoring/) replayed through the real scoring graph. No network, no API keys.

A prompt or schema change makes replay fail with the re-record hint (SPEC §6): re-record with
`python -m evals.run --suite scoring --record` and commit the new fixtures and report.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from evals.baseline import score_pairs
from evals.dataset import load_pairs
from evals.run import FIXTURES_DIR, RESULTS_DIR, build_report, new_state, recorded_model, run_suite
from hireops.core.llm import LLMResult, ReplayLLM, fixture_key
from hireops.core.pdf_text import extract_text
from hireops.core.scoring import Rationale, aggregate, normalize, quote_in_resume


class KeyTrackingReplay(ReplayLLM):
    """Replay that remembers which fixtures were used (to find stale ones)."""

    def __init__(self, directory: Path, model: str) -> None:
        super().__init__(directory, model=model)
        self.keys: set[str] = set()

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        self.keys.add(fixture_key(operation=operation, schema=schema, system=system, user=user))
        return await super().structured(
            system=system, user=user, schema=schema, operation=operation
        )


def committed_report() -> dict[str, Any]:
    """The newest committed scoring report for the model the fixtures were recorded with."""
    _, model = recorded_model(FIXTURES_DIR)
    reports = sorted(RESULTS_DIR.glob(f"*-scoring-{model.replace('/', '-')}.json"))
    assert reports, f"no committed report for {model} in {RESULTS_DIR}"
    return json.loads(reports[-1].read_text())


@pytest.fixture(scope="module")
def replay(data_dir: Path) -> dict[str, Any]:
    report = committed_report()
    pairs = [p for p in load_pairs() if p.id in report["pairs"]]
    provider, model = recorded_model(FIXTURES_DIR)
    llm = KeyTrackingReplay(FIXTURES_DIR, model=model)
    state = asyncio.run(
        run_suite(pairs, data_dir=data_dir, llm=llm, state=new_state(model, provider))
    )
    return {"report": report, "pairs": pairs, "state": state, "llm": llm}


def test_every_recorded_pair_replays_to_its_recorded_score(replay: dict[str, Any]) -> None:
    results, recorded = replay["state"]["results"], replay["report"]["pairs"]

    assert set(results) == set(recorded) and len(results) == replay["report"]["pairs_scored"]
    errors = {pid: r["error"] for pid, r in results.items() if r["status"] != "ok"}
    assert not errors
    assert {pid: r["score"] for pid, r in results.items()} == {
        pid: row["llm_score"] for pid, row in recorded.items()
    }


def test_no_stale_fixtures(replay: dict[str, Any]) -> None:
    on_disk = {p.stem for p in FIXTURES_DIR.glob("*.json")}

    assert on_disk - replay["llm"].keys == set()


def test_replayed_rationales_are_valid_and_scores_are_the_arithmetic(
    replay: dict[str, Any],
) -> None:
    for result in replay["state"]["results"].values():
        rationale = Rationale.model_validate(result["rationale"])
        assert 0 <= rationale.score <= 100
        assert rationale.score == aggregate(rationale.requirements)
        for item in rationale.requirements:
            if item.verdict in ("met", "partial"):
                assert item.evidence, f"{item.text}: {item.verdict} without evidence"


def test_every_replayed_quote_is_verbatim_in_the_resume(
    replay: dict[str, Any], data_dir: Path
) -> None:
    resumes = {p.id: p.resume for p in replay["pairs"]}
    for pid, result in replay["state"]["results"].items():
        resume = normalize(extract_text((data_dir / resumes[pid]).read_bytes()))
        for item in result["rationale"]["requirements"]:
            for quote in item["evidence"]:
                assert quote_in_resume(quote, resume), f"{pid}: {quote!r} not in resume"


def test_replay_reproduces_the_committed_report(replay: dict[str, Any], data_dir: Path) -> None:
    report = replay["report"]
    labels = {pid: row["label"] for pid, row in report["pairs"].items()}

    _, data = build_report(
        replay["state"],
        labels,
        date=report["date"],
        baseline=score_pairs(replay["pairs"], data_dir),
    )

    # pairs_labeled counts every label at report time; the rest must match exactly.
    assert {**data, "pairs_labeled": report["pairs_labeled"]} == report
