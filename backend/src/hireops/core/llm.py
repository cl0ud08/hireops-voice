"""Every LLM and embedding call goes through this module (CLAUDE.md).

Each call is traced (Langfuse, when configured) and logged with model, tokens, latency and
cost. Outputs that feed code are Pydantic models via the providers' structured-output APIs.

Providers (the agreed interfaces): Anthropic (primary) and OpenAI (alternative) for LLM calls,
OpenAI `text-embedding-3-small` for embeddings, and the Gemini free tier for both in development
(synthetic data only: Google may use free-tier inputs and outputs, so Gemini is refused when
ENVIRONMENT=production). SDK exceptions are mapped to LLMTransientError (retry later) or
LLMPermanentError (the same input will fail again), so callers never import an SDK.
"""

import asyncio
import functools
import hashlib
import json
import logging
import math
import time
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

import aiohttp
import anthropic
import httpx2
import openai
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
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
    # Gemini paid (Standard) tier list prices, confirmed on the official pricing page on
    # 2026-12-15; output includes thinking tokens. The free tier is billed $0, so these give
    # an "estimated paid-tier cost" (see Usage.cost_label).
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-embedding-001": (0.15, 0.0),
}

COST_LABEL = "cost_usd"
FREE_TIER_COST_LABEL = "estimated_paid_tier_cost_usd"

# Tests point this at a closed local port (the google-genai SDK reads no base-URL variable).
GEMINI_BASE_URL: str | None = None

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
    # "cost_usd" for billed calls; "estimated_paid_tier_cost_usd" for free-tier calls, which cost
    # nothing now: the figure is what the same call would cost on the paid tier.
    cost_label: str = COST_LABEL
    tokens_estimated: bool = False  # True when the provider did not report token counts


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


def cost_label(*usages: Usage) -> str:
    """The label for a combined cost: estimated if any call used a free tier."""
    labels = {usage.cost_label for usage in usages}
    return FREE_TIER_COST_LABEL if FREE_TIER_COST_LABEL in labels else COST_LABEL


