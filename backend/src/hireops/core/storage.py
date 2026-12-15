"""Resume file storage on the local filesystem (development). S3 replaces this in Phase 9 behind
the same functions; there is deliberately no storage interface until then (CLAUDE.md).

Keys are generated here, never taken from user input (the uploaded filename is ignored), and
every key is checked to resolve inside the storage root before it is read or written.
The functions do blocking file I/O: call them via asyncio.to_thread() from async code.
"""

import uuid
from pathlib import Path


class StorageKeyError(ValueError):
    """A key that is malformed or points outside the storage root."""


def _resolve(root: Path, key: str) -> Path:
    if not key or Path(key).is_absolute():
        raise StorageKeyError("invalid storage key")
    base = root.resolve()
    path = (base / key).resolve()
    if not path.is_relative_to(base) or path == base:
        raise StorageKeyError("invalid storage key")
    return path


def save_resume(root: Path, agency_id: uuid.UUID, data: bytes) -> str:
    """Store a resume PDF and return its key, e.g. `resumes/<agency_id>/<random>.pdf`."""
    key = f"resumes/{agency_id}/{uuid.uuid4().hex}.pdf"
    path = _resolve(root, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    partial.write_bytes(data)
    partial.replace(path)  # atomic: readers never see a half-written file
    return key


def read(root: Path, key: str) -> bytes:
    return _resolve(root, key).read_bytes()


def delete(root: Path, key: str) -> None:
    """Remove a stored file (used to clean up when an upload fails after saving)."""
    _resolve(root, key).unlink(missing_ok=True)
