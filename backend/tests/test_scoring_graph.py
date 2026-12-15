"""The scoring graph, end to end with a scripted LLM: no network, no cost."""

import pytest
from fakes import honest_verdicts, prompt_requirements, scoring_llm

from hireops.agent.scoring import GRAPH, JobInput, score_application
from hireops.core.llm import LLMTransientError
from hireops.core.scoring import (
    REPAIR_OPERATION,
    REQUIREMENTS_OPERATION,
    SCORING_OPERATION,
    ExtractedRequirement,
    ExtractedRequirements,
    Requirement,
    RequirementVerdict,
    ScoringError,
    Verdicts,
    normalize,
)

JOB = JobInput(
    title="Backend Engineer",
    jd_text="We need a backend engineer. Kafka experience is required.",
    must_haves=["Python", "PostgreSQL"],
    nice_to_haves=["Redis"],
)
pytestmark = pytest.mark.anyio

RESUME = """Asha Nair
Skills: Python, FastAPI, PostgreSQL
- Built REST APIs in Python serving 7 lakh requests per day"""


def _all(verdict: str, *quotes: str):
    def respond(user: str) -> Verdicts:
        return Verdicts(
            verdicts=[
                RequirementVerdict(
                    requirement_id=rid, verdict=verdict, evidence=list(quotes), reason="r"
                )
                for rid, _ in prompt_requirements(user)
            ]
        )

    return respond


def test_graph_has_the_spec_nodes_in_order() -> None:
    nodes = set(GRAPH.get_graph().nodes) - {"__start__", "__end__"}

    assert nodes == {
        "load_context",
        "extract_requirements",
        "score_requirements",
        "repair_evidence",
        "aggregate",
    }


async def test_happy_path_extracts_requirements_scores_and_aggregates() -> None:
    llm = scoring_llm(
        requirements=lambda _: ExtractedRequirements(
            requirements=[ExtractedRequirement(text="Kafka", kind="must")]
        )
    )

    result = await score_application(llm, job=JOB, resume_text=RESUME)

    assert [(r.text, r.kind) for r in result.requirements] == [
        ("Python", "must"),
        ("PostgreSQL", "must"),
        ("Redis", "nice"),
        ("Kafka", "must"),
    ]
    verdicts = {s.text: s.verdict for s in result.rationale.requirements}
    assert verdicts == {
        "Python": "met",
        "PostgreSQL": "met",
        "Redis": "not_met",
        "Kafka": "not_met",
    }
    assert result.rationale.score == round(100 * 4 / 7, 1)  # musts 2+2 of 6, nice 0 of 1
    assert [c.operation for c in result.calls] == [REQUIREMENTS_OPERATION, SCORING_OPERATION]
    assert result.requirements_extracted
    assert result.rationale.quote_stats.repaired_requirements == 0
    assert "Missing must-haves: Kafka." in result.rationale.summary


async def test_stored_requirements_skip_extraction() -> None:
    llm = scoring_llm()
    stored = [Requirement(id="R1", text="Python", kind="must", source="recruiter")]

    result = await score_application(llm, job=JOB, resume_text=RESUME, requirements=stored)

    assert [op for op, _ in llm.calls] == [SCORING_OPERATION]
    assert not result.requirements_extracted and result.rationale.score == 100.0


async def test_invalid_quote_gets_one_repair_round_that_fixes_it() -> None:
    llm = scoring_llm(verdicts=_all("met", "Ten years of Python at Google"))

    result = await score_application(llm, job=JOB, resume_text=RESUME)

    ops = [op for op, _ in llm.calls]
    assert ops == [REQUIREMENTS_OPERATION, SCORING_OPERATION, REPAIR_OPERATION]
    repair_prompt = llm.calls[-1][1]
    assert '"Ten years of Python at Google"' in repair_prompt
    stats = result.rationale.quote_stats
    assert (stats.proposed, stats.invalid_first_pass, stats.repaired_requirements) == (3, 3, 3)
    assert stats.rejected_requirements == 0
    assert {s.text: s.verdict for s in result.rationale.requirements}["Python"] == "met"


async def test_still_invalid_after_repair_is_rejected_and_downgraded() -> None:
    fabricated = _all("met", "Led a team of 40 engineers")
    llm = scoring_llm(verdicts=fabricated, repair=fabricated)

    result = await score_application(llm, job=JOB, resume_text=RESUME)

    assert [op for op, _ in llm.calls].count(REPAIR_OPERATION) == 1  # one round only
    for item in result.rationale.requirements:
        assert (item.verdict, item.evidence, item.evidence_rejected) == ("not_met", [], True)
    assert result.rationale.score == 0.0
    assert result.rationale.quote_stats.rejected_requirements == 3


async def test_only_problem_requirements_are_sent_for_repair() -> None:
    def first(user: str) -> Verdicts:
        good = honest_verdicts(user)
        good.verdicts[0].evidence = ["Python wizard"]  # R1 (Python) gets a bad quote
        return good

    llm = scoring_llm(verdicts=first)

    await score_application(llm, job=JOB, resume_text=RESUME)

    assert [rid for rid, _ in prompt_requirements(llm.calls[-1][1])] == ["R1"]


@pytest.mark.parametrize("respond", [honest_verdicts, _all("met", "Python"), _all("partial")])
async def test_every_returned_quote_is_in_the_resume_and_score_in_range(respond) -> None:
    result = await score_application(
        scoring_llm(verdicts=respond, repair=respond), job=JOB, resume_text=RESUME
    )

    text = normalize(RESUME)
    for item in result.rationale.requirements:
        assert all(normalize(q) in text for q in item.evidence)
        assert item.verdict == "not_met" or item.evidence
    assert 0 <= result.rationale.score <= 100


async def test_empty_resume_is_a_scoring_error_before_any_llm_call() -> None:
    llm = scoring_llm()

    with pytest.raises(ScoringError):
        await score_application(llm, job=JOB, resume_text="  \n ")
    assert llm.calls == []


async def test_llm_errors_propagate_for_the_worker_to_classify() -> None:
    llm = scoring_llm(verdicts=lambda _: LLMTransientError("429"))

    with pytest.raises(LLMTransientError):
        await score_application(llm, job=JOB, resume_text=RESUME)
