"""Fake LLM/embedding providers and a worker runner for tests. No network, no cost."""

from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Awaitable, Callable

import asyncpg
from conftest import _asyncpg_dsn
from pydantic import BaseModel

from hireops.core.config import Settings
from hireops.core.llm import EMBEDDING_DIMENSIONS, EmbeddingResult, LLMResult, Usage
from hireops.core.profile import CandidateProfile
from hireops.core.scoring import (
    REPAIR_OPERATION,
    REQUIREMENTS_OPERATION,
    SCORING_OPERATION,
    ExtractedRequirements,
    RequirementVerdict,
    Verdicts,
)
from hireops.workers.application_score import run as run_scorer
from hireops.workers.approval_resume import run as run_resumer
from hireops.workers.resume_parse import run

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def _usage(model: str, input_tokens: int, output_tokens: int) -> Usage:
    return Usage(
        provider="fake",
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=1,
        cost_usd=0.0,
    )


def profile_from_text(resume_text: str) -> CandidateProfile:
    """A minimal profile built from the resume text itself."""
    email = EMAIL.search(resume_text)
    first_line = next(line for line in resume_text.splitlines() if line.strip())
    return CandidateProfile(
        name=first_line.strip(),
        email=email.group(0) if email else None,
        current_title="Engineer",
        skills=["Python"],
    )


