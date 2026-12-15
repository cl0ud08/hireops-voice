"""The application.score worker against real RabbitMQ and Postgres, with scripted LLMs."""

import asyncio
import json
import uuid

import aio_pika
import pytest
from conftest import Api
from fakes import honest_verdicts, run_scorer_until, scoring_llm, stages_settled

from hireops.core.llm import LLMPermanentError, LLMTransientError
from hireops.core.scoring import ExtractedRequirement, ExtractedRequirements, normalize
from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.workers.broker import (
    APPLICATION_SCORE,
    APPLICATION_SCORE_DLQ,
    ApplicationScoreMessage,
    declare,
    publish,
)

RESUME = """Asha Nair
Skills: Python, FastAPI, PostgreSQL, Docker
- Built REST APIs in Python serving 7 lakh requests per day"""


def _parsed_application(api: Api, job_id: str, resume_text: str = RESUME) -> str:
    """An application in stage `parsed`, queued for scoring as the parse worker would."""
    candidate_id = api.db.fetchval(
        "INSERT INTO candidates (agency_id, resume_url, resume_text, name)"
        " VALUES ($1, 'k', $2, 'Asha') RETURNING id::text",
        str(DEFAULT_AGENCY_ID),
        resume_text,
    )
    application_id = api.db.fetchval(
        "INSERT INTO applications (agency_id, job_id, candidate_id, stage)"
        " VALUES ($1, $2, $3, 'parsed') RETURNING id::text",
        str(DEFAULT_AGENCY_ID),
        job_id,
        candidate_id,
    )
    asyncio.run(_publish(api, application_id))
    return application_id


async def _publish(api: Api, application_id: str) -> None:
    connection = await aio_pika.connect(api.settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel(on_return_raises=True)
        await declare(channel, api.rabbit.topology)
        await publish(
            channel,
            api.rabbit.topology,
            APPLICATION_SCORE,
            ApplicationScoreMessage(
                application_id=uuid.UUID(application_id), agency_id=DEFAULT_AGENCY_ID
            ),
            message_id=application_id,
        )


def _score(api: Api, application_ids: list[str], llm) -> None:
    asyncio.run(
        run_scorer_until(api.settings, stages_settled(application_ids, ("parsed",)), llm=llm)
    )


def _row(api: Api, application_id: str) -> dict:
    row = api.db.fetch(
        "SELECT stage, score, rationale FROM applications WHERE id = $1", application_id
    )[0]
    return {
        "stage": row["stage"],
        "score": row["score"],
        "rationale": json.loads(row["rationale"]) if row["rationale"] else None,
    }


def _audit(api: Api, action: str) -> list[dict]:
    rows = api.db.fetch("SELECT payload FROM audit_log WHERE action = $1", action)
    return [json.loads(row["payload"]) for row in rows]


def test_parsed_application_is_scored_with_validated_evidence(api: Api) -> None:
    job_id = api.create_job(must_haves=["Python", "PostgreSQL"], nice_to_haves=["Kafka"])
    application_id = _parsed_application(api, job_id)

    _score(api, [application_id], scoring_llm())

    row = _row(api, application_id)
    assert row["stage"] == "scored"
    assert row["score"] == round(100 * 4 / 5, 1)  # 2 musts met (4/4), nice Kafka missing (0/1)
    rationale = row["rationale"]
    assert rationale["model"] == "fake-llm" and rationale["prompt_version"] == "scoring-v1"
    for item in rationale["requirements"]:
        assert all(normalize(q) in normalize(RESUME) for q in item["evidence"])
    [entry] = _audit(api, "application.scored")
    assert entry["score"] == row["score"]
    assert entry["llm_calls"] == ["application.score.verdicts"]
    assert "cost_usd" in entry
    assert api.rabbit.messages(APPLICATION_SCORE_DLQ) == []


def test_requirements_are_extracted_once_per_job_and_reused(api: Api) -> None:
    job_id = api.create_job(jd_text="Backend role. Docker is required.")
    application_ids = [_parsed_application(api, job_id) for _ in range(3)]
    llm = scoring_llm(
        requirements=lambda _: ExtractedRequirements(
            requirements=[ExtractedRequirement(text="Docker", kind="must")]
        )
    )

    _score(api, application_ids, llm)

    assert [op for op, _ in llm.calls].count("application.score.requirements") == 1
    stored = json.loads(api.db.fetchval("SELECT requirements FROM jobs WHERE id = $1", job_id))
    assert [r["text"] for r in stored] == ["Python", "PostgreSQL", "Docker"]
    assert api.db.fetchval("SELECT requirements_model FROM jobs WHERE id = $1", job_id) == (
        "fake-llm"
    )
    assert len(_audit(api, "job.requirements_extracted")) == 1
    assert {_row(api, a)["stage"] for a in application_ids} == {"scored"}


def test_transient_failure_is_retried(api: Api) -> None:
    application_id = _parsed_application(api, api.create_job())
    failures = [LLMTransientError("429")]
    llm = scoring_llm(verdicts=lambda user: failures.pop() if failures else honest_verdicts(user))

    _score(api, [application_id], llm)

    assert _row(api, application_id)["stage"] == "scored"
    assert [op for op, _ in llm.calls].count("application.score.verdicts") == 2


def test_exhausted_retries_mark_score_failed_and_dead_letter(api: Api) -> None:
    application_id = _parsed_application(api, api.create_job())
    llm = scoring_llm(verdicts=lambda _: LLMTransientError("overloaded"))

    _score(api, [application_id], llm)

    assert _row(api, application_id)["stage"] == "score_failed"
    [entry] = _audit(api, "application.score_failed")
    assert entry["error"] == "LLMTransientError" and entry["transient"] is True
    assert entry["attempts"] == api.rabbit.topology.max_attempts
    [dead] = api.rabbit.messages(APPLICATION_SCORE_DLQ)
    assert dead["body"]["application_id"] == application_id


@pytest.mark.parametrize(
    ("resume_text", "llm_error", "error"),
    [
        ("   ", None, "ScoringError"),  # nothing to score: no LLM call at all
        (RESUME, LLMPermanentError("refusal"), "LLMPermanentError"),
    ],
)
def test_permanent_failures_are_not_retried(
    api: Api, resume_text: str, llm_error: Exception | None, error: str
) -> None:
    application_id = _parsed_application(api, api.create_job(), resume_text)
    llm = scoring_llm(verdicts=lambda _: llm_error) if llm_error else scoring_llm()

    _score(api, [application_id], llm)

    assert _row(api, application_id)["stage"] == "score_failed"
    assert _audit(api, "application.score_failed")[0]["error"] == error
    scoring_calls = [op for op, _ in llm.calls if op == "application.score.verdicts"]
    assert len(scoring_calls) == (1 if llm_error else 0)


def test_already_scored_application_is_skipped(api: Api) -> None:
    application_id = _parsed_application(api, api.create_job())
    _score(api, [application_id], scoring_llm())
    asyncio.run(_publish(api, application_id))  # a redelivered or duplicate message
    llm = scoring_llm()

    asyncio.run(run_scorer_until(api.settings, _queue_drained, llm=llm, settle_seconds=1.0))

    assert llm.calls == []
    assert len(_audit(api, "application.scored")) == 1


async def _queue_drained(_connection: object) -> bool:
    return True  # the settle time lets the worker consume the duplicate message
