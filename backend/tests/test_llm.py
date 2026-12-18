"""core/llm.py against mocked provider HTTP APIs: the real SDK clients run, with no network.

The anthropic/openai SDKs send requests through httpx2, so each test injects an httpx2 client
with an in-process MockTransport. As a second line of defence, conftest points both SDKs at a
closed local port, so a request that is not mocked fails instead of reaching a real API.
"""

import json
import logging
from contextlib import contextmanager
from typing import Any

import httpx2
import pytest
from conftest import UNREACHABLE_API
from pydantic import BaseModel, SecretStr

from hireops.core.config import Settings
from hireops.core.llm import (
    EMBEDDING_DIMENSIONS,
    AnthropicProvider,
    LLMConfigError,
    LLMPermanentError,
    LLMTransientError,
    OpenAIEmbeddings,
    OpenAIProvider,
    Tracer,
    cost_usd,
    create_embedder,
    create_llm,
)

pytestmark = pytest.mark.anyio

SECRET_PROMPT = "resume text that must never be logged"


class Person(BaseModel):
    name: str
    years: int


class MockApi:
    """An in-process provider API: returns the queued responses in order (the last repeats)."""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        self._responses = list(responses)
        self.requests: list[httpx2.Request] = []
        self.client = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def last_json(self) -> dict:
        return json.loads(self.requests[-1].content)


def ok(body: dict) -> httpx2.Response:
    return httpx2.Response(200, json=body)


class FakeObservation:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record

    def update(self, **fields: Any) -> None:
        self.record.setdefault("updates", []).append(fields)


class FakeLangfuse:
    """Stands in for the Langfuse client: records generations instead of exporting them."""

    def __init__(self) -> None:
        self.generations: list[dict[str, Any]] = []

    @contextmanager
    def start_as_current_observation(self, **fields: Any):
        record = dict(fields)
        self.generations.append(record)
        yield FakeObservation(record)


def _anthropic(api: MockApi, tracer: Tracer | None = None) -> AnthropicProvider:
    return AnthropicProvider(
        model="claude-haiku-5-5",
        effort="low",
        tracer=tracer or Tracer(None),
        api_key="test-key",
        http_client=api.client,
    )


def _anthropic_message(text: str, stop_reason: str = "end_turn") -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": text},
        ],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1200, "output_tokens": 300},
    }


def _openai_response(content: list[dict], status: str = "completed", reason=None) -> dict:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": status,
        "model": "gpt-test",
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "status": status,
                "role": "assistant",
                "content": content,
            }
        ],
        "usage": {
            "input_tokens": 900,
            "output_tokens": 100,
            "total_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        "incomplete_details": {"reason": reason} if reason else None,
        "error": None,
        "instructions": None,
        "metadata": {},
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }


def _output_text(text: str) -> list[dict]:
    return [{"type": "output_text", "text": text, "annotations": []}]


# A complete production configuration (production refuses to start without Slack or auth).
PRODUCTION: dict[str, Any] = {
    "environment": "production",
    "slack_bot_token": "xoxb-not-real",
    "slack_signing_secret": "not-a-real-secret",
    "slack_approvals_channel_id": "C0TEST",
    "slack_approver_user_ids": ["U0TEST"],
    "jwt_secret": "x" * 32,
}


def _settings(**overrides: Any) -> Settings:
    base = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "redis_url": "redis://localhost/0",
        "rabbitmq_url": "amqp://localhost/",
    }
    return Settings(_env_file=None, **(base | overrides))


# --- Cost --------------------------------------------------------------------------------------


