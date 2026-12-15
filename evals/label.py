"""Label resume-JD pairs yourself, 1-5. This tool never calls an LLM and never suggests a label.

    uv run --project backend python -m evals.label            # the first 30 pairs
    uv run --project backend python -m evals.label --first 100
    uv run --project backend python -m evals.label --relabel jd_01_backend_python__resume_06

Shows the job (title, must-haves, nice-to-haves, description) and the resume text exactly as
the scoring model sees it (extracted from the PDF). Model scores are never shown, so they
cannot bias the label. Keys: 1-5 rate, s skip (asked again next session), q quit. Progress is
saved after every label (evals/datasets/labels.jsonl); run again to continue where you left off.

Rate how well the candidate fits the job, as a recruiter deciding whom to screen:
    5 strong fit   4 good fit   3 borderline   2 weak fit   1 not a fit
(Precision@5 counts 4 and 5 as "relevant".)
"""

import argparse
import json
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

from hireops.core.pdf_text import extract_text

from evals.dataset import (
    LABELS_PATH,
    PAIRS_PATH,
    Pair,
    append_label,
    load_labels,
    load_pairs,
)

RULE = "=" * 78
SCALE = "5 strong fit  4 good fit  3 borderline  2 weak fit  1 not a fit"


def render(pair: Pair, data_dir: Path) -> str:
    jd = json.loads((data_dir / pair.jd).read_text())
    resume_text = extract_text((data_dir / pair.resume).read_bytes())

    def bullets(items: list[str]) -> str:
        return ", ".join(items) if items else "(none)"

    return "\n".join(
        [
            RULE,
            f"JOB: {jd['title']}",
            f"Must-haves:    {bullets(jd['must_haves'])}",
            f"Nice-to-haves: {bullets(jd['nice_to_haves'])}",
            "",
            textwrap.fill(jd["jd_text"], width=78),
            RULE,
            "RESUME",
            "",
            resume_text.strip(),
            RULE,
        ]
    )


def session(
    pairs: list[Pair],
    *,
    data_dir: Path,
    labels_path: Path,
    ask: Callable[[str], str] = input,
    show: Callable[[str], None] = print,
) -> int:
    """Label unlabeled `pairs` in order. Returns how many labels were saved."""
    labels = load_labels(labels_path)
    todo = [p for p in pairs if p.id not in labels]
    show(
        f"{len(pairs) - len(todo)}/{len(pairs)} labeled. {len(todo)} to go. q quits anytime."
    )
    saved = 0
    for number, pair in enumerate(todo, start=1):
        show(render(pair, data_dir))
        while True:
            answer = ask(
                f"[{number}/{len(todo)}] {pair.id}\n{SCALE}  (s skip, q quit): "
            )
            answer = answer.strip().lower()
            if answer == "q":
                show(f"Saved {saved} label(s). Run again to continue.")
                return saved
            if answer == "s":
                break
            if answer in {"1", "2", "3", "4", "5"}:
                append_label(pair.id, int(answer), labels_path)
                saved += 1
                break
            show("Type 1-5, s or q.")
    show(f"Done: saved {saved} label(s).")
    return saved


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Label resume-JD pairs 1-5 yourself (no LLM involved)."
    )
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--pairs", type=Path, default=PAIRS_PATH)
    parser.add_argument("--labels", type=Path, default=LABELS_PATH)
    parser.add_argument(
        "--first", type=int, default=30, help="label only the first N pairs"
    )
    parser.add_argument("--relabel", metavar="PAIR_ID", help="label one pair again")
    args = parser.parse_args(argv)

    pairs = load_pairs(args.pairs)
    if args.relabel:
        pairs = [p for p in pairs if p.id == args.relabel]
        if not pairs:
            sys.exit(f"unknown pair id {args.relabel!r}")
        # Ask even though it is labeled: the new label is appended and wins.
        pair = pairs[0]
        print(render(pair, args.data))
        answer = input(f"{pair.id}\n{SCALE}: ").strip()
        if answer not in {"1", "2", "3", "4", "5"}:
            sys.exit("not changed")
        append_label(pair.id, int(answer), args.labels)
        print("saved")
        return
    missing = [p for p in pairs[: args.first] if not (args.data / p.resume).exists()]
    if missing:
        sys.exit(
            f"{args.data} lacks {missing[0].resume}: generate the data first with "
            f"`uv run --project backend python backend/scripts/generate_synthetic_data.py "
            f"--out {args.data} --seed 42`"
        )
    try:
        session(pairs[: args.first], data_dir=args.data, labels_path=args.labels)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Labels so far are saved.")


if __name__ == "__main__":
    main()
