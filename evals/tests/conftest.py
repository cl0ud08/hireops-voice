"""Deterministic eval tests: no network, no API keys, no database (they run on every PR)."""

from pathlib import Path

import pytest
from scripts.generate_synthetic_data import generate

from evals.dataset import GENERATOR_COUNT, GENERATOR_SEED

UNROUTABLE = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _no_real_llm_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any accidental provider call fails fast instead of spending money."""
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", UNROUTABLE)
    monkeypatch.setenv("OPENAI_BASE_URL", UNROUTABLE)
    monkeypatch.setattr("hireops.core.llm.GEMINI_BASE_URL", UNROUTABLE)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The eval dataset, regenerated exactly as `data/` (seed 42, 30 resumes)."""
    out = tmp_path_factory.mktemp("eval-data")
    generate(out, seed=GENERATOR_SEED, count=GENERATOR_COUNT)
    return out
