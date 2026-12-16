"""Keyword baseline scorer: no LLM, fully deterministic. A floor the LLM scorer must beat.

For each recruiter requirement (the JD's must-haves and nice-to-haves, verbatim):
    1    if the term appears in a work-experience bullet
    0.5  if it appears only in the skills list or the profile/summary
    0    if it is missing
The overall score is the LLM scorer's own weighted aggregate (core/scoring.aggregate):
must-haves weigh 2, nice-to-haves 1, out of 100.

Matching is case-insensitive on whole words (`REST APIs`, `CI/CD`, `Node.js`), with any
whitespace between words (PDF lines wrap). No synonyms, no stemming: that is what makes it a
baseline.

Sections come from the headings the synthetic layouts print (classic, two_column, table,
minimal). Lines before the first heading (name, contact, the minimal layout's summary) count
as profile.

    uv run --project backend python -m evals.baseline   # metrics on the pairs labeled so far

Reads the developer's labels; never writes them.
"""

import argparse
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from evals.dataset import LABELS_PATH, PAIRS_PATH, Pair, load_labels, load_pairs
from evals.metrics import RankingReport, Scored, ranking_report
from hireops.core.pdf_text import extract_text
from hireops.core.scoring import Kind, ScoredRequirement, Verdict, aggregate

EXPERIENCE = {"experience", "work experience", "professional experience"}
SKILLS = {"skills", "key skills"}
PROFILE = {"summary", "profile"}
OTHER = {"education", "languages", "languages known", "contact", "curriculum vitae"}
INLINE = re.compile(r"^(skills|education|languages)\s*:", re.IGNORECASE)
ROLE_LINE = re.compile(r"^\d{4}\s*-\s*(\d{4}|present)\s*:", re.IGNORECASE)  # minimal layout
BULLET = re.compile(r"^[-•*]\s+")
YEAR_IN_PARENS = re.compile(r"\(\d{4}")  # "Engineer, Acme (2021 - Present)"
TABLE_PERIOD = re.compile(r"\b\d{4}-(?:\d{4}|present)\b\s*", re.IGNORECASE)  # table layout row
TABLE_HEADER = "company role period highlights"


@dataclass
class Sections:
    bullets: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    profile: list[str] = field(default_factory=list)


def sections(resume_text: str) -> Sections:
    out = Sections()
    current = "profile"
    for raw in resume_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        heading = line.lower()
        if heading in EXPERIENCE:
            current = "experience"
            continue
        if heading in SKILLS:
            current = "skills"
            continue
        if heading in PROFILE:
            current = "profile"
            continue
        if heading in OTHER:
            current = "other"
            continue
        inline = INLINE.match(line)
        if inline:
            current = "skills" if inline.group(1).lower() == "skills" else "other"
            if current == "skills":
                out.skills.append(line[inline.end() :])
            continue
        if ROLE_LINE.match(line):
            current = "experience"
            out.bullets.append("")  # a role starts; its highlights follow
            continue
        if current == "experience":
            period = TABLE_PERIOD.search(line)
            if heading == TABLE_HEADER:
                continue
            if period:  # "Company Role 2023-Present Highlight...": keep the highlight only
                out.bullets.append(line[period.end() :])
            elif BULLET.match(line):
                out.bullets.append(BULLET.sub("", line))
            elif YEAR_IN_PARENS.search(line):
                out.bullets.append("")  # role header line: not a bullet
            elif out.bullets:
                out.bullets[-1] = f"{out.bullets[-1]} {line}".strip()  # wrapped or unmarked
            else:
                out.bullets.append(line)
        elif current == "skills":
            out.skills.append(line)
        elif current == "profile":
            out.profile.append(line)
    out.bullets = [b for b in out.bullets if b]
    return out


def _pattern(term: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in term.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE)


def _found(term: str, lines: Iterable[str]) -> bool:
    pattern = _pattern(term)
    return any(pattern.search(line) for line in lines)


def verdict(term: str, parts: Sections) -> Verdict:
    if _found(term, parts.bullets):
        return "met"  # 1
    if _found(term, parts.skills) or _found(term, parts.profile):
        return "partial"  # 0.5
    return "not_met"  # 0


@dataclass(frozen=True)
class BaselineResult:
    score: float
    items: list[ScoredRequirement]


def keyword_score(
    must_haves: list[str], nice_to_haves: list[str], resume_text: str
) -> BaselineResult:
    parts = sections(resume_text)
    items = []
    requirements: list[tuple[str, Kind]] = [(m, "must") for m in must_haves] + [
        (n, "nice") for n in nice_to_haves
    ]
    for number, (term, kind) in enumerate(requirements, start=1):
        items.append(
            ScoredRequirement(
                id=f"R{number}",
                text=term,
                kind=kind,
                verdict=verdict(term, parts),
                evidence=[],
                reason="keyword match",
            )
        )
    return BaselineResult(score=aggregate(items), items=items)


def score_pairs(pairs: Iterable[Pair], data_dir: Path) -> dict[str, float]:
    """pair id -> keyword baseline score (0-100)."""
    scores: dict[str, float] = {}
    jds: dict[str, dict] = {}
    for pair in pairs:
        jd = jds.setdefault(pair.jd, json.loads((data_dir / pair.jd).read_text()))
        text = extract_text((data_dir / pair.resume).read_bytes())
        scores[pair.id] = keyword_score(jd["must_haves"], jd["nice_to_haves"], text).score
    return scores


def baseline_ranking(
    scores: dict[str, float], labels: dict[str, int], jd_of: dict[str, str]
) -> RankingReport:
    return ranking_report(
        [Scored(pid, jd_of[pid], labels[pid], s) for pid, s in sorted(scores.items())]
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Keyword baseline metrics (no LLM).")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--pairs", type=Path, default=PAIRS_PATH)
    parser.add_argument("--labels", type=Path, default=LABELS_PATH)
    args = parser.parse_args(argv)

    labels = load_labels(args.labels)
    pairs = [p for p in load_pairs(args.pairs) if p.id in labels]
    if not pairs:
        raise SystemExit("no labeled pairs yet: label some with `python -m evals.label`")
    report = baseline_ranking(score_pairs(pairs, args.data), labels, {p.id: p.jd for p in pairs})

    def fmt(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.2f}"

    note = " (indicative only)" if report.indicative_only else ""
    print(f"Keyword baseline on {len(pairs)} labeled pairs")
    print(f"mean precision@5 {fmt(report.mean_precision)}{note}")
    print(f"pooled Spearman  {fmt(report.pooled_spearman)}")
    for jd, (precision, rho) in report.per_jd.items():
        print(
            f"  {Path(jd).stem:28s} labeled {precision.labeled:3d}  "
            f"p@{precision.k} {fmt(precision.value)}  Spearman {fmt(rho)}"
        )


if __name__ == "__main__":
    main()
