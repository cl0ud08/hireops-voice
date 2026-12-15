"""The keyword baseline: rules on hand-made text, every real layout, labels never written."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from evals import baseline, dataset
from evals.baseline import keyword_score, score_pairs, sections, verdict
from evals.dataset import load_pairs
from hireops.core.pdf_text import extract_text

REPO = Path(__file__).resolve().parents[2]

CLASSIC = """Asha Nair
asha@example.com | Pune
Summary
Backend engineer with Kafka experience.
Experience
Senior Engineer, Acme Labs (2021 - Present)
- Built REST APIs in Python serving 7 lakh requests
per day
- Ran PostgreSQL in production
Education
B.Tech, Computer Science (2015)
Skills
Python, Docker, JavaScript
Languages
English, Hindi"""


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("Python", "met"),  # in a bullet (also in skills: the bullet wins)
        ("python", "met"),  # case-insensitive
        ("REST APIs", "met"),
        ("requests per day", "met"),  # wrapped across a PDF line break
        ("Docker", "partial"),  # skills only
        ("Kafka", "partial"),  # summary only
        ("Java", "not_met"),  # whole words: "JavaScript" does not count
        ("Acme", "not_met"),  # role header lines are not bullets
        ("Hindi", "not_met"),  # languages are neither skills nor profile
        ("Kubernetes", "not_met"),
    ],
)
def test_verdict_rules(term: str, expected: str) -> None:
    assert verdict(term, sections(CLASSIC)) == expected


def test_score_uses_the_llm_scorers_weights() -> None:
    # must met (2 x 1) + must partial (2 x 0.5) + nice missing (1 x 0) = 3 of 5
    result = keyword_score(["Python", "Docker"], ["Kubernetes"], CLASSIC)

    assert [i.verdict for i in result.items] == ["met", "partial", "not_met"]
    assert result.score == 60.0


def test_minimal_and_table_layout_shapes() -> None:
    minimal = """MEERA K
Chennai / 0977 / m@example.com
Frontend engineer with 11 years of experience in HTML.
Skills: HTML, CSS
2018-Present: Senior Frontend Engineer at React Labs
Migrated a legacy JavaScript codebase to TypeScript.
Education: B.Sc, 2014"""
    parts = sections(minimal)
    assert verdict("TypeScript", parts) == "met"
    assert verdict("CSS", parts) == "partial"
    assert verdict("React", parts) == "not_met"  # company name in the role line

    table = """Curriculum Vitae
Professional Experience
Company Role Period Highlights
Chaudry Labs DevOps Engineer 2023-Present Cut deployment time with GitHub Actions
pipelines
Key Skills
AWS | Linux"""
    parts = sections(table)
    assert verdict("GitHub Actions pipelines", parts) == "met"
    assert verdict("DevOps", parts) == "not_met"  # the role column is not a highlight
    assert verdict("Linux", parts) == "partial"


def test_every_layout_yields_bullets_and_skills(data_dir: Path) -> None:
    manifest = json.loads((data_dir / "manifest.json").read_text())
    for layout in {r["layout"] for r in manifest["resumes"]}:
        entry = next(r for r in manifest["resumes"] if r["layout"] == layout)
        parts = sections(extract_text((data_dir / entry["file"]).read_bytes()))
        assert parts.bullets, layout
        assert all(verdict(s, parts) != "not_met" for s in entry["skills"]), layout
        for role in entry["experience"]:
            for highlight in role["highlights"]:
                assert any(
                    highlight.rstrip(".")[:30].lower() in b.lower() for b in parts.bullets
                ), (layout, highlight)


def test_all_pairs_score_deterministically_in_range(data_dir: Path) -> None:
    pairs = load_pairs()

    first, second = score_pairs(pairs, data_dir), score_pairs(pairs, data_dir)

    assert first == second and len(first) == 100
    assert all(0 <= s <= 100 for s in first.values())
    assert len(set(first.values())) > 5  # it actually discriminates


def test_baseline_reads_labels_and_never_writes_them(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    labels = tmp_path / "labels.jsonl"
    lines = [
        json.dumps({"pair_id": p.id, "label": 1 + i % 5}) for i, p in enumerate(load_pairs()[:10])
    ]
    labels.write_text("\n".join(lines) + "\n")
    before = labels.read_bytes(), labels.stat().st_mtime_ns

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the baseline must never write labels")

    monkeypatch.setattr(dataset, "append_label", forbidden)
    baseline.main(["--data", str(data_dir), "--labels", str(labels)])

    assert (labels.read_bytes(), labels.stat().st_mtime_ns) == before
    assert "Keyword baseline on 10 labeled pairs" in capsys.readouterr().out
    source = Path(baseline.__file__).read_text()
    assert "append_label" not in source and "LABELS_PATH.write" not in source


def test_baseline_loads_no_llm_code() -> None:
    probe = (
        "import sys, evals.baseline; "
        "bad = [m for m in ('hireops.core.llm', 'hireops.agent.scoring', 'anthropic', "
        "'openai', 'google.genai') if m in sys.modules]; print(bad)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": f"{REPO}:{REPO / 'backend'}", "PATH": ""},
    )

    assert result.stdout.strip() == "[]"
