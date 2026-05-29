# api.py — OpenRouter LLM Client and DecisionClient Protocol
#
# This module defines the shared LLM client substrate for the entire factory.
# All text completions and structured LLM reasoning route through here.
#
# Use cases:
# 1. Calling heterogeneous frontier models in decision councils.
# 2. Driving cheap agentic code-gen/Gap Miner tasks with google/gemini-3.5-flash.
# 3. Running tests using FileClient transcript replay without network dependency.
# 4. Rate-limiting and retrying completions automatically.

from __future__ import annotations

import json
import logging
import os
import random
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol, TypedDict

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
)
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionUserMessageParam,
)
from openai.types.chat.completion_create_params import ResponseFormat

from factory.artifacts import FactoryError
from factory.budget import BudgetTokenUsageMissing
from factory.llm_client.limiter import PAID_TIER, TokenBucket, get_process_token_bucket
from factory.llm_client.pricing import (
    ModelPricing,
    calculate_model_cost,
    load_pricing_document,
    require_model_pricing,
)
from factory.llm_client.pricing import (
    load_pricing_table as _load_pricing_table,
)

logger = logging.getLogger("factory.llm_client.api")
DEFAULT_HTTP_REFERER = "https://github.com/jungdaesuh/computional_physicist_agent_factory"
DEFAULT_OPENROUTER_TITLE = "ai-co-computational-physicist"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# --------------------------------------------------------------------------
# Outbound-call configuration (timeout + retry/backoff knobs)
#
# Infrastructure config — externalized so deployment tunes robustness without a
# code change. Every value has a typed env override; defaults are conservative
# and production-safe. The per-call wall-clock ceiling defaults to the council's
# ``ModelSpec.timeout_s`` default so a hung provider connection can no longer
# block for the openai SDK's ~600s default.
# --------------------------------------------------------------------------

DEFAULT_REQUEST_TIMEOUT_S: Final[float] = 60.0
DEFAULT_MAX_ATTEMPTS: Final[int] = 5
DEFAULT_BACKOFF_BASE_S: Final[float] = 1.0
DEFAULT_BACKOFF_MAX_S: Final[float] = 30.0

ENV_REQUEST_TIMEOUT_S: Final[str] = "OPENROUTER_TIMEOUT_S"
ENV_MAX_ATTEMPTS: Final[str] = "OPENROUTER_MAX_ATTEMPTS"
ENV_BACKOFF_BASE_S: Final[str] = "OPENROUTER_BACKOFF_BASE_S"
ENV_BACKOFF_MAX_S: Final[str] = "OPENROUTER_BACKOFF_MAX_S"


