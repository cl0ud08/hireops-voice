"""Text extraction from resume PDFs (pypdf).

The returned text is stored as `candidates.resume_text` and is exactly what the LLM sees, so
Phase 2 can validate evidence quotes against it. Failures raise PdfTextError subclasses; all
of them are permanent (retrying the same bytes cannot succeed). Long text is rejected, never
silently truncated. CPU-bound: call via asyncio.to_thread() from async code.
"""

import io
import re

from pypdf import PdfReader

MAX_PAGES = 20
MAX_CHARS = 50_000
MIN_CHARS = 30  # fewer non-whitespace characters than this means no usable text layer


class PdfTextError(Exception):
    """Base class: the PDF cannot yield usable text."""


class InvalidPdfError(PdfTextError):
    """Not a readable PDF (corrupted, truncated, encrypted, or not a PDF at all)."""


class NoTextError(PdfTextError):
    """A valid PDF without a usable text layer (e.g. a scanned image)."""


class TextTooLongError(PdfTextError):
    """More pages or text than a resume plausibly has."""


_TRAILING_SPACE = re.compile(r"[ \t]+\n")
_BLANK_LINES = re.compile(r"\n{3,}")


def extract_text(data: bytes, *, max_pages: int = MAX_PAGES, max_chars: int = MAX_CHARS) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise InvalidPdfError("encrypted PDF")
        if len(reader.pages) > max_pages:
            raise TextTooLongError(f"{len(reader.pages)} pages (limit {max_pages})")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except PdfTextError:
        raise
    except Exception as exc:  # pypdf raises many types for malformed input
        raise InvalidPdfError(type(exc).__name__) from exc

    text = _BLANK_LINES.sub("\n\n", _TRAILING_SPACE.sub("\n", text)).strip()
    if sum(not ch.isspace() for ch in text) < MIN_CHARS:
        raise NoTextError("no extractable text")
    if len(text) > max_chars:
        raise TextTooLongError(f"{len(text)} characters (limit {max_chars})")
    return text
