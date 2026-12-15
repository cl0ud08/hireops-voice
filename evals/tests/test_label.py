import json
import subprocess
import sys
from pathlib import Path

from evals.dataset import load_labels, load_pairs
from evals.label import render, session

REPO = Path(__file__).resolve().parents[2]


def _answers(*typed: str):
    queue = list(typed)
    return lambda _prompt: queue.pop(0)


def test_session_saves_exactly_the_typed_labels(data_dir: Path, tmp_path: Path) -> None:
    pairs = load_pairs()[:4]
    labels = tmp_path / "labels.jsonl"
    shown: list[str] = []

    saved = session(
        pairs,
        data_dir=data_dir,
        labels_path=labels,
        ask=_answers("5", "x", "2", "s", "1"),  # "x" is rejected and asked again
        show=shown.append,
    )

    assert saved == 3
    assert load_labels(labels) == {pairs[0].id: 5, pairs[1].id: 2, pairs[3].id: 1}
    assert any("Type 1-5" in line for line in shown)


def test_session_resumes_where_it_left_off(data_dir: Path, tmp_path: Path) -> None:
    pairs = load_pairs()[:3]
    labels = tmp_path / "labels.jsonl"
    session(
        pairs, data_dir=data_dir, labels_path=labels, ask=_answers("3", "q"), show=print
    )

    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "4"

    session(pairs, data_dir=data_dir, labels_path=labels, ask=ask, show=lambda _: None)

    assert [pairs[1].id in p for p in asked] == [True, False]
    assert [pairs[2].id in p for p in asked] == [False, True]
    assert load_labels(labels) == {pairs[0].id: 3, pairs[1].id: 4, pairs[2].id: 4}


def test_render_shows_the_job_and_the_extracted_resume_but_no_scores(
    data_dir: Path,
) -> None:
    pair = load_pairs()[0]
    jd = json.loads((data_dir / pair.jd).read_text())

    text = render(pair, data_dir)

    assert jd["title"] in text and all(m in text for m in jd["must_haves"])
    assert "score" not in text.lower()


def test_labeling_never_loads_llm_code() -> None:
    probe = (
        "import sys, evals.label; "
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