def _env_float(name: str, default: float, *, minimum: float) -> float:
    """Read a positive float env override, falling back to ``default``.

    The value is an infrastructure knob, so a malformed setting is a loud
    configuration fault rather than a silent default.
    """
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise LLMClientError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise LLMClientError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_int(name: str, default: int, *, minimum: int) -> int:
    """Read a bounded int env override, falling back to ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise LLMClientError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise LLMClientError(f"{name} must be >= {minimum}, got {value}")
    return value


@dataclass(frozen=True)
class OpenRouterRetryConfig:
    """Immutable retry/backoff policy for OpenRouter calls.

    Capped exponential backoff with full jitter is applied between attempts;
    ``Retry-After`` from a 429 response overrides the computed delay when the
    server advertises one. Only transient failures consume attempts — permanent
    4xx (400/401/403/404) fail fast on the first attempt.
    """

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay_s: float = DEFAULT_BACKOFF_BASE_S
    max_delay_s: float = DEFAULT_BACKOFF_MAX_S

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise LLMClientError("max_attempts must be >= 1")
        if self.base_delay_s < 0.0:
            raise LLMClientError("base_delay_s must be >= 0")
        if self.max_delay_s < self.base_delay_s:
            raise LLMClientError("max_delay_s must be >= base_delay_s")

    @classmethod
    def from_env(cls) -> OpenRouterRetryConfig:
        """Build the policy from typed env overrides (see ``ENV_*`` names)."""
        return cls(
            max_attempts=_env_int(ENV_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS, minimum=1),
            base_delay_s=_env_float(ENV_BACKOFF_BASE_S, DEFAULT_BACKOFF_BASE_S, minimum=0.0),
            max_delay_s=_env_float(ENV_BACKOFF_MAX_S, DEFAULT_BACKOFF_MAX_S, minimum=0.0),
        )

    def backoff_delay(self, attempt: int, *, rng: random.Random) -> float:
        """Full-jitter capped exponential backoff for a zero-based ``attempt``.

        Returns a uniform sample in ``[0, min(max_delay_s, base * 2**attempt)]``
        so concurrent callers do not retry in lockstep (thundering herd).
        """
        ceiling = min(self.max_delay_s, self.base_delay_s * (2.0**attempt))
        if ceiling <= 0.0:
            return 0.0
        return rng.uniform(0.0, ceiling)


def resolve_request_timeout_s(timeout_s: float | None) -> float:
    """Resolve the per-call wall-clock ceiling: explicit value, env, or default."""
    if timeout_s is not None:
        if timeout_s <= 0.0:
            raise LLMClientError(f"timeout_s must be > 0, got {timeout_s}")
        return timeout_s
    return _env_float(ENV_REQUEST_TIMEOUT_S, DEFAULT_REQUEST_TIMEOUT_S, minimum=0.0)


def _parse_retry_after_seconds(value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header value into seconds.

    Supports the delta-seconds form (e.g. ``"7"``). An HTTP-date form or any
    unparseable value yields ``None`` so the caller falls back to jittered
    backoff. Negative values are clamped to ``0``.
    """
    if value is None:
        return None
    stripped = value.strip()
    if stripped == "":
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        return None
    return max(0.0, seconds)


def _retry_after_from_exception(exc: APIStatusError) -> float | None:
    """Extract a ``Retry-After`` delay (seconds) from a typed status error."""
    response = exc.response
    if response is None:
        return None
    return _parse_retry_after_seconds(response.headers.get("retry-after"))


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class LLMClientError(FactoryError):
    """Base exception for LLM client failures."""

    pass


class TransientAPIError(LLMClientError):
    """Base for API errors that are temporary and should be retried."""

    pass


class OpenRouterAuthError(LLMClientError):
    """Raised when authentication fails (credentials invalid). Do not retry."""

    pass


class OpenRouterRateLimitError(TransientAPIError):
    """Raised when rate limits are exceeded."""

    pass


class OpenRouterConnectError(TransientAPIError):
    """Raised when network connection fails."""

    pass


class OpenRouterModelUnavailable(LLMClientError):
    """Raised when OpenRouter reports that a requested model is unavailable."""

    pass


class OpenRouterError(LLMClientError):
    """Raised for non-retryable OpenRouter request failures."""

    pass


@dataclass(frozen=True)
class _RetryDecision:
    """Outcome of classifying a transient SDK failure.

    Attributes:
        terminal: The typed exception to raise once attempts are exhausted.
        retry_after_s: Server-advertised backoff (seconds) to honor before the
            next attempt, or ``None`` to use jittered exponential backoff.
    """

    terminal: LLMClientError
    retry_after_s: float | None


# --------------------------------------------------------------------------
# Protocol and Response Dataclass
# --------------------------------------------------------------------------


