"""The resume.parse worker against real Postgres and RabbitMQ, with fake LLM/embedding providers."""

import asyncio
import json
from pathlib import Path

import aio_pika
import pytest
from conftest import Api
from fakes import FakeEmbedder, FakeLLM, profile_from_text, run_worker_until, stages_settled
from sqlalchemy.exc import OperationalError

from hireops.core.llm import (
    EMBEDDING_DIMENSIONS,
    LLMPermanentError,
    LLMTransientError,
    Usage,
    cost_label,
)
from hireops.core.pdf_text import InvalidPdfError
from hireops.core.profile import CandidateProfile
from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.db.session import create_engine, create_sessionmaker
from hireops.workers.broker import (
    APPLICATION_SCORE,
    ATTEMPT_HEADER,
    RESUME_PARSE,
    RESUME_PARSE_DLQ,
    ResumeParseMessage,
)
from hireops.workers.resume_parse import ResumeParser, is_transient
from scripts.generate_synthetic_data import generate


@pytest.fixture(scope="module")
def pdfs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("worker-data")
    generate(out, seed=42, count=2)
    return out


def _upload(api: Api, data: bytes) -> dict:
    job_id = api.create_job()
    response = api.client.post(
        f"/jobs/{job_id}/applications", files={"file": ("r.pdf", data, "application/pdf")}
    )
    assert response.status_code == 202, response.text
    return response.json()


def _work(api: Api, application_ids: list[str], **kwargs) -> None:
    asyncio.run(run_worker_until(api.settings, stages_settled(application_ids), **kwargs))


def _stage(api: Api, application_id: str) -> str:
    return api.db.fetchval("SELECT stage FROM applications WHERE id = $1", application_id)


def _audit(api: Api, action: str) -> list[dict]:
    rows = api.db.fetch("SELECT payload FROM audit_log WHERE action = $1", action)
    return [json.loads(row["payload"]) for row in rows]


def _failing_then(*answers: CandidateProfile | Exception):
    """A FakeLLM responder that gives `answers` in order, then real profiles."""
    queue = list(answers)

    def respond(text: str) -> CandidateProfile | Exception:
        return queue.pop(0) if queue else profile_from_text(text)

    return respond


def test_resume_is_parsed_and_stored(api: Api, pdfs: Path) -> None:
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())
    manifest = json.loads((pdfs / "manifest.json").read_text())["resumes"][0]
    llm, embedder = FakeLLM(), FakeEmbedder()

    _work(api, [accepted["application_id"]], llm=llm, embedder=embedder)

    assert _stage(api, accepted["application_id"]) == "parsed"
    candidate = api.db.fetchrow(
        "SELECT name, email, resume_text, profile, embedding::text AS embedding, embedding_model"
        " FROM candidates WHERE id = $1",
        accepted["candidate_id"],
    )
    assert manifest["email"] in candidate["resume_text"]
    assert candidate["email"] == manifest["email"]
    assert json.loads(candidate["profile"])["skills"] == ["Python"]
    assert len(json.loads(candidate["embedding"])) == EMBEDDING_DIMENSIONS
    assert candidate["embedding_model"] == "fake-embedding"
    assert (llm.calls, embedder.calls) == (1, 1)

    [entry] = _audit(api, "resume.parsed")
    assert entry["application_id"] == accepted["application_id"]
    assert entry["llm_model"] == "fake-llm" and entry["embedding_model"] == "fake-embedding"
    assert entry["llm_input_tokens"] > 0 and entry["cost_usd"] == 0.0
    assert "resume_text" not in entry and manifest["email"] not in json.dumps(entry)
    assert api.rabbit.messages() == [] and api.rabbit.messages(RESUME_PARSE_DLQ) == []


