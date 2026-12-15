"""The synthetic data generator: counts, determinism, content and the deliberately bad files."""

import json
import re
from collections import Counter
from pathlib import Path

import pytest
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from hireops.core.pdf_text import extract_text
from scripts.generate_synthetic_data import (
    LAYOUTS,
    LAYOUTS_WITHOUT_SUMMARY,
    ROLES,
    generate,
    make_resumes,
)

REQUIRED_JD_FIELDS = {"title", "jd_text", "must_haves", "nice_to_haves", "screening_questions"}


@pytest.fixture(scope="module")
def out(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("generated")
    generate(out, seed=42, count=30)
    return out


@pytest.fixture(scope="module")
def manifest(out: Path) -> dict:
    return json.loads((out / "manifest.json").read_text())


def _text(path: Path) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(path).pages)


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_counts_and_variety(out: Path, manifest: dict) -> None:
    assert len(list((out / "resumes").glob("*.pdf"))) == 30
    assert len(list((out / "jds").glob("*.json"))) == 5
    assert len(manifest["resumes"]) == 30

    layouts = Counter(r["layout"] for r in manifest["resumes"])
    roles = Counter(r["role"] for r in manifest["resumes"])
    assert set(layouts) == set(LAYOUTS) and min(layouts.values()) >= 7
    assert roles == {role.slug: 6 for role in ROLES}
    assert len({r["name"] for r in manifest["resumes"]}) == 30  # no duplicate people


def test_same_seed_gives_identical_bytes(out: Path, tmp_path: Path) -> None:
    generate(tmp_path, seed=42, count=30)

    assert _files(tmp_path) == _files(out)


def test_different_seed_gives_different_people(manifest: dict, tmp_path: Path) -> None:
    other = generate(tmp_path, seed=7, count=30)

    assert [r["name"] for r in other["resumes"]] != [r["name"] for r in manifest["resumes"]]


def test_jds_are_post_jobs_request_bodies(out: Path, manifest: dict) -> None:
    for name in manifest["jds"]:
        body = json.loads((out / name).read_text())
        assert set(body) == REQUIRED_JD_FIELDS
        assert body["title"] and body["jd_text"]
        assert all(
            isinstance(body[k], list) and body[k] for k in REQUIRED_JD_FIELDS - {"title", "jd_text"}
        )


def test_resume_text_contains_manifest_facts(out: Path, manifest: dict) -> None:
    for resume in manifest["resumes"]:
        text = _text(out / resume["file"])
        assert resume["name"].lower() in text.lower(), resume["file"]  # minimal layout: UPPERCASE
        assert resume["email"] in text, resume["file"]
        assert resume["phone"] in text, resume["file"]
        assert resume["skills"][0] in text, resume["file"]


def _printed(path: Path) -> str:
    """The worker's own text extraction, with whitespace (line wrapping) collapsed."""
    return re.sub(r"\s+", " ", extract_text(path.read_bytes()))


def test_manifest_matches_what_each_layout_prints(out: Path, manifest: dict) -> None:
    """The manifest is the parser's ground truth: every value in it must appear in the PDF as
    written (punctuation included), and nothing the PDF lacks may appear in it."""
    originals = {f"resumes/{r.file}": r for r in make_resumes(manifest["seed"], 30)}
    for resume in manifest["resumes"]:
        tag, layout = resume["file"], resume["layout"]
        text = _printed(out / tag)
        assert resume["name"].lower() in text.lower(), tag  # minimal prints it upper-case
        expected = [resume["email"], resume["phone"], resume["location"], resume["current_title"]]
        expected += resume["skills"] + resume["languages"]
        for job in resume["experience"]:
            expected += [job["company"], job["title"], str(job["start_year"]), *job["highlights"]]
            for highlight in job["highlights"]:
                # Recorded punctuation is exactly what is printed: no full stop added or lost.
                assert highlight.endswith(".") == (layout == "minimal"), (tag, highlight)
        for edu in resume["education"]:
            expected += [str(edu["degree"]), str(edu["institution"]), str(edu["year"])]
        for value in expected:
            assert value in text, (tag, layout, value)

        summary = originals[tag].summary
        if layout in LAYOUTS_WITHOUT_SUMMARY:
            assert resume["summary"] is None, tag
            assert summary not in text, tag
        else:
            assert resume["summary"] == summary and summary in text, tag
    assert {r["layout"] for r in manifest["resumes"] if r["summary"] is None} == {"table"}


def test_contact_details_are_fictional(manifest: dict) -> None:
    for resume in manifest["resumes"]:
        assert resume["email"].rsplit("@", 1)[1] in {"example.com", "example.org", "example.net"}
        digits = "".join(ch for ch in resume["phone"] if ch.isdigit())
        assert digits[-10] in "6789" and len(digits) in (10, 11, 12)


def test_experience_adds_up(manifest: dict) -> None:
    for resume in manifest["resumes"]:
        jobs = resume["experience"]
        assert jobs and jobs[0]["end_year"] is None  # current job first
        spans = sum((job["end_year"] or 2026) - job["start_year"] for job in jobs)
        assert spans == resume["total_experience_years"]


def test_bad_files(out: Path, manifest: dict) -> None:
    assert {b["file"] for b in manifest["bad_files"]} == {
        "bad/image_only.pdf",
        "bad/corrupted.pdf",
        "bad/empty.pdf",
        "bad/not_a_pdf.pdf",
    }
    assert _text(out / "bad/image_only.pdf").strip() == ""  # valid PDF, no text layer
    with pytest.raises(PdfReadError):
        _text(out / "bad/corrupted.pdf")
    assert (out / "bad/empty.pdf").read_bytes() == b""
    assert not (out / "bad/not_a_pdf.pdf").read_bytes().startswith(b"%PDF-")
    assert (out / "bad/corrupted.pdf").read_bytes().startswith(b"%PDF-")  # passes the API check
