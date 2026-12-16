"""Record and replay of LLM responses (the deterministic-eval fixtures)."""

import json
from pathlib import Path

import pytest
from fakes import scoring_llm

from hireops.agent.scoring import JobInput, score_application
from hireops.core.llm import (
    RERECORD_HINT,
    FixtureMissingError,
    LLMPermanentError,
    RecordingLLM,
    ReplayLLM,
    fixture_key,
)
from hireops.core.scoring import SCORING_OPERATION, ExtractedRequirements, Verdicts

pytestmark = pytest.mark.anyio

JOB = JobInput(
    title="Backend", jd_text="Python role", must_haves=["Python"], nice_to_haves=["Redis"]
)
RESUME = "Asha Nair\nSkills: Python, FastAPI"


def _snapshot(directory: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in directory.iterdir()}


async def _record(directory: Path) -> object:
    return await score_application(
        RecordingLLM(scoring_llm(), directory), job=JOB, resume_text=RESUME
    )


async def test_recorded_run_replays_identically_without_the_live_llm(tmp_path: Path) -> None:
    live = await _record(tmp_path)

    replay = ReplayLLM(tmp_path, model="fake-llm")
    replayed = await score_application(replay, job=JOB, resume_text=RESUME)

    assert replayed.model_dump() == live.model_dump()  # verdicts, quotes, usage, cost
    assert replay.calls == 2  # requirements + verdicts


async def test_fixture_files_are_stable_json(tmp_path: Path) -> None:
    await _record(tmp_path)
    first = _snapshot(tmp_path)

    await _record(tmp_path)

    assert _snapshot(tmp_path) == first
    record = json.loads(next(iter(first.values())))
    assert set(record) == {"key", "operation", "schema", "output", "usage"}


async def test_changed_prompt_fails_with_the_rerecord_hint(tmp_path: Path) -> None:
    await _record(tmp_path)

    with pytest.raises(FixtureMissingError) as error:
        await score_application(ReplayLLM(tmp_path), job=JOB, resume_text=RESUME + "\nNew line")

    assert RERECORD_HINT in str(error.value)
    assert isinstance(error.value, LLMPermanentError)  # a worker would not retry it


def test_key_covers_operation_schema_and_prompts_but_not_the_model() -> None:
    base = {"operation": "op", "schema": Verdicts, "system": "s", "user": "u"}

    variants = [
        {**base, "operation": "other"},
        {**base, "schema": ExtractedRequirements},
        {**base, "system": "s2"},
        {**base, "user": "u2"},
    ]

    assert len({fixture_key(**v) for v in [base, *variants]}) == 5


async def test_replay_never_calls_a_provider(tmp_path: Path) -> None:
    # An empty fixture directory: any request must fail locally, not reach a network.
    with pytest.raises(FixtureMissingError):
        await ReplayLLM(tmp_path).structured(
            system="s", user="u", schema=Verdicts, operation=SCORING_OPERATION
        )
