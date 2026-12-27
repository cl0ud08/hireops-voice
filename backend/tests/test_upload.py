"""POST /jobs/{job_id}/applications: storage, database rows, audit entry and queued message."""

import json
import uuid
from pathlib import Path

import pytest
from conftest import Api
from fastapi.testclient import TestClient

from hireops.api.main import create_app
from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.workers.broker import ATTEMPT_HEADER
from scripts.generate_synthetic_data import generate


@pytest.fixture(scope="module")
def pdfs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("upload-data")
    generate(out, seed=42, count=2)
    return out


@pytest.fixture
def resume(pdfs: Path) -> bytes:
    return (pdfs / "resumes/resume_01.pdf").read_bytes()


def _upload(api: Api, job_id: str, data: bytes, content_type: str = "application/pdf"):
    files = {"file": ("candidate resume.pdf", data, content_type)}
    return api.client.post(f"/jobs/{job_id}/applications", files=files)


def _stored_files(api: Api) -> list[Path]:
    root = api.settings.storage_dir
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def _assert_nothing_created(api: Api) -> None:
    assert api.db.fetchval("SELECT count(*) FROM candidates") == 0
    assert api.db.fetchval("SELECT count(*) FROM applications") == 0
    assert _stored_files(api) == []
    assert api.rabbit.messages() == []


def test_upload_stores_records_and_queues(api: Api, resume: bytes) -> None:
    job_id = api.create_job()

    response = _upload(api, job_id, resume)

    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["stage"] == "received"

    candidate = api.db.fetchrow("SELECT * FROM candidates")
    application = api.db.fetchrow("SELECT * FROM applications")
    assert str(candidate["id"]) == accepted["candidate_id"]
    assert str(application["id"]) == accepted["application_id"]
    assert str(application["job_id"]) == job_id
    assert application["candidate_id"] == candidate["id"]
    assert application["stage"] == "received"
    assert candidate["agency_id"] == application["agency_id"] == DEFAULT_AGENCY_ID
    assert candidate["name"] is None and candidate["profile"] is None  # filled in by parsing

    key = candidate["resume_url"]
    assert key.startswith(f"resumes/{DEFAULT_AGENCY_ID}/") and "candidate" not in key
    assert (api.settings.storage_dir / key).read_bytes() == resume

    audit = api.db.fetchrow(
        "SELECT actor, payload FROM audit_log WHERE action = 'application.received'"
    )
    assert audit["actor"] == f"user:{api.user_id}"
    assert json.loads(audit["payload"]) == {
        "application_id": accepted["application_id"],
        "candidate_id": accepted["candidate_id"],
        "job_id": job_id,
        "storage_key": key,
        "size_bytes": len(resume),
    }

    [message] = api.rabbit.messages()
    assert message["body"] == {
        "application_id": accepted["application_id"],
        "candidate_id": accepted["candidate_id"],
        "agency_id": str(DEFAULT_AGENCY_ID),
        "storage_key": key,
    }
    assert message["message_id"] == accepted["application_id"]
    assert message["headers"][ATTEMPT_HEADER] == 1
    assert message["delivery_mode"] == 2  # persistent


def test_octet_stream_content_type_is_accepted(api: Api, resume: bytes) -> None:
    response = _upload(api, api.create_job(), resume, content_type="application/octet-stream")

    assert response.status_code == 202


def test_unknown_job_returns_404(api: Api, resume: bytes) -> None:
    response = _upload(api, str(uuid.uuid4()), resume)

    assert response.status_code == 404
    _assert_nothing_created(api)


def test_malformed_job_id_returns_422(api: Api, resume: bytes) -> None:
    assert _upload(api, "not-a-uuid", resume).status_code == 422


def test_missing_file_returns_422(api: Api) -> None:
    response = api.client.post(f"/jobs/{api.create_job()}/applications")

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("bad_file", "status"),
    [("empty.pdf", 400), ("not_a_pdf.pdf", 415)],
)
def test_generated_bad_files_are_rejected(api: Api, pdfs: Path, bad_file: str, status: int) -> None:
    response = _upload(api, api.create_job(), (pdfs / "bad" / bad_file).read_bytes())

    assert response.status_code == status
    _assert_nothing_created(api)


def test_pdf_bytes_with_wrong_content_type_are_rejected(api: Api, resume: bytes) -> None:
    response = _upload(api, api.create_job(), resume, content_type="text/plain")

    assert response.status_code == 415
    _assert_nothing_created(api)


def test_corrupted_pdf_is_accepted_for_the_worker_to_dead_letter(api: Api, pdfs: Path) -> None:
    # Starts with %PDF- so the API accepts it; the worker discovers it is unreadable.
    response = _upload(api, api.create_job(), (pdfs / "bad/corrupted.pdf").read_bytes())

    assert response.status_code == 202


def test_oversized_file_returns_413(api: Api) -> None:
    job_id = api.create_job()
    too_big = b"%PDF-" + b"0" * (api.settings.max_upload_mb * 1024 * 1024)

    response = _upload(api, job_id, too_big)

    assert response.status_code == 413
    _assert_nothing_created(api)


def test_broker_down_returns_503_and_keeps_the_application(api: Api, resume: bytes) -> None:
    job_id = api.create_job()
    settings = api.settings.model_copy(update={"rabbitmq_url": "amqp://u:p@127.0.0.1:1/"})

    with TestClient(create_app(settings), cookies=api.client.cookies) as client:
        response = client.post(
            f"/jobs/{job_id}/applications",
            files={"file": ("r.pdf", resume, "application/pdf")},
            headers={"X-CSRF-Token": api.client.cookies["hireops_csrf"]},
        )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "127.0.0.1" not in response.text and "u:p" not in response.text
    stage = api.db.fetchval(
        "SELECT stage FROM applications WHERE id = $1::uuid", detail["application_id"]
    )
    assert stage == "received"