class FakeLLM:
    """Answers from `respond(resume_text)`; an Exception it returns is raised instead."""

    name = "fake"
    model = "fake-llm"

    def __init__(
        self, respond: Callable[[str], CandidateProfile | Exception] = profile_from_text
    ) -> None:
        self._respond = respond
        self.calls = 0

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        self.calls += 1
        resume_text = user.split("<resume>\n", 1)[1].rsplit("\n</resume>", 1)[0]
        answer = self._respond(resume_text)
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, schema)
        return LLMResult[schema](output=answer, usage=_usage(self.model, len(user) // 4, 200))


class FakeEmbedder:
    """Deterministic unit-scale vectors seeded by the text."""

    name = "fake"
    model = "fake-embedding"

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str], *, operation: str) -> EmbeddingResult:
        self.calls += 1
        vectors = [
            [random.Random(text).uniform(-1, 1) for _ in range(EMBEDDING_DIMENSIONS)]
            for text in texts
        ]
        tokens = sum(len(t) // 4 for t in texts)
        return EmbeddingResult(vectors=vectors, usage=_usage(self.model, tokens, 0))


Starter = Callable[[asyncio.Event, asyncio.Event], Awaitable[None]]


async def _run_until(
    starters: list[Starter],
    settings: Settings,
    done: Callable[[asyncpg.Connection], Awaitable[bool]],
    *,
    within_seconds: float,
    settle_seconds: float,
) -> None:
    stop = asyncio.Event()
    readies = [asyncio.Event() for _ in starters]
    tasks = [
        asyncio.create_task(start(stop, ready))
        for start, ready in zip(starters, readies, strict=True)
    ]
    connection = await asyncpg.connect(_asyncpg_dsn(settings.database_url))
    try:
        async with asyncio.timeout(within_seconds):
            for ready in readies:
                await ready.wait()
            while not await done(connection):
                for task in tasks:
                    if task.done():
                        task.result()  # surface a crashed worker
                await asyncio.sleep(0.05)
        await asyncio.sleep(settle_seconds)
    finally:
        stop.set()
        await connection.close()
        await asyncio.gather(*tasks)


async def run_worker_until(
    settings: Settings,
    done: Callable[[asyncpg.Connection], Awaitable[bool]],
    *,
    llm: FakeLLM | None = None,
    embedder: FakeEmbedder | None = None,
    scorer_llm: ScriptedLLM | None = None,
    within_seconds: float = 60.0,
    settle_seconds: float = 0.3,
) -> None:
    """Run the real parse worker (real RabbitMQ and Postgres, fake providers) until `done` holds.

    With `scorer_llm`, the application.score worker runs alongside it. Waits `settle_seconds`
    more before stopping, so in-flight re-publishes (retry/DLQ) finish and any unexpected extra
    work has a chance to show up in assertions.
    """
    parse_llm, parse_embedder = llm or FakeLLM(), embedder or FakeEmbedder()
    starters: list[Starter] = [
        lambda stop, ready: run(
            settings, llm=parse_llm, embedder=parse_embedder, stop=stop, ready=ready
        )
    ]
    if scorer_llm is not None:
        starters.append(
            lambda stop, ready: run_scorer(settings, llm=scorer_llm, stop=stop, ready=ready)
        )
    await _run_until(
        starters, settings, done, within_seconds=within_seconds, settle_seconds=settle_seconds
    )


async def run_scorer_until(
    settings: Settings,
    done: Callable[[asyncpg.Connection], Awaitable[bool]],
    *,
    llm: ScriptedLLM,
    within_seconds: float = 60.0,
    settle_seconds: float = 0.3,
) -> None:
    """Run only the real application.score worker until `done` holds."""
    await _run_until(
        [lambda stop, ready: run_scorer(settings, llm=llm, stop=stop, ready=ready)],
        settings,
        done,
        within_seconds=within_seconds,
        settle_seconds=settle_seconds,
    )


async def run_resumer_until(
    settings: Settings,
    done: Callable[[asyncpg.Connection], Awaitable[bool]],
    *,
    within_seconds: float = 30.0,
    settle_seconds: float = 0.3,
) -> None:
    """Run only the real approval.resume worker (catch-up included) until `done` holds."""
    await _run_until(
        [lambda stop, ready: run_resumer(settings, stop=stop, ready=ready)],
        settings,
        done,
        within_seconds=within_seconds,
        settle_seconds=settle_seconds,
    )


def stages_settled(
    application_ids: list[str], waiting_stages: tuple[str, ...] = ("received",)
) -> Callable[[asyncpg.Connection], Awaitable[bool]]:
    """`done` predicate: none of these applications is still in one of `waiting_stages`."""

    async def done(connection: asyncpg.Connection) -> bool:
        waiting = await connection.fetchval(
            "SELECT count(*) FROM applications"
            " WHERE id = ANY($1::uuid[]) AND stage = ANY($2::text[])",
            application_ids,
            list(waiting_stages),
        )
        return waiting == 0

    return done


# --- scoring -----------------------------------------------------------------------------------

REQUIREMENT_LINE = re.compile(r"^(R\d+) \[(must|nice)\] (.+)$", re.MULTILINE)


def prompt_requirements(user: str) -> list[tuple[str, str]]:
    """(id, text) for each requirement listed in a scoring or repair prompt."""
    head = user.split("<resume>", 1)[0]
    return [(rid, text.split(":", 1)[0]) for rid, _, text in REQUIREMENT_LINE.findall(head)]


def prompt_resume(user: str) -> str:
    return user.split("<resume>\n", 1)[1].rsplit("\n</resume>", 1)[0]


def honest_verdicts(user: str) -> Verdicts:
    """met, quoting the resume line, when the requirement's text occurs in it; else not_met."""
    lines = [line.strip() for line in prompt_resume(user).splitlines() if line.strip()]
    verdicts = []
    for rid, text in prompt_requirements(user):
        hits = [line for line in lines if text.lower() in line.lower()]
        verdicts.append(
            RequirementVerdict(
                requirement_id=rid,
                verdict="met" if hits else "not_met",
                evidence=hits[:1],
                reason="found" if hits else "absent",
            )
        )
    return Verdicts(verdicts=verdicts)


def no_extra_requirements(user: str) -> ExtractedRequirements:
    return ExtractedRequirements()


class ScriptedLLM:
    """Routes by operation to `handlers[operation](user_prompt)`; records every call.

    A handler may return an Exception to raise. Unlisted operations fail the test.
    """

    name = "fake"
    model = "fake-llm"

    def __init__(self, handlers: dict[str, Callable[[str], BaseModel | Exception]]) -> None:
        self._handlers = handlers
        self.calls: list[tuple[str, str]] = []

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        self.calls.append((operation, user))
        answer = self._handlers[operation](user)
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, schema), (operation, type(answer))
        return LLMResult[schema](output=answer, usage=_usage(self.model, len(user) // 4, 100))


Handler = Callable[[str], BaseModel | Exception]


def scoring_llm(
    *,
    requirements: Handler = no_extra_requirements,
    verdicts: Handler = honest_verdicts,
    repair: Handler = honest_verdicts,
) -> ScriptedLLM:
    return ScriptedLLM(
        {
            REQUIREMENTS_OPERATION: requirements,
            SCORING_OPERATION: verdicts,
            REPAIR_OPERATION: repair,
        }
    )
