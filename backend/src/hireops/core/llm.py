"""Every LLM and embedding call goes through this module (CLAUDE.md).

Each call is traced (Langfuse, when configured) and logged with model, tokens, latency and
cost. Outputs that feed code are Pydantic models via the providers' structured-output APIs.

Providers (the agreed interfaces): Anthropic (primary) and OpenAI (alternative) for LLM calls;
OpenAI `text-embedding-3-small` for embeddings. SDK exceptions are mapped to
LLMTransientError (retry later) or LLMPermanentError (the same input will fail again), so
callers never import an SDK.
"""

import functools
import json
import logging
import time
from contextlib import AbstractContextManager, nullcontext
from types import TracebackType
from typing import Any, Protocol

import anthropic
import httpx2
import openai
from langfuse import Langfuse
from pydantic import BaseModel, ValidationError

from hireops.core.config import Settings

logger = logging.getLogger(__name__)

EMBEDDING_DIMENSIONS = 1536
SDK_MAX_RETRIES = 1  # queue retries handle longer outages; keep SDK retries from multiplying
DEFAULT_MAX_TOKENS = 16_000

# USD per 1M tokens (input, output), first-party API list prices. Unknown models cost None.
# Claude prices from Anthropic's model table (Haiku 5.5 rate applies to prompts up to 100K
# tokens). Embedding price derived from OpenAI's docs (62,500 pages/$ at ~800 tokens/page).
PRICES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "text-embedding-3-small": (0.02, 0.0),
}

_TRANSIENT_STATUS = {408, 409, 429}


# --- Results and errors --------------------------------------------------------------------------


class LLMError(Exception):
    """Base class for failed LLM or embedding calls."""


class LLMTransientError(LLMError):
    """Timeouts, connection errors, rate limits, server errors, malformed output: retry later."""


class LLMPermanentError(LLMError):
    """Bad requests, refusals, truncated output, misconfiguration: retrying will not help."""


class LLMConfigError(LLMPermanentError):
    """A provider is selected but not configured (e.g. a missing API key)."""


class Usage(BaseModel):
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    cost_usd: float | None


class LLMResult[T: BaseModel](BaseModel):
    output: T
    usage: Usage


class EmbeddingResult(BaseModel):
    vectors: list[list[float]]
    usage: Usage


class LLMProvider(Protocol):
    name: str
    model: str

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]: ...


class EmbeddingProvider(Protocol):
    name: str
    model: str

    async def embed(self, texts: list[str], *, operation: str) -> EmbeddingResult: ...


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    price = PRICES_USD_PER_MTOK.get(model)
    if price is None:
        return None
    return round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 8)


def classify_sdk_error(exc: Exception) -> LLMError:
    """Map an Anthropic/OpenAI SDK exception (same class names in both) to our error types."""
    if isinstance(exc, (anthropic.APIConnectionError, openai.APIConnectionError)):
        return LLMTransientError(type(exc).__name__)  # includes timeouts
    if isinstance(exc, (anthropic.APIStatusError, openai.APIStatusError)):
        status = exc.status_code
        name = f"{type(exc).__name__} ({status})"
        if status >= 500 or status in _TRANSIENT_STATUS:
            return LLMTransientError(name)
        return LLMPermanentError(name)
    if isinstance(exc, ValidationError):
        return LLMTransientError("output failed schema validation")
    return LLMPermanentError(type(exc).__name__)


# --- Tracing and logging -------------------------------------------------------------------------


class Tracer:
    """Langfuse Cloud tracing, or a no-op when its keys are not configured (tests, CI)."""

    def __init__(self, client: Langfuse | None) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> "Tracer":
        if not (settings.langfuse_public_key and settings.langfuse_secret_key):
            return cls(None)
        return cls(
            Langfuse(
                public_key=settings.langfuse_public_key,
                secret_key=settings.langfuse_secret_key.get_secret_value(),
                base_url=settings.langfuse_base_url,
                environment=settings.environment,
            )
        )

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def generation(self, *, name: str, model: str, input: Any) -> AbstractContextManager[Any]:
        if self._client is None:
            return nullcontext(None)
        return self._client.start_as_current_observation(
            as_type="generation", name=name, model=model, input=input
        )

    def flush(self) -> None:
        if self._client is not None:
            self._client.flush()

    def shutdown(self) -> None:
        if self._client is not None:
            self._client.shutdown()


