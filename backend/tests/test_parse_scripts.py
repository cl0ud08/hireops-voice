"""scripts/parse_accuracy_report.py: accuracy and hallucination checks on known profiles."""

import json
from pathlib import Path

import pytest

from hireops.core.pdf_text import extract_text
from scripts.generate_synthetic_data import generate
from scripts.parse_accuracy_report import asyncpg_dsn, report


@pytest.fixture(scope="module")
def dataset(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    out = tmp_path_factory.mktemp("report-data")
    return out, generate(out, seed=42, count=4)


def _profile(entry: dict) -> dict:
    """A perfect extraction: the manifest entry in CandidateProfile shape."""
    return {
        **{k: entry[k] for k in ("name", "email", "phone", "location", "current_title")},
        **{k: entry[k] for k in ("total_experience_years", "skills", "languages", "summary")},
        "certifications": [],
        "experience": [
            {
                "company": job["company"],
                "title": job["title"],
                "start": str(job["start_year"]),
                "end": str(job["end_year"]) if job["end_year"] else "Present",
                "highlights": job["highlights"],
            }
            for job in entry["experience"]
        ],
        "education": entry["education"],
    }


def _run(dataset: tuple[Path, dict], profiles: list[dict]) -> str:
    out, manifest = dataset
    uploads, candidates, payloads = [], [], []
    for index, profile in enumerate(profiles):
        entry = manifest["resumes"][index]
        candidate_id, application_id = f"c{index}", f"a{index}"
        uploads.append(
            {
                "candidate_id": candidate_id,
                "application_id": application_id,
                "manifest_index": index,
            }
        )
        candidates.append(
            {
                "id": candidate_id,
                "resume_text": extract_text((out / entry["file"]).read_bytes()),
                "profile": json.dumps(profile),
                "embedding_model": "gemini-embedding-001",
                "dims": 1536,
                "norm": 1.0,
            }
        )
        payloads.append(
            {
                "payload": json.dumps(
                    {
                        "application_id": application_id,
                        "llm_model": "gemini-3.5-flash-lite",
                        "llm_input_tokens": 400,
                        "llm_output_tokens": 300,
                        "llm_latency_ms": 1500 + index,
                        "embedding_model": "gemini-embedding-001",
                        "embedding_tokens": 200,
                        "embedding_tokens_estimated": True,
                        "estimated_paid_tier_cost_usd": 0.001,
                    }
                )
            }
        )
    data = {
        "stages": [{"stage": "parsed", "n": len(profiles)}],
        "parsed": payloads,
        "failed": [],
        "candidates": candidates,
    }
    return report(data, manifest, {"jobs": {}, "uploads": uploads}, worker_log=None)


def test_perfect_extractions_score_full_marks(dataset: tuple[Path, dict]) -> None:
    resumes = dataset[1]["resumes"]  # one of each layout, incl. table (no summary) and minimal
    markdown = _run(dataset, [_profile(entry) for entry in resumes])

    assert {entry["layout"] for entry in resumes} == {"classic", "two_column", "table", "minimal"}
    assert "| summary | 4/4 | 100.0 |" in markdown
    assert "| experience: highlights |" in markdown and "Misses:" not in markdown
    assert "- Values not found in the resume text: 0" in markdown
    assert "estimated_paid_tier_cost_usd" in markdown and "Total $0.0040" in markdown


def test_wrong_and_invented_values_are_reported(dataset: tuple[Path, dict]) -> None:
    resumes = dataset[1]["resumes"]
    wrong = _profile(resumes[1])
    wrong["phone"] = "+91 90000 00000"
    wrong["skills"] = [*wrong["skills"], "Quantum Annealing"]
    wrong["experience"][0]["highlights"] = [
        h.rstrip(".") + "!" for h in wrong["experience"][0]["highlights"]
    ]

    markdown = _run(dataset, [_profile(resumes[0]), wrong])

    assert "| phone (as written) | 1/2 | 50.0 |" in markdown
    assert "| skills | 1/2 | 50.0 |" in markdown
    assert "Misses: experience: highlights (1)" in markdown
    assert "- Values not found in the resume text: " in markdown
    assert "skill: 'Quantum Annealing'" in markdown and "phone: '+91 90000 00000'" in markdown


def test_dsn_drops_the_sqlalchemy_driver() -> None:
    assert asyncpg_dsn("postgresql+asyncpg://u:p@localhost:5432/db") == (
        "postgresql://u:p@localhost:5432/db"
    )


def _login_client(status: int, seen: list) -> "httpx2.Client":  # noqa: F821
    import httpx2

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path == "/auth/login":
            if status != 200:
                return httpx2.Response(status, json={"detail": "Incorrect email or password"})
            return httpx2.Response(
                200,
                json={},
                headers=[
                    ("set-cookie", "hireops_session=s; HttpOnly; Path=/"),
                    ("set-cookie", "hireops_csrf=c-token; Path=/"),
                ],
            )
        return httpx2.Response(201, json={"id": "job"})

    return httpx2.Client(base_url="http://api.test", transport=httpx2.MockTransport(handle))


def test_batch_script_logs_in_and_sends_csrf() -> None:
    from scripts.run_parse_batch import login

    seen: list = []
    with _login_client(200, seen) as client:
        login(client, "you@example.com", "a-long-password")
        client.post("/jobs", json={})

    assert json.loads(seen[0].content) == {
        "email": "you@example.com",
        "password": "a-long-password",
    }
    assert seen[1].headers["x-csrf-token"] == "c-token"
    assert "hireops_session=s" in seen[1].headers["cookie"]


def test_batch_script_stops_when_login_fails() -> None:
    from scripts.run_parse_batch import login

    with (
        _login_client(401, []) as client,
        pytest.raises(SystemExit, match="login failed \\(401\\)"),
    ):
        login(client, "you@example.com", "wrong")