def total_cost(*usages: Usage) -> float | None:
    """Sum of the calls' costs; None if any call's cost is unknown."""
    if any(usage.cost_usd is None for usage in usages):
        return None
    return round(sum(usage.cost_usd or 0.0 for usage in usages), 8)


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
    if isinstance(exc, genai_errors.APIError):
        status = exc.code or 0
        name = f"Gemini {exc.status or type(exc).__name__} ({status})"
        if status >= 500 or status in _TRANSIENT_STATUS:
            return LLMTransientError(name)  # 429 covers per-minute and daily quota
        return LLMPermanentError(name)
    if isinstance(exc, httpx2.TransportError):
        return LLMTransientError(type(exc).__name__)  # Gemini SDK: connection errors, timeouts
    # The Gemini SDK sends async requests with aiohttp whenever it is installed (slack-bolt's
    # async client needs it): connection errors and timeouts are transient there too.
    if isinstance(exc, (aiohttp.ClientConnectionError, asyncio.TimeoutError)):
        return LLMTransientError(type(exc).__name__)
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

    def finish(
        self,
        *,
        output: Any,
        input_tokens: int,
        output_tokens: int,
        free_tier: bool = False,
        tokens_estimated: bool = False,
    ) -> Usage:
        usage = Usage(
            provider=self._provider,
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=round((time.perf_counter() - self._started) * 1000),
            cost_usd=cost_usd(self._model, input_tokens, output_tokens),
            cost_label=FREE_TIER_COST_LABEL if free_tier else COST_LABEL,
            tokens_estimated=tokens_estimated,
        )
        if self._observation is not None:
            self._observation.update(
                output=output,
                usage_details={"input": input_tokens, "output": output_tokens},
                cost_details={"total": usage.cost_usd} if usage.cost_usd is not None else None,
                metadata={
                    "cost_label": usage.cost_label,
                    "tokens_estimated": usage.tokens_estimated,
                },
            )
        if usage.cost_usd is None:
            logger.warning("no price configured for model %s; cost not recorded", self._model)
        logger.info(
            "llm call ok op=%s provider=%s model=%s in=%d%s out=%d latency_ms=%d %s=%s",
            self._operation,
            self._provider,
            self._model,
            input_tokens,
            " (estimated)" if tokens_estimated else "",
            output_tokens,
            usage.latency_ms,
            usage.cost_label,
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


def _gemini_client(
    api_key: str, timeout_seconds: float, http_client: httpx2.AsyncClient | None
) -> genai.Client:
    return genai.Client(
        api_key=api_key,
        http_options=genai_types.HttpOptions(
            base_url=GEMINI_BASE_URL,
            timeout=round(timeout_seconds * 1000),  # milliseconds
            retry_options=genai_types.HttpRetryOptions(attempts=1 + SDK_MAX_RETRIES),
            # tests pass a client with a mock transport (the SDK uses httpx2)
            httpx_async_client=http_client,
        ),
    )


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            return _inline_refs(defs[node["$ref"].rsplit("/", 1)[1]], defs)
        out = {k: _inline_refs(v, defs) for k, v in node.items() if k not in ("$defs", "default")}
        if out.get("type") == "object" and "properties" in out:
            out.setdefault("additionalProperties", False)
        return out
    if isinstance(node, list):
        return [_inline_refs(item, defs) for item in node]
    return node


@functools.cache
def gemini_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema in a form Gemini's `response_json_schema` documents.

    Nested models are inlined ($defs/$ref removed) and `default` keys dropped (not among
    Gemini's documented keywords). Our models are not recursive, so inlining terminates.
    """
    return _inline_refs(schema.model_json_schema(), schema.model_json_schema().get("$defs", {}))


class GeminiProvider:
    """Gemini via `generate_content` (Google calls it legacy but fully supported; the newer
    Interactions API stores free-tier requests for a day by default)."""

    name = "gemini"
    free_tier = True  # billed nothing; costs are logged as estimated paid-tier cost

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        tracer: Tracer,
        api_key: str,
        timeout_seconds: float = 60.0,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._effort = effort
        self._tracer = tracer
        self._max_tokens = max_tokens
        self._client = _gemini_client(api_key, timeout_seconds, http_client)

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        config = genai_types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=gemini_schema(schema),
            thinking_config=genai_types.ThinkingConfig(thinking_level=self._effort),
            max_output_tokens=self._max_tokens,
        )
        with _Call(
            self._tracer,
            operation=operation,
            provider=self.name,
            model=self.model,
            input={"system": system, "contents": user},
        ) as call:
            response = await self._client.aio.models.generate_content(
                model=self.model, contents=user, config=config
            )
            # Check why generation stopped before validating, as for Anthropic: a blocked or
            # truncated response is permanent, not a retryable schema error.
            feedback = response.prompt_feedback
            if feedback is not None and feedback.block_reason:
                raise LLMPermanentError(f"prompt blocked ({_name(feedback.block_reason)})")
            if not response.candidates:
                raise LLMTransientError("no candidates in response")
            candidate = response.candidates[0]
            reason = candidate.finish_reason
            if reason == genai_types.FinishReason.MAX_TOKENS:
                raise LLMPermanentError("output truncated at max_output_tokens")
            if reason not in (None, genai_types.FinishReason.STOP):
                raise LLMPermanentError(f"generation stopped ({_name(reason)})")
            parts = candidate.content.parts if candidate.content else None
            text = "".join(p.text for p in parts or [] if p.text and not p.thought)
            if not text:
                raise LLMTransientError("no structured output in response")
            parsed = schema.model_validate_json(text)  # ValidationError -> transient
            meta = response.usage_metadata
            usage = call.finish(
                output=parsed.model_dump(mode="json"),
                input_tokens=(meta.prompt_token_count or 0) if meta else 0,
                # Thinking tokens are billed as output.
                output_tokens=(
                    (meta.candidates_token_count or 0) + (meta.thoughts_token_count or 0)
                    if meta
                    else 0
                ),
                free_tier=True,
                tokens_estimated=meta is None,
            )
        return LLMResult[schema](output=parsed, usage=usage)


def _name(value: Any) -> str:
    return getattr(value, "name", None) or str(value)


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


# gemini-embedding-001 accepts up to 2,048 tokens. Its responses carry no token counts, so
# input is capped by characters (about 3 per token, conservative for English) instead of
# spending a countTokens request per text against free-tier limits. The Gemini Developer API
# does not support auto_truncate=False, so this cap is what prevents silent truncation.
GEMINI_EMBEDDING_MAX_CHARS = 6_000
GEMINI_EMBEDDING_TASK = "SEMANTIC_SIMILARITY"  # Phase 2 may move to RETRIEVAL_QUERY/DOCUMENT


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0:
        raise LLMPermanentError("zero embedding vector")
    return [x / norm for x in vector]


class GeminiEmbeddings:
    """gemini-embedding-001 at 1536 dimensions, normalized here: Google's docs say vectors
    below the native 3072 dimensions must be normalized by the caller."""

    name = "gemini"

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
        self._client = _gemini_client(api_key, timeout_seconds, http_client)

    async def embed(self, texts: list[str], *, operation: str) -> EmbeddingResult:
        if not texts:
            raise ValueError("texts must not be empty")
        longest = max(len(text) for text in texts)
        if longest > GEMINI_EMBEDDING_MAX_CHARS:
            raise LLMPermanentError(
                f"embedding input of {longest} characters exceeds {GEMINI_EMBEDDING_MAX_CHARS}"
            )
        config = genai_types.EmbedContentConfig(
            task_type=GEMINI_EMBEDDING_TASK, output_dimensionality=EMBEDDING_DIMENSIONS
        )
        with _Call(
            self._tracer,
            operation=operation,
            provider=self.name,
            model=self.model,
            input={"texts": len(texts)},  # embeddings inputs are not traced
        ) as call:
            response = await self._client.aio.models.embed_content(
                model=self.model, contents=texts, config=config
            )
            embeddings = response.embeddings or []
            if response.truncated or any(
                e.statistics and e.statistics.truncated for e in embeddings
            ):
                raise LLMPermanentError("embedding input was truncated")
            if len(embeddings) != len(texts) or any(
                len(e.values or []) != EMBEDDING_DIMENSIONS for e in embeddings
            ):
                raise LLMPermanentError(f"expected {len(texts)} vectors of {EMBEDDING_DIMENSIONS}")
            vectors = [_unit(e.values or []) for e in embeddings]
            counts = [e.statistics.token_count if e.statistics else None for e in embeddings]
            reported = all(count is not None for count in counts)
            usage = call.finish(
                output={"vectors": len(vectors), "dimensions": EMBEDDING_DIMENSIONS},
                input_tokens=(
                    int(sum(c for c in counts if c is not None))
                    if reported
                    else sum(len(t) for t in texts) // 4
                ),
                output_tokens=0,
                free_tier=True,
                tokens_estimated=not reported,
            )
        return EmbeddingResult(vectors=vectors, usage=usage)


# --- Factories -----------------------------------------------------------------------------------


def _secret(value: Any) -> str | None:
    return value.get_secret_value() if value is not None else None


def _gemini_key(settings: Settings, setting: str) -> str:
    """The Gemini key, refusing the free tier in production (Google may use its data)."""
    if settings.environment == "production":
        raise LLMConfigError(
            f"{setting}=gemini uses the Gemini free tier, which is refused when"
            " ENVIRONMENT=production: Google may use free-tier inputs and outputs"
        )
    if settings.gemini_api_key is None:
        raise LLMConfigError(f"{setting}=gemini requires GEMINI_API_KEY")
    return settings.gemini_api_key.get_secret_value()


def create_llm(settings: Settings, tracer: Tracer) -> LLMProvider:
    if settings.llm_provider == "gemini":
        return GeminiProvider(
            model=settings.gemini_llm_model,
            effort=settings.llm_effort,
            tracer=tracer,
            api_key=_gemini_key(settings, "LLM_PROVIDER"),
            timeout_seconds=settings.llm_timeout_seconds,
        )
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
    if settings.embedding_provider == "gemini":
        return GeminiEmbeddings(
            model=settings.gemini_embedding_model,
            tracer=tracer,
            api_key=_gemini_key(settings, "EMBEDDING_PROVIDER"),
            timeout_seconds=settings.llm_timeout_seconds,
        )
    if settings.openai_api_key is None:
        raise LLMConfigError("embeddings require OPENAI_API_KEY")
    return OpenAIEmbeddings(
        model=settings.embedding_model,
        tracer=tracer,
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.llm_timeout_seconds,
    )


# --- Recorded responses (fixtures) -------------------------------------------------------------
#
# Deterministic evals replay real, recorded LLM responses through the real code (SPEC §6). A
# response is keyed by what the model was asked (operation, output schema, prompts), not by the
# model name: changing a prompt or schema changes the key, so replay fails loudly until the
# fixtures are re-recorded, while switching models does not invalidate the questions.

RERECORD_HINT = "re-record fixtures: python -m evals.run --suite scoring --record"


class FixtureMissingError(LLMPermanentError):
    """No recorded response for this request: the prompt or schema changed."""


def fixture_key(*, operation: str, schema: type[BaseModel], system: str, user: str) -> str:
    request = {
        "operation": operation,
        "schema": schema.model_json_schema(),
        "system": system,
        "user": user,
    }
    canonical = json.dumps(request, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


class RecordingLLM:
    """Calls the wrapped provider (traced as usual) and saves each response to `directory`."""

    def __init__(self, inner: LLMProvider, directory: Path) -> None:
        self._inner = inner
        self._directory = directory
        self.name = inner.name
        self.model = inner.model

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        result = await self._inner.structured(
            system=system, user=user, schema=schema, operation=operation
        )
        key = fixture_key(operation=operation, schema=schema, system=system, user=user)
        record = {
            "key": key,
            "operation": operation,
            "schema": schema.__name__,
            "output": result.output.model_dump(mode="json"),
            "usage": result.usage.model_dump(mode="json"),
        }
        self._directory.mkdir(parents=True, exist_ok=True)
        (self._directory / f"{key}.json").write_text(
            json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        )
        return result


class ReplayLLM:
    """Answers from recorded responses only; never touches the network.

    Usage (tokens, latency, cost) is the recorded one, so reports built from a replay match
    the live run they were recorded from.
    """

    name = "replay"

    def __init__(self, directory: Path, model: str = "replay") -> None:
        self._directory = directory
        self.model = model
        self.calls = 0

    async def structured[T: BaseModel](
        self, *, system: str, user: str, schema: type[T], operation: str
    ) -> LLMResult[T]:
        key = fixture_key(operation=operation, schema=schema, system=system, user=user)
        path = self._directory / f"{key}.json"
        if not path.exists():
            raise FixtureMissingError(
                f"no recorded response for {operation} (key {key}): the prompt or schema "
                f"changed; {RERECORD_HINT}"
            )
        self.calls += 1
        record = json.loads(path.read_text())
        return LLMResult[schema](
            output=schema.model_validate(record["output"]),
            usage=Usage.model_validate(record["usage"]),
        )