class _Call:
    """Wraps one provider request: times it, traces it, logs it, and maps SDK errors.

    Logs carry the operation, model, tokens, latency and cost; never prompts or outputs.
    """

    def __init__(
        self, tracer: Tracer, *, operation: str, provider: str, model: str, input: Any
    ) -> None:
        self._tracer = tracer
        self._operation, self._provider, self._model, self._input = (
            operation,
            provider,
            model,
            input,
        )

    def __enter__(self) -> "_Call":
        self._started = time.perf_counter()
        self._observation_cm = self._tracer.generation(
            name=self._operation, model=self._model, input=self._input
        )
        self._observation = self._observation_cm.__enter__()
        return self

    def finish(self, *, output: Any, input_tokens: int, output_tokens: int) -> Usage:
        usage = Usage(
            provider=self._provider,
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=round((time.perf_counter() - self._started) * 1000),
            cost_usd=cost_usd(self._model, input_tokens, output_tokens),
        )
        if self._observation is not None:
            self._observation.update(
                output=output,
                usage_details={"input": input_tokens, "output": output_tokens},
                cost_details={"total": usage.cost_usd} if usage.cost_usd is not None else None,
            )
        if usage.cost_usd is None:
            logger.warning("no price configured for model %s; cost not recorded", self._model)
        logger.info(
            "llm call ok op=%s provider=%s model=%s in=%d out=%d latency_ms=%d cost_usd=%s",
            self._operation,
            self._provider,
            self._model,
            input_tokens,
            output_tokens,
            usage.latency_ms,
            usage.cost_usd,
        )
        return usage

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        mapped: LLMError | None = None
        if isinstance(exc, LLMError):
            mapped = exc
        elif isinstance(exc, Exception):
            mapped = classify_sdk_error(exc)
        if mapped is not None:
            latency_ms = round((time.perf_counter() - self._started) * 1000)
            logger.warning(
                "llm call failed op=%s provider=%s model=%s error=%s (%s) latency_ms=%d",
                self._operation,
                self._provider,
                self._model,
                type(mapped).__name__,
                mapped,
                latency_ms,
            )
            if self._observation is not None:
                self._observation.update(level="ERROR", status_message=str(mapped))
        self._observation_cm.__exit__(exc_type, exc, tb)
        if mapped is not None and mapped is not exc:
            raise mapped from exc
        return False


# --- Providers -----------------------------------------------------------------------------------