def test_transient_failure_is_retried(api: Api, pdfs: Path) -> None:
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())
    llm = FakeLLM(_failing_then(LLMTransientError("429")))

    _work(api, [accepted["application_id"]], llm=llm)

    assert _stage(api, accepted["application_id"]) == "parsed"
    assert llm.calls == 2
    assert api.rabbit.messages(RESUME_PARSE_DLQ) == []


def test_transient_failures_exhaust_attempts_then_dead_letter(api: Api, pdfs: Path) -> None:
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())
    llm = FakeLLM(lambda _: LLMTransientError("overloaded"))
    max_attempts = api.rabbit.topology.max_attempts

    _work(api, [accepted["application_id"]], llm=llm)

    assert _stage(api, accepted["application_id"]) == "parse_failed"
    assert llm.calls == max_attempts
    [entry] = _audit(api, "resume.parse_failed")
    assert entry == {
        "application_id": accepted["application_id"],
        "candidate_id": accepted["candidate_id"],
        "error": "LLMTransientError",
        "transient": True,
        "attempts": max_attempts,
    }
    [dead] = api.rabbit.messages(RESUME_PARSE_DLQ)
    assert dead["body"]["application_id"] == accepted["application_id"]
    assert dead["headers"][ATTEMPT_HEADER] == max_attempts
    assert dead["headers"]["x-error"] == "LLMTransientError"


@pytest.mark.parametrize(
    ("bad_file", "error"),
    [("corrupted.pdf", "InvalidPdfError"), ("image_only.pdf", "NoTextError")],
)
def test_unreadable_pdf_fails_permanently_without_llm_call(
    api: Api, pdfs: Path, bad_file: str, error: str
) -> None:
    accepted = _upload(api, (pdfs / "bad" / bad_file).read_bytes())
    llm = FakeLLM()

    _work(api, [accepted["application_id"]], llm=llm)

    assert _stage(api, accepted["application_id"]) == "parse_failed"
    assert llm.calls == 0
    [entry] = _audit(api, "resume.parse_failed")
    assert (entry["error"], entry["transient"], entry["attempts"]) == (error, False, 1)
    [dead] = api.rabbit.messages(RESUME_PARSE_DLQ)
    assert dead["headers"]["x-error"] == error


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (LLMPermanentError("model refused the request"), "LLMPermanentError"),
        (CandidateProfile(name="Only A Name"), "EmptyProfileError"),
    ],
)
def test_permanent_llm_outcomes_are_not_retried(
    api: Api, pdfs: Path, answer: object, error: str
) -> None:
    accepted = _upload(api, (pdfs / "resumes/resume_02.pdf").read_bytes())
    llm = FakeLLM(lambda _: answer)

    _work(api, [accepted["application_id"]], llm=llm)

    assert _stage(api, accepted["application_id"]) == "parse_failed"
    assert llm.calls == 1
    assert _audit(api, "resume.parse_failed")[0]["error"] == error


def test_processed_application_is_skipped(api: Api, pdfs: Path) -> None:
    """A redelivered message for an application that is already parsed does no work."""
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())
    _work(api, [accepted["application_id"]])
    storage_key = api.db.fetchval(
        "SELECT payload->>'storage_key' FROM audit_log WHERE action = 'application.received'"
    )
    msg = ResumeParseMessage(
        application_id=accepted["application_id"],
        candidate_id=accepted["candidate_id"],
        agency_id=DEFAULT_AGENCY_ID,
        storage_key=storage_key,
    )
    llm, embedder = FakeLLM(), FakeEmbedder()

    async def parse_again() -> bool:
        engine = create_engine(api.settings.database_url)
        try:
            parser = ResumeParser(
                sessionmaker=create_sessionmaker(engine),
                storage_dir=api.settings.storage_dir,
                llm=llm,
                embedder=embedder,
            )
            return await parser.parse(msg)
        finally:
            await engine.dispose()

    assert asyncio.run(parse_again()) is False
    assert (llm.calls, embedder.calls) == (0, 0)
    assert len(_audit(api, "resume.parsed")) == 1


