"""Workflow hygiene: deterministic evals on every PR; live evals only when run by hand."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(name: str) -> dict:
    document = yaml.safe_load((WORKFLOWS / name).read_text())
    document["on"] = document.pop(True, document.get("on"))  # YAML 1.1 reads `on` as True
    return document


def test_live_evals_only_run_manually() -> None:
    workflow = _load("evals.yml")

    assert set(workflow["on"]) == {"workflow_dispatch"}  # no PR, push or schedule trigger
    assert workflow["permissions"] == {"contents": "read"}


def test_live_evals_never_reach_production_settings() -> None:
    env = _load("evals.yml")["jobs"]["scoring"]["env"]

    assert env["ENVIRONMENT"] == "development" and env["LLM_PROVIDER"] == "gemini"


def test_ci_runs_the_deterministic_evals_on_every_pull_request() -> None:
    ci = _load("ci.yml")

    assert "pull_request" in ci["on"]
    runs = [step.get("run", "") for job in ci["jobs"].values() for step in job["steps"]]
    assert any("pytest" in run and "evals/tests" in run for run in runs)
    assert not any("evals.run" in run for run in runs)  # no live LLM calls in CI
