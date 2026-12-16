"""The scoring part of the `screening_pipeline` graph (SPEC §4).

    load_context -> extract_requirements -> score_requirements -> [repair_evidence] -> aggregate

Every LLM call goes through the `LLMProvider` passed in the run context (core/llm.py: traced,
cost and latency logged). Evidence quotes are validated against the resume text; requirements
with invalid or missing quotes get exactly one repair round, after which invalid quotes are
dropped and unsupported met/partial verdicts become not_met (`evidence_rejected`).

Phase 2 runs without a checkpointer: a scoring run is a few seconds and is retried whole by the
worker. Phase 3 adds the Postgres checkpointer and the approval nodes after `aggregate`.
"""

import operator
from dataclasses import dataclass
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel

from hireops.core.llm import LLMProvider, Usage
from hireops.core.scoring import (
    REPAIR_OPERATION,
    REQUIREMENTS_OPERATION,
    REQUIREMENTS_SYSTEM,
    SCORING_OPERATION,
    SCORING_SYSTEM,
    ExtractedRequirements,
    QuoteStats,
    Rationale,
    Requirement,
    ScoredRequirement,
    ScoringError,
    Verdicts,
    aggregate,
    build_requirements,
    normalize,
    quote_in_resume,
    repair_prompt,
    requirements_prompt,
    review,
    scoring_prompt,
    summarize,
)


class Call(BaseModel):
    operation: str
    usage: Usage


class JobInput(BaseModel):
    title: str
    jd_text: str
    must_haves: list[str]
    nice_to_haves: list[str]


class ScoringState(TypedDict, total=False):
    # inputs
    job: JobInput
    resume_text: str
    requirements: list[Requirement]  # pre-filled when the job's list is already stored
    # working state
    accepted: dict[str, ScoredRequirement]
    problems: dict[str, list[str]]
    quote_stats: QuoteStats
    # outputs
    rationale: Rationale
    calls: Annotated[list[Call], operator.add]


@dataclass
class ScoringContext:
    llm: LLMProvider


class ScoringResult(BaseModel):
    requirements: list[Requirement]
    rationale: Rationale
    calls: list[Call]

    @property
    def requirements_extracted(self) -> bool:
        return any(c.operation == REQUIREMENTS_OPERATION for c in self.calls)


async def extract_requirements(llm: LLMProvider, job: JobInput) -> tuple[list[Requirement], Call]:
    """One LLM call per job: recruiter lists plus requirements only the JD text states."""
    result = await llm.structured(
        system=REQUIREMENTS_SYSTEM,
        user=requirements_prompt(job.title, job.jd_text, job.must_haves, job.nice_to_haves),
        schema=ExtractedRequirements,
        operation=REQUIREMENTS_OPERATION,
    )
    requirements = build_requirements(job.must_haves, job.nice_to_haves, result.output)
    return requirements, Call(operation=REQUIREMENTS_OPERATION, usage=result.usage)


# --- nodes -----------------------------------------------------------------------------------


async def load_context(state: ScoringState) -> dict:
    if not state.get("resume_text", "").strip():
        raise ScoringError("candidate has no resume text to score")
    if "job" not in state:
        raise ScoringError("no job given")
    return {}


async def extract_requirements_node(state: ScoringState, runtime: Runtime[ScoringContext]) -> dict:
    if state.get("requirements"):
        return {}
    requirements, call = await extract_requirements(runtime.context.llm, state["job"])
    return {"requirements": requirements, "calls": [call]}


async def score_requirements(state: ScoringState, runtime: Runtime[ScoringContext]) -> dict:
    requirements, resume_text = state["requirements"], state["resume_text"]
    result = await runtime.context.llm.structured(
        system=SCORING_SYSTEM,
        user=scoring_prompt(requirements, resume_text),
        schema=Verdicts,
        operation=SCORING_OPERATION,
    )
    text = normalize(resume_text)
    quotes = [q for v in result.output.verdicts for q in v.evidence]
    outcome = review(requirements, result.output, resume_text, final=False)
    stats = QuoteStats(
        proposed=len(quotes),
        invalid_first_pass=sum(not quote_in_resume(q, text) for q in quotes),
        repaired_requirements=len(outcome.problems),
        dropped=outcome.dropped,
    )
    return {
        "accepted": outcome.accepted,
        "problems": outcome.problems,
        "quote_stats": stats,
        "calls": [Call(operation=SCORING_OPERATION, usage=result.usage)],
    }


def needs_repair(state: ScoringState) -> str:
    return "repair_evidence" if state["problems"] else "aggregate"


async def repair_evidence(state: ScoringState, runtime: Runtime[ScoringContext]) -> dict:
    """The single repair round: re-ask only the problem requirements, then validate finally."""
    problems = state["problems"]
    to_repair = [r for r in state["requirements"] if r.id in problems]
    result = await runtime.context.llm.structured(
        system=SCORING_SYSTEM,
        user=repair_prompt(to_repair, problems, state["resume_text"]),
        schema=Verdicts,
        operation=REPAIR_OPERATION,
    )
    outcome = review(to_repair, result.output, state["resume_text"], final=True)
    stats = state["quote_stats"].model_copy(
        update={"dropped": state["quote_stats"].dropped + outcome.dropped}
    )
    return {
        "accepted": {**state["accepted"], **outcome.accepted},
        "problems": {},
        "quote_stats": stats,
        "calls": [Call(operation=REPAIR_OPERATION, usage=result.usage)],
    }


async def aggregate_node(state: ScoringState, runtime: Runtime[ScoringContext]) -> dict:
    scored = [state["accepted"][r.id] for r in state["requirements"]]
    stats = state["quote_stats"].model_copy(
        update={"rejected_requirements": sum(s.evidence_rejected for s in scored)}
    )
    rationale = Rationale(
        score=aggregate(scored),
        summary=summarize(scored),
        requirements=scored,
        quote_stats=stats,
        model=runtime.context.llm.model,
    )
    return {"rationale": rationale, "quote_stats": stats}


def build_graph():  # noqa: ANN201 (the compiled graph type is generic and internal)
    graph = StateGraph(ScoringState, context_schema=ScoringContext)
    graph.add_node("load_context", load_context)
    graph.add_node("extract_requirements", extract_requirements_node)
    graph.add_node("score_requirements", score_requirements)
    graph.add_node("repair_evidence", repair_evidence)
    graph.add_node("aggregate", aggregate_node)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "extract_requirements")
    graph.add_edge("extract_requirements", "score_requirements")
    graph.add_conditional_edges(
        "score_requirements", needs_repair, ["repair_evidence", "aggregate"]
    )
    graph.add_edge("repair_evidence", "aggregate")
    graph.add_edge("aggregate", END)
    return graph.compile(name="screening_pipeline.scoring")


GRAPH = build_graph()


async def score_application(
    llm: LLMProvider,
    *,
    job: JobInput,
    resume_text: str,
    requirements: list[Requirement] | None = None,
) -> ScoringResult:
    """Run the scoring graph for one resume-job pair."""
    state: ScoringState = {"job": job, "resume_text": resume_text, "calls": []}
    if requirements:
        state["requirements"] = requirements
    final = await GRAPH.ainvoke(state, context=ScoringContext(llm=llm))
    return ScoringResult(
        requirements=final["requirements"], rationale=final["rationale"], calls=final["calls"]
    )