def test_cost_from_price_table() -> None:
    assert cost_usd("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.60)
    assert cost_usd("claude-haiku-5-5", 1200, 300) == pytest.approx(0.00027)
    assert cost_usd("text-embedding-3-small", 500, 0) == pytest.approx(0.00001)
    assert cost_usd("unknown-model", 10, 10) is None


# --- Anthropic ---------------------------------------------------------------------------------


async def test_anthropic_structured_output(caplog: pytest.LogCaptureFixture) -> None:
    api = MockApi(ok(_anthropic_message('{"name": "Asha", "years": 4}')))
    fake = FakeLangfuse()

    with caplog.at_level(logging.INFO, logger="hireops.core.llm"):
        result = await _anthropic(api, Tracer(fake)).structured(
            system="Extract.", user=SECRET_PROMPT, schema=Person, operation="test.extract"
        )

    assert result.output == Person(name="Asha", years=4)
    assert result.usage.model == "claude-haiku-5-5" and result.usage.provider == "anthropic"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (1200, 300)
    assert result.usage.cost_usd == pytest.approx(0.00027)
    assert result.usage.latency_ms >= 0

    assert api.requests[-1].url.path == "/v1/messages"
    request = api.last_json
    assert request["model"] == "claude-haiku-5-5"
    assert request["system"] == "Extract."
    assert request["messages"] == [{"role": "user", "content": SECRET_PROMPT}]
    assert request["output_config"]["effort"] == "low"
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert "budget_tokens" not in json.dumps(request)

    [generation] = fake.generations
    assert generation["as_type"] == "generation" and generation["name"] == "test.extract"
    [update] = generation["updates"]
    assert update["usage_details"] == {"input": 1200, "output": 300}
    assert update["cost_details"] == {"total": pytest.approx(0.00027)}

    assert "llm call ok" in caplog.text and "claude-haiku-5-5" in caplog.text
    assert SECRET_PROMPT not in caplog.text and "Asha" not in caplog.text


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_anthropic_refusal_and_truncation_are_permanent(stop_reason: str) -> None:
    api = MockApi(ok(_anthropic_message("{}", stop_reason)))

    with pytest.raises(LLMPermanentError):
        await _anthropic(api).structured(system="s", user="u", schema=Person, operation="t")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (429, LLMTransientError),
        (500, LLMTransientError),
        (529, LLMTransientError),
        (400, LLMPermanentError),
        (401, LLMPermanentError),
    ],
)
async def test_anthropic_http_errors_are_classified(status: int, error: type) -> None:
    api = MockApi(
        httpx2.Response(
            status,
            headers={"retry-after-ms": "0"},
            json={"type": "error", "error": {"type": "api_error", "message": "x"}},
        )
    )
    fake = FakeLangfuse()

    with pytest.raises(error):
        await _anthropic(api, Tracer(fake)).structured(
            system="s", user="u", schema=Person, operation="t"
        )

    # Transient errors are retried once by the SDK (SDK_MAX_RETRIES), never more.
    assert len(api.requests) == (2 if error is LLMTransientError else 1)
    assert fake.generations[0]["updates"][-1]["level"] == "ERROR"


