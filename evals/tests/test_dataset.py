import json
from collections import Counter
from pathlib import Path

import pytest

from evals.dataset import (
    PAIRS_PATH,
    append_label,
    build_pairs,
    load_labels,
    load_pairs,
)


def test_committed_pairs_match_the_generator(data_dir: Path) -> None:
    assert load_pairs() == build_pairs(data_dir)


def test_one_hundred_unique_pairs_twenty_per_jd() -> None:
    pairs = load_pairs()

    assert len(pairs) == 100 and len({p.id for p in pairs}) == 100
    assert set(Counter(p.jd for p in pairs).values()) == {20}


@pytest.mark.parametrize("prefix", [5, 30, 50, 100])
def test_every_multiple_of_five_prefix_is_balanced_across_jds(prefix: int) -> None:
    counts = Counter(p.jd for p in load_pairs()[:prefix])

    assert len(counts) == 5 and set(counts.values()) == {prefix // 5}


def test_first_thirty_mix_same_role_resumes_and_hard_negatives(data_dir: Path) -> None:
    manifest = json.loads((data_dir / "manifest.json").read_text())
    role = {r["file"]: r["role"] for r in manifest["resumes"]}
    same_role = [role[p.resume] in p.jd for p in load_pairs()[:30]]

    assert 0 < sum(same_role) < 30
    for jd in {
        p.jd for p in load_pairs()
    }:  # all 6 same-role resumes are in each JD's 20
        pairs = [p for p in load_pairs() if p.jd == jd]
        assert sum(role[p.resume] in jd for p in pairs) == 6


def test_wrong_dataset_is_refused(tmp_path: Path, data_dir: Path) -> None:
    (tmp_path / "manifest.json").write_text('{"seed": 7, "resumes": [], "jds": []}')

    with pytest.raises(SystemExit, match="regenerate"):
        build_pairs(tmp_path)


def test_labels_latest_wins_and_are_validated(tmp_path: Path) -> None:
    path = tmp_path / "labels.jsonl"
    append_label("a", 2, path)
    append_label("b", 5, path)
    append_label("a", 4, path)

    assert load_labels(path) == {"a": 4, "b": 5}
    with pytest.raises(ValueError):
        append_label("a", 6, path)
    assert load_labels(tmp_path / "missing.jsonl") == {}


def test_committed_labels_file_is_valid_if_present() -> None:
    labels = load_labels()  # raises on a malformed line or an out-of-range label
    known = {p.id for p in load_pairs()}

    assert set(labels) <= known
    assert PAIRS_PATH.exists()