def test_malformed_message_is_dead_lettered(api: Api) -> None:
    settings, topology = api.settings, api.rabbit.topology
    api.rabbit.messages()  # declares the topology

    async def scenario() -> None:
        connection = await aio_pika.connect(settings.rabbitmq_url)
        async with connection:
            channel = await connection.channel()
            exchange = await channel.get_exchange(topology.exchange)
            await exchange.publish(aio_pika.Message(b'{"not": "a resume"}'), RESUME_PARSE)

            async def dead_lettered(_: object) -> bool:
                queue = await channel.declare_queue(topology.queue(RESUME_PARSE_DLQ), passive=True)
                return queue.declaration_result.message_count == 1

            await run_worker_until(settings, dead_lettered, within_seconds=30)

    asyncio.run(scenario())

    [dead] = api.rabbit.messages(RESUME_PARSE_DLQ)
    assert dead["body"] == {"not": "a resume"}


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (LLMTransientError("x"), True),
        (LLMPermanentError("x"), False),
        (OperationalError("SELECT 1", {}, Exception("connection refused")), True),
        (ConnectionResetError(), True),
        (TimeoutError(), True),
        (FileNotFoundError(), False),
        (InvalidPdfError("x"), False),
        (ValueError("x"), False),
    ],
)
def test_error_classification(exc: BaseException, transient: bool) -> None:
    assert is_transient(exc) is transient


def _usage(label: str) -> Usage:
    return Usage(
        provider="p",
        model="m",
        input_tokens=1,
        output_tokens=1,
        latency_ms=1,
        cost_usd=0.0,
        cost_label=label,
    )


def test_audit_cost_is_labelled_estimated_when_any_call_is_free_tier() -> None:
    billed, free = _usage("cost_usd"), _usage("estimated_paid_tier_cost_usd")

    assert cost_label(billed, billed) == "cost_usd"
    assert cost_label(free, billed) == "estimated_paid_tier_cost_usd"
    assert cost_label(free, free) == "estimated_paid_tier_cost_usd"


def test_parsed_application_is_queued_for_scoring(api: Api, pdfs: Path) -> None:
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())

    _work(api, [accepted["application_id"]])

    [queued] = api.rabbit.messages(APPLICATION_SCORE)
    assert queued["body"] == {
        "application_id": accepted["application_id"],
        "agency_id": str(DEFAULT_AGENCY_ID),
    }
    assert queued["message_id"] == accepted["application_id"]


def test_redelivered_parse_of_a_parsed_application_requeues_scoring(api: Api, pdfs: Path) -> None:
    """If queueing scoring failed after the parse was stored, the parse retry queues it."""
    accepted = _upload(api, (pdfs / "resumes/resume_01.pdf").read_bytes())
    _work(api, [accepted["application_id"]])
    api.rabbit.messages(APPLICATION_SCORE)  # drain the first hand-off
    storage_key = api.db.fetchval(
        "SELECT payload->>'storage_key' FROM audit_log WHERE action = 'application.received'"
    )
    msg = ResumeParseMessage(
        application_id=accepted["application_id"],
        candidate_id=accepted["candidate_id"],
        agency_id=DEFAULT_AGENCY_ID,
        storage_key=storage_key,
    )
    handed_off: list[ResumeParseMessage] = []
    llm = FakeLLM()

    async def process_again() -> None:
        async def on_parsed(m: ResumeParseMessage) -> None:
            handed_off.append(m)

        engine = create_engine(api.settings.database_url)
        try:
            parser = ResumeParser(
                sessionmaker=create_sessionmaker(engine),
                storage_dir=api.settings.storage_dir,
                llm=llm,
                embedder=FakeEmbedder(),
                on_parsed=on_parsed,
            )
            await parser.process(msg)
        finally:
            await engine.dispose()

    asyncio.run(process_again())

    assert llm.calls == 0  # not parsed again
    assert handed_off == [msg]
