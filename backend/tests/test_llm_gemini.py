"""Gemini (generate_content and embed_content) against a mocked API: the real SDK, no network.

Request and response shapes were recorded from google-genai 3.9.0 through a mock transport.
"""

import json
import logging
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from test_llm import SECRET_PROMPT, FakeLangfuse, MockApi, Person, _settings, ok

from hireops.core.llm import (
    FREE_TIER_COST_LABEL,
    GeminiProvider,
    LLMConfigError,
    LLMPermanentError,
    LLMTransientError,
    Tracer,
    create_llm,
    gemini_schema,
)
from hireops.core.profile import CandidateProfile

pytestmark = pytest.mark.anyio

USAGE = {
    "promptTokenCount": 1000,
    "candidatesTokenCount": 200,
    "thoughtsTokenCount": 50,
    "totalTokenCount": 1250,
}


def _gemini(api: MockApi, tracer: Tracer | None = None) -> GeminiProvider:
    return GeminiProvider(
        model="gemini-3.5-flash-lite",
        effort="low",
        tracer=tracer or Tracer(None),
        api_key="test-key",
        http_client=api.client,
    )


def _response(
    parts: list[dict[str, Any]], finish_reason: str = "STOP", **extra: Any
) -> dict[str, Any]:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": finish_reason}
        ],
        "usageMetadata": USAGE,
        "modelVersion": "gemini-3.5-flash-lite",
    } | extra


def _text(text: str) -> list[dict[str, Any]]:
    return [{"text": text}]


def _error(status: int, name: str) -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"code": status, "message": "x", "status": name}})


async def test_gemini_structured_output(caplog: pytest.LogCaptureFixture) -> None:
    api = MockApi(
        ok(
            _response(
                [
                    {"text": "thinking about it", "thought": True},
                    {"text": '{"name": "Asha", "years": 4}'},
                ]
            )
        )
    )
    fake = FakeLangfuse()

    with caplog.at_level(logging.INFO, logger="hireops.core.llm"):
        result = await _gemini(api, Tracer(fake)).structured(
            system="Extract.", user=SECRET_PROMPT, schema=Person, operation="test.extract"
        )

    assert result.output == Person(name="Asha", years=4)
    assert result.usage.provider == "gemini" and result.usage.model == "gemini-3.5-flash-lite"
    # Thinking tokens are billed as output.
    assert (result.usage.input_tokens, result.usage.output_tokens) == (1000, 250)
    assert result.usage.cost_usd == pytest.approx((1000 * 0.30 + 250 * 2.50) / 1e6)
    assert result.usage.cost_label == FREE_TIER_COST_LABEL == "estimated_paid_tier_cost_usd"

    request = api.requests[-1]
    assert request.url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert request.headers["x-goog-api-key"] == "test-key"
    body = json.loads(request.content)
    assert body["contents"][0]["parts"] == [{"text": SECRET_PROMPT}]
    assert body["systemInstruction"]["parts"] == [{"text": "Extract."}]
    generation = body["generationConfig"]
    assert generation["responseMimeType"] == "application/json"
    assert generation["responseJsonSchema"] == gemini_schema(Person)
    assert json.dumps(generation["thinkingConfig"]).lower().count('"low"') == 1

    [update] = fake.generations[0]["updates"]
    assert update["metadata"]["cost_label"] == "estimated_paid_tier_cost_usd"
    assert "estimated_paid_tier_cost_usd=" in caplog.text
    assert SECRET_PROMPT not in caplog.text and "Asha" not in caplog.text


def test_gemini_schema_is_inlined_without_defaults() -> None:
    schema = gemini_schema(CandidateProfile)
    text = json.dumps(schema)

    assert "$ref" not in text and "$defs" not in text and '"default"' not in text
    experience = schema["properties"]["experience"]["items"]
    assert experience["type"] == "object" and "highlights" in experience["properties"]
    assert schema["additionalProperties"] is False and experience["additionalProperties"] is False


@pytest.mark.parametrize("reason", ["MAX_TOKENS", "SAFETY", "RECITATION", "PROHIBITED_CONTENT"])
async def test_gemini_stopped_generation_is_permanent(reason: str) -> None:
    api = MockApi(ok(_response(_text('{"name": "As'), finish_reason=reason)))

    with pytest.raises(LLMPermanentError):
        await _gemini(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_gemini_blocked_prompt_is_permanent() -> None:
    api = MockApi(ok({"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": USAGE}))

    with pytest.raises(LLMPermanentError, match="prompt blocked"):
        await _gemini(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_gemini_invalid_output_is_transient() -> None:
    api = MockApi(ok(_response(_text('{"name": "Asha", "years": "four"}'))))

    with pytest.raises(LLMTransientError):
        await _gemini(api).structured(system="s", user="u", schema=Person, operation="t")


@pytest.mark.parametrize(
    ("status", "name", "error"),
    [
        (429, "RESOURCE_EXHAUSTED", LLMTransientError),
        (500, "INTERNAL", LLMTransientError),
        (503, "UNAVAILABLE", LLMTransientError),
        (400, "INVALID_ARGUMENT", LLMPermanentError),
        (403, "PERMISSION_DENIED", LLMPermanentError),
    ],
)
async def test_gemini_http_errors_are_classified(status: int, name: str, error: type) -> None:
    api = MockApi(_error(status, name))

    with pytest.raises(error, match=name):
        await _gemini(api).structured(system="s", user="u", schema=Person, operation="t")

    # The SDK retries transient errors once (attempts = 1 + SDK_MAX_RETRIES), never more.
    assert len(api.requests) == (2 if error is LLMTransientError else 1)


async def test_gemini_connection_error_is_transient() -> None:
    api = MockApi(httpx2.ConnectError("down"))

    with pytest.raises(LLMTransientError):
        await _gemini(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_unmocked_gemini_request_cannot_reach_google() -> None:
    provider = GeminiProvider(
        model="gemini-3.5-flash-lite", effort="low", tracer=Tracer(None), api_key="test-key"
    )

    with pytest.raises(LLMTransientError):
        await provider.structured(system="s", user="u", schema=Person, operation="t")


def test_gemini_llm_needs_key_and_is_refused_in_production() -> None:
    with pytest.raises(LLMConfigError, match="GEMINI_API_KEY"):
        create_llm(_settings(llm_provider="gemini"), Tracer(None))
    with pytest.raises(LLMConfigError, match="ENVIRONMENT=production"):
        create_llm(
            _settings(
                llm_provider="gemini",
                gemini_api_key=SecretStr("k"),
                environment="production",
            ),
            Tracer(None),
        )

    llm = create_llm(_settings(llm_provider="gemini", gemini_api_key=SecretStr("k")), Tracer(None))
    assert isinstance(llm, GeminiProvider) and llm.model == "gemini-3.5-flash-lite"
