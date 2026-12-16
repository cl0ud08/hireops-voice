"""End to end: 30 synthetic resumes -> API -> RabbitMQ -> parse worker -> scoring worker.

Real API, Postgres, RabbitMQ, storage and PDF extraction; fake LLM and embedding providers
(no network, no cost). The fake LLM answers from the generator's manifest, found by the email
address in the extracted text, so the test also proves every layout yields usable text. The
scripted scoring LLM quotes the resume line that mentions each requirement, so every stored
evidence quote must survive validation against the real extracted text.
"""

import asyncio
import json
from pathlib import Path

import pytest
from conftest import Api
from fakes import FakeEmbedder, FakeLLM, run_worker_until, scoring_llm, stages_settled

from hireops.core.llm import EMBEDDING_DIMENSIONS
from hireops.core.profile import CandidateProfile, Education, Experience
from hireops.core.scoring import normalize
from hireops.workers.broker import APPLICATION_SCORE, APPLICATION_SCORE_DLQ, RESUME_PARSE_DLQ
from scripts.generate_synthetic_data import generate

COUNT = 30


@pytest.fixture(scope="module")
def dataset(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("pipeline-data")
    generate(out, seed=42, count=COUNT)
    return out


def _profile(entry: dict) -> CandidateProfile:
    return CandidateProfile(
        name=entry["name"],
        email=entry["email"],
        phone=entry["phone"],
        location=entry["location"],
        current_title=entry["current_title"],
        total_experience_years=entry["total_experience_years"],
        skills=entry["skills"],
        languages=entry["languages"],
        summary=entry["summary"],
        experience=[
            Experience(
                company=role["company"],
                title=role["title"],
                start=str(role["start_year"]),
                end=str(role["end_year"]) if role["end_year"] else "Present",
                highlights=role["highlights"],
            )
            for role in entry["experience"]
        ],
        education=[Education(**edu) for edu in entry["education"]],
    )


def _manifest_llm(resumes: list[dict]) -> FakeLLM:
    def respond(resume_text: str) -> CandidateProfile:
        matches = [r for r in resumes if r["email"].lower() in resume_text.lower()]
        assert len(matches) == 1, "extracted text must contain exactly one manifest email"
        return _profile(matches[0])

    return FakeLLM(respond)


def test_thirty_resumes_are_parsed_and_scored_end_to_end(api: Api, dataset: Path) -> None:
    manifest = json.loads((dataset / "manifest.json").read_text())
    resumes = manifest["resumes"]
    assert len(resumes) == COUNT

    # One job per generated JD; each resume is uploaded to the job for its role.
    job_ids = {}
    for jd_file in manifest["jds"]:
        role = Path(jd_file).stem.split("_", 2)[2]
        job_ids[role] = api.create_job(**json.loads((dataset / jd_file).read_text()))
    applications = {}
    for entry in resumes:
        response = api.client.post(
            f"/jobs/{job_ids[entry['role']]}/applications",
            files={"file": (Path(entry["file"]).name, (dataset / entry["file"]).read_bytes())},
        )
        assert response.status_code == 202, response.text
        applications[response.json()["candidate_id"]] = entry
    application_ids = [
        str(row["id"]) for row in api.db.fetch("SELECT id FROM applications ORDER BY created_at")
    ]
    assert len(application_ids) == COUNT

    llm, embedder, scorer = _manifest_llm(resumes), FakeEmbedder(), scoring_llm()
    asyncio.run(
        run_worker_until(
            api.settings,
            stages_settled(application_ids, ("received", "parsed")),
            llm=llm,
            embedder=embedder,
            scorer_llm=scorer,
        )
    )

    stages = api.db.fetch("SELECT stage, count(*) AS n FROM applications GROUP BY stage")
    assert {row["stage"]: row["n"] for row in stages} == {"scored": COUNT}
    assert (llm.calls, embedder.calls) == (COUNT, COUNT)
    operations = [op for op, _ in scorer.calls]
    assert operations.count("application.score.requirements") == len(job_ids)  # once per job
    assert operations.count("application.score.verdicts") == COUNT

    rows = api.db.fetch(
        "SELECT id, name, email, phone, resume_text, profile, embedding::text AS embedding,"
        " embedding_model FROM candidates"
    )
    assert len(rows) == COUNT
    for row in rows:
        entry = applications[str(row["id"])]
        assert (row["name"], row["email"], row["phone"]) == (
            entry["name"],
            entry["email"],
            entry["phone"],
        )
        assert entry["name"].lower() in row["resume_text"].lower()
        assert json.loads(row["profile"])["skills"] == entry["skills"]
        assert len(json.loads(row["embedding"])) == EMBEDDING_DIMENSIONS
        assert row["embedding_model"] == "fake-embedding"
    assert len({row["embedding"] for row in rows}) == COUNT

    assert api.db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'resume.parsed'") == COUNT
    assert api.rabbit.messages() == [] and api.rabbit.messages(RESUME_PARSE_DLQ) == []

    # Scoring: every stored quote is verbatim in the extracted resume text; scores in range.
    scored = api.db.fetch(
        "SELECT a.score, a.rationale, c.resume_text FROM applications a"
        " JOIN candidates c ON c.id = a.candidate_id"
    )
    quotes = 0
    for row in scored:
        assert 0 <= row["score"] <= 100
        rationale = json.loads(row["rationale"])
        assert rationale["score"] == row["score"]
        for item in rationale["requirements"]:
            assert item["verdict"] == "not_met" or item["evidence"]
            for quote in item["evidence"]:
                assert normalize(quote) in normalize(row["resume_text"])
                quotes += 1
    assert quotes > COUNT  # the fake found real evidence, not just empty verdicts
    assert len({row["score"] for row in scored}) > 1
    assert api.rabbit.messages(APPLICATION_SCORE) == []
    assert api.rabbit.messages(APPLICATION_SCORE_DLQ) == []
