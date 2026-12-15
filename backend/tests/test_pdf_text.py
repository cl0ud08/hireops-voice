"""PDF text extraction against the generator's resumes and bad files."""

import io
import json
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

from hireops.core.pdf_text import (
    InvalidPdfError,
    NoTextError,
    TextTooLongError,
    extract_text,
)
from scripts.generate_synthetic_data import generate


@pytest.fixture(scope="module")
def data(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("pdfs")
    generate(out, seed=42, count=8)  # two of each layout
    return out


@pytest.fixture(scope="module")
def manifest(data: Path) -> dict:
    return json.loads((data / "manifest.json").read_text())


def test_extracts_text_from_every_layout(data: Path, manifest: dict) -> None:
    for resume in manifest["resumes"]:
        text = extract_text((data / resume["file"]).read_bytes())

        assert resume["email"] in text, resume["layout"]
        assert resume["phone"] in text, resume["layout"]
        assert resume["experience"][0]["company"] in text, resume["layout"]
        assert "\n\n\n" not in text and text == text.strip()


def test_extraction_is_deterministic(data: Path, manifest: dict) -> None:
    pdf = (data / manifest["resumes"][1]["file"]).read_bytes()  # two-column layout

    assert extract_text(pdf) == extract_text(pdf)


def test_image_only_pdf_has_no_text(data: Path) -> None:
    with pytest.raises(NoTextError):
        extract_text((data / "bad/image_only.pdf").read_bytes())


@pytest.mark.parametrize("name", ["corrupted.pdf", "empty.pdf", "not_a_pdf.pdf"])
def test_unreadable_files_are_invalid(data: Path, name: str) -> None:
    with pytest.raises(InvalidPdfError):
        extract_text((data / "bad" / name).read_bytes())


def test_password_protected_pdf_is_invalid(data: Path, manifest: dict) -> None:
    writer = PdfWriter(clone_from=PdfReader(data / manifest["resumes"][0]["file"]))
    writer.encrypt(user_password="secret", owner_password="secret")
    buffer = io.BytesIO()
    writer.write(buffer)

    with pytest.raises(InvalidPdfError):
        extract_text(buffer.getvalue())


def test_long_documents_are_rejected_not_truncated(data: Path, manifest: dict) -> None:
    pdf = (data / manifest["resumes"][0]["file"]).read_bytes()

    with pytest.raises(TextTooLongError, match="characters"):
        extract_text(pdf, max_chars=100)
    with pytest.raises(TextTooLongError, match="pages"):
        extract_text(pdf, max_pages=0)
