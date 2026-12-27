import json
from pathlib import Path

import pytest
from conftest import Api

from hireops.db.models import DEFAULT_AGENCY_ID
from scripts.generate_synthetic_data import generate


def test_create_job_returns_201_and_stores_it(api: Api) -> None:
    body = {
        "title": "  Data Analyst ",
        "jd_text": "SQL and dashboards.",
        "must_haves": ["SQL", " Power BI "],
        "nice_to_haves": ["Tableau"],
        "screening_questions": ["What is your notice period?"],
    }

    response = api.client.post("/jobs", json=body)

    assert response.status_code == 201
    job = response.json()
    assert job["title"] == "Data Analyst"  # whitespace stripped
    assert job["must_haves"] == ["SQL", "Power BI"]
    row = api.db.fetchrow("SELECT * FROM jobs WHERE id = $1::uuid", job["id"])
    assert row["agency_id"] == DEFAULT_AGENCY_ID
    assert json.loads(row["screening_questions"]) == ["What is your notice period?"]
    assert row["created_by"] == f"user:{api.user_id}"
    audit = api.db.fetchrow(
        "SELECT actor, action, payload FROM audit_log WHERE action != 'auth.login'"
    )
    assert (audit["actor"], audit["action"]) == (f"user:{api.user_id}", "job.created")
    assert json.loads(audit["payload"]) == {"job_id": job["id"]}


def test_lists_default_to_empty(api: Api) -> None:
    response = api.client.post("/jobs", json={"title": "T", "jd_text": "D"})

    assert response.status_code == 201
    job = response.json()
    assert (job["must_haves"], job["nice_to_haves"], job["screening_questions"]) == ([], [], [])


@pytest.mark.parametrize(
    "body",
    [
        {"jd_text": "missing title"},
        {"title": "   ", "jd_text": "blank title"},
        {"title": "T", "jd_text": "D", "must_haves": [""]},
        {"title": "T", "jd_text": "D", "must_haves": "Python"},
        {"title": "T", "jd_text": "D", "unexpected": 1},
        {"title": "T" * 201, "jd_text": "D"},
    ],
)
def test_invalid_job_is_rejected(api: Api, body: dict) -> None:
    response = api.client.post("/jobs", json=body)

    assert response.status_code == 422
    assert api.db.fetchval("SELECT count(*) FROM jobs") == 0


def test_generated_jd_files_are_accepted(api: Api, tmp_path: Path) -> None:
    manifest = generate(tmp_path / "data", seed=1, count=1)

    for name in manifest["jds"]:
        body = json.loads((tmp_path / "data" / name).read_text())
        assert api.client.post("/jobs", json=body).status_code == 201
    assert api.db.fetchval("SELECT count(*) FROM jobs") == 5
