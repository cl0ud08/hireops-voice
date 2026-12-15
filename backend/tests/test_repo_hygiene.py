"""The root .gitignore keeps secrets, candidate data and build artifacts out of git."""

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

MUST_BE_IGNORED = [
    # secrets
    ".env",
    ".env.local",
    ".env.production",
    "secrets/slack.json",
    "deploy.pem",
    "tls.key",
    "credentials.json",
    "service-account-gcal.json",
    # candidate data: resumes, recordings, generated data
    "data/resumes/candidate_01.pdf",
    "resumes/cv.pdf",
    "recordings/call_01.wav",
    "backend/tmp/call.mp3",
    # build artifacts
    "backend/.venv/bin/python",
    "backend/src/hireops/__pycache__/main.cpython-312.pyc",
    "backend/dist/hireops-0.1.0-py3-none-any.whl",
    "backend/.pytest_cache/v/cache/nodeids",
    "backend/.ruff_cache/CACHEDIR.TAG",
    "web/node_modules/next/package.json",
    "web/.next/build-manifest.json",
]

MUST_NOT_BE_IGNORED = [
    ".env.example",
    "backend/uv.lock",
    "backend/src/hireops/api/main.py",
    "evals/results/report.md",
]


def _is_ignored(path: str) -> bool:
    # --no-index: test the ignore rules themselves, whether or not the path is tracked.
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", path],
        cwd=REPO_ROOT,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git check-ignore failed for {path!r}")
    return result.returncode == 0


@pytest.mark.parametrize("path", MUST_BE_IGNORED)
def test_sensitive_and_generated_paths_are_ignored(path: str) -> None:
    assert _is_ignored(path)


@pytest.mark.parametrize("path", MUST_NOT_BE_IGNORED)
def test_source_paths_are_not_ignored(path: str) -> None:
    assert not _is_ignored(path)


def test_no_tracked_file_matches_ignore_rules() -> None:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--ignored", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ""
