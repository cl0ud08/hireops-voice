"""An honest scripted LLM for runner tests: no network, no cost."""

import re

from pydantic import BaseModel

from hireops.core.llm import LLMResult, LLMTransientError, Usage
from hireops.core.scoring import (
    REQUIREMENTS_OPERATION,
    ExtractedRequirements,
    RequirementVerdict,
    Verdicts,
)

LINE = re.compile(r"^(R\d+) \[(?:must|nice)\] (.+)$", re.MULTILINE)


class HonestLLM:
    """met (quoting the line) when a requirement's text occurs in a resume line; else not_met."""

    name = "fake"
    model = "fake-model"

    def __init__(self, fail_pairs_containing: str | None = None, cost: float = 0.001) -> None:
        self.calls: list[str] = []
        self._fail = fail_pairs_containing
        self._cost = cost

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        self.calls.append(operation)
        usage = Usage(
            provider="fake",
            model=self.model,
            input_tokens=1000,
            output_tokens=100,
            latency_ms=100 * (1 + len(self.calls) % 3),
            cost_usd=self._cost,
            cost_label="estimated_paid_tier_cost_usd",
        )
        if operation == REQUIREMENTS_OPERATION:
            return LLMResult[schema](output=ExtractedRequirements(), usage=usage)
        if self._fail and self._fail in user:
            raise LLMTransientError("429")
        resume = user.split("<resume>\n", 1)[1].rsplit("\n</resume>", 1)[0]
        lines = [line.strip() for line in resume.splitlines() if line.strip()]
        verdicts = []
        for rid, text in LINE.findall(user.split("<resume>", 1)[0]):
            hits = [line for line in lines if text.lower() in line.lower()]
            verdicts.append(
                RequirementVerdict(
                    requirement_id=rid,
                    verdict="met" if hits else "not_met",
                    evidence=hits[:1],
                    reason="r",
                )
            )
        return LLMResult[schema](output=Verdicts(verdicts=verdicts), usage=usage)