class TranscriptEntry(TypedDict):
    text: str
    model_id_actual: str
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class OpenRouterResponse:
    """Standardized response containing text, usage metadata, and calculated cost."""

    text: str
    model_id_actual: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    # The provider's completion stop reason ("stop" = finished, "length" = cut off at
    # max_tokens, ...). None means "not reported / replayed" and is treated as complete.
    # Consumers that must not ship a truncated body (e.g. the RAG writer) guard on it.
    finish_reason: str | None = None

    def to_transcript_entry(self) -> TranscriptEntry:
        """Serialize to the ``FileClient`` replay shape (cost is recomputed on replay).

        Enables a record→replay workflow: capture live responses once, persist
        them with :func:`record_transcript`, then exercise the OpenRouter
        contract offline in tests/CI without further spend.
        """
        return {
            "text": self.text,
            "model_id_actual": self.model_id_actual,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


OpenRouterMessage = Mapping[str, str]
OpenRouterResponseFormat = ResponseFormat


class DecisionClient(Protocol):
    """Protocol for LLM interactions in the factory.

    Synchronous completion client.
    """

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        """Invoke a completions request.

        Args:
            messages: List of message dicts (role, content).
            model: Model name.
            max_tokens: Completion length cap.
            response_format: Optional response format (e.g. JSON mode).
        """
        ...


# --------------------------------------------------------------------------
# Pricing Loader Helper
# --------------------------------------------------------------------------


def _to_chat_messages(messages: Sequence[OpenRouterMessage]) -> list[ChatCompletionMessageParam]:
    """Convert the factory message shape into the OpenAI SDK's typed message union."""
    converted: list[ChatCompletionMessageParam] = []
    for message in messages:
        role = message["role"]
        content = message["content"]
        if role == "system":
            system_message: ChatCompletionSystemMessageParam = {
                "role": "system",
                "content": content,
            }
            converted.append(system_message)
        elif role == "assistant":
            assistant_message: ChatCompletionAssistantMessageParam = {
                "role": "assistant",
                "content": content,
            }
            converted.append(assistant_message)
        elif role == "user":
            user_message: ChatCompletionUserMessageParam = {
                "role": "user",
                "content": content,
            }
            converted.append(user_message)
        else:
            raise ValueError(f"Unsupported OpenRouter message role: {role}")
    return converted


def load_pricing_table() -> dict[str, dict[str, float]]:
    """Load the strict OpenRouter pricing table without default fallbacks."""
    logger.info("load_pricing_table() called")
    return _load_pricing_table()


# --------------------------------------------------------------------------
# Concrete clients
# --------------------------------------------------------------------------


class OpenRouterClient:
    """Concrete DecisionClient backed by the openai SDK and OpenRouter base URL."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        http_referer: str = DEFAULT_HTTP_REFERER,
        app_title: str = DEFAULT_OPENROUTER_TITLE,
        timeout_s: float | None = None,
        retry_config: OpenRouterRetryConfig | None = None,
    ) -> None:
        """Initializes the OpenRouter client.

        Args:
            api_key: The OpenRouter API key. If not provided, reads from OPENROUTER_API_KEY env.
            http_referer: Site URL used for OpenRouter ranking attribution.
            app_title: Site title used for OpenRouter ranking attribution.
            timeout_s: Per-request wall-clock ceiling in seconds. Defaults to the
                ``OPENROUTER_TIMEOUT_S`` env value, else ``DEFAULT_REQUEST_TIMEOUT_S``.
                The council threads its ``ModelSpec.timeout_s`` here so the
                configured per-model ceiling is enforced on every outbound call.
            retry_config: Retry/backoff policy. Defaults to ``OpenRouterRetryConfig.from_env()``.
        """
        logger.info("OpenRouterClient.__init__")
        resolved_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not resolved_key:
            # We don't raise immediately to allow mock mode setup, but will raise during invoke
            logger.warning("OPENROUTER_API_KEY is not set.")

        self._api_key = resolved_key
        self._headers = {
            "HTTP-Referer": http_referer,
            "X-OpenRouter-Title": app_title,
        }
        self._timeout_s = resolve_request_timeout_s(timeout_s)
        self._retry_config = (
            retry_config if retry_config is not None else OpenRouterRetryConfig.from_env()
        )
        self._rng = random.Random()
        # A single OpenAI client (and its pooled httpx transport) is reused across
        # every invoke: connection pooling avoids a new TCP/TLS handshake per call.
        self._client: OpenAI | None = None
        self._pricing: dict[str, ModelPricing] = load_pricing_document().models

    @property
    def timeout_s(self) -> float:
        """The resolved per-request wall-clock ceiling in seconds."""
        return self._timeout_s

    @property
    def retry_config(self) -> OpenRouterRetryConfig:
        """The resolved retry/backoff policy."""
        return self._retry_config

    def _get_client(self) -> OpenAI:
        """Retrieves or instantiates the single pooled inner OpenAI client.

        The SDK's own retry layer is disabled (``max_retries=0``) so this
        module's explicit jittered/``Retry-After``-aware loop is the single
        source of truth for retry behaviour; the SDK timeout is the per-call
        wall-clock ceiling.
        """
        if not self._api_key:
            raise OpenRouterAuthError(
                "OPENROUTER_API_KEY is missing. Set the environment variable."
            )
        if self._client is None:
            self._client = OpenAI(
                base_url=OPENROUTER_BASE_URL,
                api_key=self._api_key,
                timeout=httpx.Timeout(self._timeout_s),
                max_retries=0,
                default_headers=self._headers,
            )
        return self._client

    def calculate_cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        """Calculates cost of a completion run.

        Args:
            model: Model requested.
            input_tokens: Prompts token count.
            output_tokens: Completions token count.
        """
        logger.info(
            "calculate_cost(model=%s, input_tokens=%d, output_tokens=%d)",
            model,
            input_tokens,
            output_tokens,
        )
        return calculate_model_cost(model, input_tokens, output_tokens, self._pricing)

    def _create_completion(
        self,
        client: OpenAI,
        *,
        chat_messages: list[ChatCompletionMessageParam],
        model: str,
        max_tokens: int,
        response_format: OpenRouterResponseFormat | None,
    ) -> OpenRouterResponse:
        """Issue a single completion call and cost it.

        The per-request ``timeout`` is passed explicitly (the SDK also enforces
        it at the client level): a hung connection is aborted at the configured
        ceiling instead of the SDK's ~600s default. Attribution headers live on
        the pooled client (``default_headers``), so they are not re-sent here.
        """
        if response_format is None:
            response = client.chat.completions.create(
                model=model,
                messages=chat_messages,
                max_completion_tokens=max_tokens,
                timeout=self._timeout_s,
            )
        else:
            response = client.chat.completions.create(
                model=model,
                messages=chat_messages,
                max_completion_tokens=max_tokens,
                response_format=response_format,
                timeout=self._timeout_s,
            )

        if (
            response.usage is None
            or response.usage.prompt_tokens is None
            or response.usage.completion_tokens is None
        ):
            raise BudgetTokenUsageMissing(
                module="llm_client",
                model_id=model,
                description="usage block absent",
            )

        input_tokens = response.usage.prompt_tokens
        output_tokens = response.usage.completion_tokens
        cost = self.calculate_cost(model, input_tokens, output_tokens)

        logger.info(
            "GENAI CALL OUTPUT: model=%s, input_tokens=%d, output_tokens=%d, cost=%f",
            model,
            input_tokens,
            output_tokens,
            cost,
        )

        content = response.choices[0].message.content or ""
        return OpenRouterResponse(
            text=content,
            model_id_actual=response.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            finish_reason=response.choices[0].finish_reason,
        )

    def _classify_failure(self, model: str, exc: APIError) -> _RetryDecision:
        """Map an SDK ``APIError`` to a typed outcome: retry or fail loud.

        Permanent failures (auth 401, permission 403, bad-request 400, unknown
        model 404) are raised immediately as the matching typed exception and are
        never retried. Transient failures (timeout, connection drop, 429, 5xx)
        return a :class:`_RetryDecision` carrying the typed terminal exception to
        raise once attempts are exhausted, plus any server-advertised
        ``Retry-After`` delay.
        """
        # APITimeoutError is a subclass of APIConnectionError; check it first so a
        # timeout is logged distinctly. Both are transient -> OpenRouterConnectError
        # (the council maps OpenRouterConnectError -> ModelTimeout).
        if isinstance(exc, APITimeoutError):
            logger.warning("Request to %s timed out after %.1fs: %s", model, self._timeout_s, exc)
            return _RetryDecision(
                terminal=OpenRouterConnectError(f"Request to {model} timed out: {exc}"),
                retry_after_s=None,
            )
        if isinstance(exc, AuthenticationError):
            logger.error("Auth error on OpenRouter call (refusing retry): %s", exc)
            raise OpenRouterAuthError(f"Authentication failed: {exc}") from exc
        if isinstance(exc, PermissionDeniedError):
            logger.error("Permission denied on OpenRouter call (refusing retry): %s", exc)
            raise OpenRouterError(f"Permission denied for {model}: {exc}") from exc
        if isinstance(exc, NotFoundError):
            raise OpenRouterModelUnavailable(f"Model unavailable: {model}") from exc
        if isinstance(exc, BadRequestError):
            if "model" in str(exc).lower():
                raise OpenRouterModelUnavailable(f"Model unavailable: {model}") from exc
            raise OpenRouterError(f"Bad OpenRouter request: {exc}") from exc
        if isinstance(exc, RateLimitError):
            retry_after = _retry_after_from_exception(exc)
            logger.warning("Rate limited by %s (retry_after=%s): %s", model, retry_after, exc)
            return _RetryDecision(
                terminal=OpenRouterRateLimitError(f"Rate limit exceeded: {exc}"),
                retry_after_s=retry_after,
            )
        if isinstance(exc, APIConnectionError):
            logger.warning("Connection error calling %s: %s", model, exc)
            return _RetryDecision(
                terminal=OpenRouterConnectError(f"Connection failed: {exc}"),
                retry_after_s=None,
            )
        if isinstance(exc, APIStatusError):
            if exc.status_code >= 500:
                logger.warning("Server error %d from %s: %s", exc.status_code, model, exc)
                return _RetryDecision(
                    terminal=TransientAPIError(f"Transient server error: {exc}"),
                    retry_after_s=_retry_after_from_exception(exc),
                )
            # Any other 4xx is a permanent client error: do not retry.
            raise OpenRouterError(f"OpenRouter request to {model} failed: {exc}") from exc
        # A bare APIError without an HTTP status (e.g. malformed response): retry.
        logger.warning("API error calling %s: %s", model, exc)
        return _RetryDecision(
            terminal=TransientAPIError(f"Transient API error: {exc}"),
            retry_after_s=None,
        )

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        """Performs a synchronous completion with timeout + jittered retries.

        Each attempt enforces the resolved per-call ``timeout_s``. Only transient
        failures (timeout, connection drop, 429, 5xx) are retried, with capped
        exponential backoff plus full jitter; a 429 ``Retry-After`` overrides the
        computed delay. Permanent 4xx (400/401/403/404) fail fast.

        Args:
            messages: Message history payload.
            model: requested model ID.
            max_tokens: output limit.
            response_format: optional structure spec.
        """
        logger.info(
            "invoke(model=%s, max_tokens=%d, response_format=%s)",
            model,
            max_tokens,
            response_format,
        )
        logger.info("GENAI CALL INPUT: model=%s, messages_count=%d", model, len(messages))

        client = self._get_client()
        chat_messages = _to_chat_messages(messages)
        config = self._retry_config
        last_terminal: LLMClientError | None = None

        for attempt in range(config.max_attempts):
            try:
                return self._create_completion(
                    client,
                    chat_messages=chat_messages,
                    model=model,
                    max_tokens=max_tokens,
                    response_format=response_format,
                )
            except APIError as exc:
                # Permanent failures re-raise inside _classify_failure; transient
                # ones return the typed terminal error to raise once exhausted.
                decision = self._classify_failure(model, exc)
                last_terminal = decision.terminal
                if attempt == config.max_attempts - 1:
                    raise decision.terminal from exc
                delay = decision.retry_after_s
                if delay is None:
                    delay = config.backoff_delay(attempt, rng=self._rng)
                logger.info(
                    "Retrying %s in %.2fs (attempt %d/%d)",
                    model,
                    delay,
                    attempt + 1,
                    config.max_attempts,
                )
                time.sleep(delay)

        # max_attempts >= 1 guarantees the loop raised or returned; this preserves
        # a typed terminal error for the type checker and any unforeseen exit.
        raise last_terminal or TransientAPIError("Retries exhausted without a successful response")


class RateLimitedDecisionClient:
    """Wraps a DecisionClient with the process-wide token-bucket limiter."""

    def __init__(
        self,
        inner: DecisionClient,
        rps: float = PAID_TIER.rps,
        *,
        capacity: float | None = None,
        token_bucket: TokenBucket | None = None,
    ) -> None:
        """Initializes the rate limited client wrapper.

        Args:
            inner: The DecisionClient to wrap. Defaults to the Paid-tier rate
                (SSOT in ``limiter.PAID_TIER``) rather than a duplicated literal.
            rps: Allowed requests per second.
            capacity: Optional shared bucket capacity.
            token_bucket: Explicit bucket for tests or custom process coordination.
        """
        logger.info("RateLimitedDecisionClient.__init__(rps=%f)", rps)
        self._inner = inner
        self._token_bucket = token_bucket or get_process_token_bucket(rps=rps, capacity=capacity)

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        """Invokes inner client under rate limits."""
        logger.info("RateLimitedDecisionClient.invoke")
        self._token_bucket.acquire()
        return self._inner.invoke(
            messages, model=model, max_tokens=max_tokens, response_format=response_format
        )


class FileClient:
    """Mock client that replays text and metadata from a transcript file for tests."""

    def __init__(self, transcript_path: Path) -> None:
        """Initializes the FileClient.

        Args:
            transcript_path: Path to the transcript file.
        """
        logger.info("FileClient.__init__(path=%s)", transcript_path)
        self._path = transcript_path
        self._transcript: list[TranscriptEntry] = []
        self._index = 0
        self._pricing: dict[str, ModelPricing] = load_pricing_document().models
        self.load_transcript()

    def load_transcript(self) -> None:
        """Loads transcript logs from the file."""
        if not self._path.exists():
            raise LLMClientError(f"Transcript file is missing: {self._path}")
        loaded = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            raise LLMClientError(f"Transcript must be a JSON list: {self._path}")
        self._transcript = [_parse_transcript_entry(self._path, item) for item in loaded]

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        """Invokes a replayed mock completion."""
        del messages, max_tokens, response_format
        logger.info("FileClient.invoke")
        if self._index >= len(self._transcript):
            raise LLMClientError(f"Transcript exhausted: {self._path}")

        mock_data = self._transcript[self._index]
        self._index += 1

        text = mock_data["text"]
        input_tokens = mock_data["input_tokens"]
        output_tokens = mock_data["output_tokens"]

        model_pricing = require_model_pricing(model, self._pricing)
        cost = (
            input_tokens * model_pricing.input_per_1m_tokens_usd / 1_000_000.0
            + output_tokens * model_pricing.output_per_1m_tokens_usd / 1_000_000.0
        )

        return OpenRouterResponse(
            text=text,
            model_id_actual=mock_data["model_id_actual"],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )


def record_transcript(path: Path, responses: Sequence[OpenRouterResponse]) -> None:
    """Persist responses as a ``FileClient`` transcript for offline replay.

    The record half of the record/replay contract: capture real
    :class:`OpenRouterResponse` objects (e.g. from a one-off live capture or a
    higher fidelity integration harness) and write them so :class:`FileClient`
    can deterministically replay the OpenRouter contract in tests/CI without
    spending. Replay recomputes cost from the strict pricing table, so only the
    text and token usage are persisted.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [response.to_transcript_entry() for response in responses]
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def _parse_transcript_entry(path: Path, item: object) -> TranscriptEntry:
    if not isinstance(item, dict):
        raise LLMClientError(f"Transcript entry must be an object: {path}")

    text = item.get("text")
    model_id_actual = item.get("model_id_actual")
    input_tokens = item.get("input_tokens")
    output_tokens = item.get("output_tokens")
    if (
        not isinstance(text, str)
        or not isinstance(model_id_actual, str)
        or not isinstance(input_tokens, int)
        or not isinstance(output_tokens, int)
        or isinstance(input_tokens, bool)
        or isinstance(output_tokens, bool)
    ):
        raise LLMClientError(f"Transcript entry has invalid fields: {path}")
    return {
        "text": text,
        "model_id_actual": model_id_actual,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