async def test_anthropic_connection_error_is_transient() -> None:
    api = MockApi(httpx2.ConnectError("down"))

    with pytest.raises(LLMTransientError):
        await _anthropic(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_anthropic_output_not_matching_schema_is_transient() -> None:
    api = MockApi(ok(_anthropic_message('{"name": "Asha"}')))

    with pytest.raises(LLMTransientError):
        await _anthropic(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_unmocked_request_cannot_reach_a_real_api() -> None:
    """The conftest guard: without an injected client, the SDK hits a closed local port."""
    provider = AnthropicProvider(
        model="claude-haiku-5-5", effort="low", tracer=Tracer(None), api_key="test-key"
    )

    assert str(provider._client.base_url).startswith("http://127.0.0.1:9")
    with pytest.raises(LLMTransientError):
        await provider.structured(system="s", user="u", schema=Person, operation="t")


# --- OpenAI ------------------------------------------------------------------------------------


def _openai_llm(api: MockApi) -> OpenAIProvider:
    return OpenAIProvider(
        model="gpt-test", tracer=Tracer(None), api_key="test-key", http_client=api.client
    )


async def test_openai_structured_output() -> None:
    api = MockApi(ok(_openai_response(_output_text('{"name": "Ravi", "years": 2}'))))

    result = await _openai_llm(api).structured(
        system="Extract.", user="text", schema=Person, operation="t"
    )

    assert result.output == Person(name="Ravi", years=2)
    assert (result.usage.input_tokens, result.usage.output_tokens) == (900, 100)
    assert result.usage.cost_usd is None  # no price configured for this model
    assert api.requests[-1].url.path.endswith("/responses")
    request = api.last_json
    assert request["instructions"] == "Extract." and request["input"] == "text"
    assert request["text"]["format"]["type"] == "json_schema"


async def test_openai_refusal_is_permanent() -> None:
    api = MockApi(ok(_openai_response([{"type": "refusal", "refusal": "I can't help."}])))

    with pytest.raises(LLMPermanentError, match="refused"):
        await _openai_llm(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_openai_incomplete_is_permanent() -> None:
    api = MockApi(
        ok(
            _openai_response(
                _output_text('{"name": "Ra'), status="incomplete", reason="max_output_tokens"
            )
        )
    )

    with pytest.raises(LLMPermanentError, match="max_output_tokens"):
        await _openai_llm(api).structured(system="s", user="u", schema=Person, operation="t")


async def test_openai_rate_limit_is_transient() -> None:
    api = MockApi(
        httpx2.Response(429, headers={"retry-after-ms": "0"}, json={"error": {"message": "x"}})
    )

    with pytest.raises(LLMTransientError):
        await _openai_llm(api).structured(system="s", user="u", schema=Person, operation="t")


# --- Embeddings --------------------------------------------------------------------------------


def _embeddings(api: MockApi) -> OpenAIEmbeddings:
    return OpenAIEmbeddings(
        model="text-embedding-3-small", tracer=Tracer(None), api_key="k", http_client=api.client
    )


def _embedding_response(dims: int = EMBEDDING_DIMENSIONS) -> dict:
    return {
        "object": "list",
        "model": "text-embedding-3-small",
        # Returned out of order on purpose: results must be matched by index.
        "data": [
            {"object": "embedding", "index": 1, "embedding": [0.2] * dims},
            {"object": "embedding", "index": 0, "embedding": [0.1] * dims},
        ],
        "usage": {"prompt_tokens": 500, "total_tokens": 500},
    }


async def test_embeddings_are_ordered_and_costed() -> None:
    api = MockApi(ok(_embedding_response()))

    result = await _embeddings(api).embed(["first", "second"], operation="t")

    assert [v[0] for v in result.vectors] == [0.1, 0.2]
    assert all(len(v) == EMBEDDING_DIMENSIONS for v in result.vectors)
    assert result.usage.input_tokens == 500
    assert result.usage.cost_usd == pytest.approx(0.00001)
    assert api.requests[-1].url.path.endswith("/embeddings")
    assert api.last_json["model"] == "text-embedding-3-small"
    assert api.last_json["input"] == ["first", "second"]


async def test_embeddings_with_wrong_dimensions_are_permanent() -> None:
    api = MockApi(ok(_embedding_response(dims=3)))

    with pytest.raises(LLMPermanentError):
        await _embeddings(api).embed(["a", "b"], operation="t")


async def test_embeddings_need_input() -> None:
    with pytest.raises(ValueError):
        await _embeddings(MockApi(ok({}))).embed([], operation="t")


# --- Factories and tracing ---------------------------------------------------------------------


def test_default_llm_is_anthropic_haiku_with_low_effort() -> None:
    llm = create_llm(_settings(), Tracer(None))

    assert isinstance(llm, AnthropicProvider)
    assert (llm.model, llm._effort) == ("claude-haiku-5-5", "low")


def test_openai_llm_needs_model_and_key() -> None:
    with pytest.raises(LLMConfigError, match="OPENAI_LLM_MODEL"):
        create_llm(_settings(llm_provider="openai"), Tracer(None))
    with pytest.raises(LLMConfigError, match="OPENAI_API_KEY"):
        create_llm(_settings(llm_provider="openai", openai_llm_model="m"), Tracer(None))

    llm = create_llm(
        _settings(llm_provider="openai", openai_llm_model="m", openai_api_key=SecretStr("k")),
        Tracer(None),
    )
    assert isinstance(llm, OpenAIProvider) and llm.model == "m"


def test_embedder_needs_openai_key() -> None:
    with pytest.raises(LLMConfigError):
        create_embedder(_settings(), Tracer(None))

    embedder = create_embedder(_settings(openai_api_key=SecretStr("k")), Tracer(None))
    assert embedder.model == "text-embedding-3-small"


def test_tracing_is_off_without_langfuse_keys() -> None:
    assert not Tracer.from_settings(_settings()).enabled
    assert not Tracer.from_settings(_settings(langfuse_public_key="pk")).enabled


def test_tracing_is_on_with_langfuse_keys() -> None:
    tracer = Tracer.from_settings(
        _settings(
            langfuse_public_key="pk-lf-test",
            langfuse_secret_key=SecretStr("sk-lf-test"),
            langfuse_base_url=UNREACHABLE_API,  # never export to Langfuse Cloud from tests
        )
    )
    try:
        assert tracer.enabled
    finally:
        tracer.shutdown()