@functools.cache
def _anthropic_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema in the form Anthropic structured outputs expect (SDK helper)."""
    return anthropic.transform_schema(schema)


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        tracer: Tracer,
        api_key: str | None = None,
        timeout_seconds: float = 60.0,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._effort = effort
        self._tracer = tracer
        self._max_tokens = max_tokens
        # api_key=None lets the SDK resolve ANTHROPIC_API_KEY or an `ant auth login` profile.
        # http_client: tests pass one with a mock transport (the SDK uses httpx2, not httpx).
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            max_retries=SDK_MAX_RETRIES,
            timeout=timeout_seconds,
            http_client=http_client,
        )

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        messages = [{"role": "user", "content": user}]
        with _Call(
            self._tracer,
            operation=operation,
            provider=self.name,
            model=self.model,
            input={"system": system, "messages": messages},
        ) as call:
            # `messages.create` + our own validation, not `messages.parse`: parse validates the
            # JSON before returning, so a refusal or truncation would surface as a schema error
            # (retryable) instead of the permanent failure it is. Check stop_reason first.
            response = await self._client.messages.create(
                model=self.model,
                max_tokens=self._max_tokens,
                system=system,
                messages=messages,
                output_config={
                    "effort": self._effort,
                    "format": {"type": "json_schema", "schema": _anthropic_schema(schema)},
                },
            )
            if response.stop_reason == "refusal":
                raise LLMPermanentError("model refused the request")
            if response.stop_reason == "max_tokens":
                raise LLMPermanentError("output truncated at max_tokens")
            text = "".join(block.text for block in response.content if block.type == "text")
            if not text:
                raise LLMTransientError("no structured output in response")
            parsed = schema.model_validate_json(text)  # ValidationError -> transient
            usage = call.finish(
                output=parsed.model_dump(mode="json"),
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
        return LLMResult[schema](output=parsed, usage=usage)


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        tracer: Tracer,
        api_key: str,
        timeout_seconds: float = 60.0,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._tracer = tracer
        self._max_tokens = max_tokens
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            max_retries=SDK_MAX_RETRIES,
            timeout=timeout_seconds,
            http_client=http_client,
        )

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        with _Call(
            self._tracer,
            operation=operation,
            provider=self.name,
            model=self.model,
            input={"instructions": system, "input": user},
        ) as call:
            # Raw response first: `.parse()` validates the JSON, so a refusal or a truncated
            # (incomplete) response must be detected on the raw body before parsing.
            raw = await self._client.responses.with_raw_response.parse(
                model=self.model,
                instructions=system,
                input=user,
                text_format=schema,
                max_output_tokens=self._max_tokens,
            )
            body = json.loads(raw.text)
            for item in body.get("output") or []:
                for content in item.get("content") or []:
                    if content.get("type") == "refusal":
                        raise LLMPermanentError("model refused the request")
            if body.get("status") == "incomplete":
                reason = (body.get("incomplete_details") or {}).get("reason")
                raise LLMPermanentError(f"incomplete response ({reason})")
            response = raw.parse()  # ValidationError -> transient
            parsed = response.output_parsed
            if parsed is None:
                raise LLMTransientError("no structured output in response")
            usage = call.finish(
                output=parsed.model_dump(mode="json"),
                input_tokens=response.usage.input_tokens if response.usage else 0,
                output_tokens=response.usage.output_tokens if response.usage else 0,
            )
        return LLMResult[schema](output=parsed, usage=usage)


class OpenAIEmbeddings:
    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        tracer: Tracer,
        api_key: str,
        timeout_seconds: float = 60.0,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._tracer = tracer
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            max_retries=SDK_MAX_RETRIES,
            timeout=timeout_seconds,
            http_client=http_client,
        )

    async def embed(self, texts: list[str], *, operation: str) -> EmbeddingResult:
        if not texts:
            raise ValueError("texts must not be empty")
        with _Call(
            self._tracer,
            operation=operation,
            provider=self.name,
            model=self.model,
            input={"texts": len(texts)},  # embeddings inputs are not traced
        ) as call:
            response = await self._client.embeddings.create(model=self.model, input=texts)
            vectors = [item.embedding for item in sorted(response.data, key=lambda d: d.index)]
            if len(vectors) != len(texts) or any(len(v) != EMBEDDING_DIMENSIONS for v in vectors):
                raise LLMPermanentError(f"expected {len(texts)} vectors of {EMBEDDING_DIMENSIONS}")
            usage = call.finish(
                output={"vectors": len(vectors), "dimensions": EMBEDDING_DIMENSIONS},
                input_tokens=response.usage.prompt_tokens,
                output_tokens=0,
            )
        return EmbeddingResult(vectors=vectors, usage=usage)


# --- Factories -----------------------------------------------------------------------------------


def _secret(value: Any) -> str | None:
    return value.get_secret_value() if value is not None else None


def create_llm(settings: Settings, tracer: Tracer) -> LLMProvider:
    if settings.llm_provider == "openai":
        if not settings.openai_llm_model:
            raise LLMConfigError("LLM_PROVIDER=openai requires OPENAI_LLM_MODEL")
        if settings.openai_api_key is None:
            raise LLMConfigError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        return OpenAIProvider(
            model=settings.openai_llm_model,
            tracer=tracer,
            api_key=settings.openai_api_key.get_secret_value(),
            timeout_seconds=settings.llm_timeout_seconds,
        )
    return AnthropicProvider(
        model=settings.llm_model,
        effort=settings.llm_effort,
        tracer=tracer,
        api_key=_secret(settings.anthropic_api_key),
        timeout_seconds=settings.llm_timeout_seconds,
    )


def create_embedder(settings: Settings, tracer: Tracer) -> EmbeddingProvider:
    if settings.openai_api_key is None:
        raise LLMConfigError("embeddings require OPENAI_API_KEY")
    return OpenAIEmbeddings(
        model=settings.embedding_model,
        tracer=tracer,
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.llm_timeout_seconds,
    )
