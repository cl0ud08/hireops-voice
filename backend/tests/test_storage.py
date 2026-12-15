import uuid
from pathlib import Path

import pytest

from hireops.core import storage
from hireops.core.storage import StorageKeyError

AGENCY = uuid.UUID("00000000-0000-4000-8000-000000000001")


def test_save_read_delete_round_trip(tmp_path: Path) -> None:
    key = storage.save_resume(tmp_path, AGENCY, b"%PDF-1.4 data")

    assert key.startswith(f"resumes/{AGENCY}/") and key.endswith(".pdf")
    assert storage.read(tmp_path, key) == b"%PDF-1.4 data"
    assert not list(tmp_path.rglob("*.part"))  # no partial files left behind

    storage.delete(tmp_path, key)
    assert not (tmp_path / key).exists()
    storage.delete(tmp_path, key)  # deleting twice is fine


def test_keys_are_unique(tmp_path: Path) -> None:
    keys = {storage.save_resume(tmp_path, AGENCY, b"x") for _ in range(20)}

    assert len(keys) == 20


@pytest.mark.parametrize(
    "key",
    ["", "../outside.pdf", "resumes/../../outside.pdf", "/etc/passwd", ".", "resumes/.."],
)
def test_keys_outside_the_root_are_rejected(tmp_path: Path, key: str) -> None:
    root = tmp_path / "storage"
    root.mkdir()
    (tmp_path / "outside.pdf").write_bytes(b"secret")

    with pytest.raises(StorageKeyError):
        storage.read(root, key)
    with pytest.raises(StorageKeyError):
        storage.delete(root, key)
    assert (tmp_path / "outside.pdf").exists()
