"""The scoring eval set: resume-JD pairs over the synthetic data, and the developer's labels.

Pairs come from the generator's output (`data/`, seed 42, 30 resumes, 5 JDs) and are
committed as `evals/datasets/pairs.json`, so the set and its order never drift. Per JD: the 6
resumes written for that role, plus the 14 other resumes whose skills overlap the JD's
must-haves most ("hard negatives", ties by file name): 20 per JD, 100 in all.

Order: round-robin across JDs, so any prefix is balanced across jobs (the first 30 pairs are 6
per JD). Within a JD, same-role resumes and hard negatives alternate, so even a short prefix
holds both kinds.

Labels are the developer's own 1-5 ratings (`evals/datasets/labels.jsonl`, written only by the
labeling CLI). The latest label for a pair wins. Labels are never generated.

Rebuild pairs (only needed if the generator changes):
    uv run --project backend python -m evals.dataset --data data
"""

import argparse
import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
PAIRS_PATH = EVALS_DIR / "datasets" / "pairs.json"
LABELS_PATH = EVALS_DIR / "datasets" / "labels.jsonl"

GENERATOR_SEED = 42
GENERATOR_COUNT = 30
PER_JD = 20
LABELS = (1, 2, 3, 4, 5)
RELEVANT_MIN_LABEL = (
    4  # precision@5: a pair is relevant when the developer rated it 4 or 5
)


@dataclass(frozen=True)
class Pair:
    id: str
    jd: str  # path relative to the data directory
    resume: str


def jd_key(jd_file: str) -> str:
    return Path(jd_file).stem  # e.g. jd_01_backend_python


def _role(jd_file: str) -> str:
    return jd_key(jd_file).split("_", 2)[2]


def _overlap(must_haves: list[str], skills: list[str]) -> int:
    lowered = [s.lower() for s in skills]
    return sum(
        any(m.lower() in s or s in m.lower() for s in lowered) for m in must_haves
    )


def build_pairs(data_dir: Path) -> list[Pair]:
    manifest = json.loads((data_dir / "manifest.json").read_text())
    if (
        manifest.get("seed") != GENERATOR_SEED
        or len(manifest["resumes"]) != GENERATOR_COUNT
    ):
        raise SystemExit(
            f"{data_dir} is not the eval dataset: regenerate it with "
            f"`python backend/scripts/generate_synthetic_data.py --out {data_dir} "
            f"--seed {GENERATOR_SEED}`"
        )
    per_jd: list[list[Pair]] = []
    for jd_file in manifest["jds"]:
        jd = json.loads((data_dir / jd_file).read_text())
        same = sorted(
            r["file"] for r in manifest["resumes"] if r["role"] == _role(jd_file)
        )
        others = sorted(
            (r for r in manifest["resumes"] if r["role"] != _role(jd_file)),
            key=lambda r: (-_overlap(jd["must_haves"], r["skills"]), r["file"]),
        )
        negatives = [r["file"] for r in others[: PER_JD - len(same)]]
        rng = random.Random(f"{GENERATOR_SEED}:{jd_key(jd_file)}")
        rng.shuffle(same)  # spread same-role strength across the prefix, reproducibly
        interleaved = [
            f for pair in zip_longest(same, negatives) for f in pair if f is not None
        ]
        per_jd.append(
            [
                Pair(id=f"{jd_key(jd_file)}__{Path(f).stem}", jd=jd_file, resume=f)
                for f in interleaved
            ]
        )
    return [p for row in zip_longest(*per_jd) for p in row if p is not None]


def load_pairs(path: Path = PAIRS_PATH) -> list[Pair]:
    return [Pair(**p) for p in json.loads(path.read_text())["pairs"]]


def write_pairs(pairs: list[Pair], path: Path = PAIRS_PATH) -> None:
    document = {
        "note": (
            "Resume-JD pairs for the scoring eval, over synthetic data generated with "
            f"seed {GENERATOR_SEED} ({GENERATOR_COUNT} resumes, 5 JDs). Built by "
            "`python -m evals.dataset`; see evals/dataset.py for the selection and order."
        ),
        "generator": {"seed": GENERATOR_SEED, "count": GENERATOR_COUNT},
        "pairs": [{"id": p.id, "jd": p.jd, "resume": p.resume} for p in pairs],
    }
    path.write_text(json.dumps(document, indent=2) + "\n")


# --- labels ------------------------------------------------------------------------------------


def load_labels(path: Path = LABELS_PATH) -> dict[str, int]:
    """pair id -> the developer's latest 1-5 label."""
    labels: dict[str, int] = {}
    if not path.exists():
        return labels
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        if record["label"] not in LABELS:
            raise ValueError(
                f"{path}:{number}: label must be 1-5, got {record['label']!r}"
            )
        labels[record["pair_id"]] = record["label"]
    return labels


def append_label(pair_id: str, label: int, path: Path = LABELS_PATH) -> None:
    if label not in LABELS:
        raise ValueError(f"label must be 1-5, got {label!r}")
    record = {
        "pair_id": pair_id,
        "label": label,
        "labeled_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with path.open("a") as handle:
        handle.write(json.dumps(record) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--out", type=Path, default=PAIRS_PATH)
    args = parser.parse_args()
    pairs = build_pairs(args.data)
    write_pairs(pairs, args.out)
    print(f"wrote {len(pairs)} pairs to {args.out}")


if __name__ == "__main__":
    main()
