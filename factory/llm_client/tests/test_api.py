# test_api.py — Unit tests for the llm_client API
#
# Verifies configuration handling, error raising, and client constructors.

import json
import random
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
)

from factory.budget import BudgetTokenUsageMissing
from factory.llm_client import (
    FileClient,
    OpenRouterAuthError,
    OpenRouterClient,
    OpenRouterConnectError,
    OpenRouterError,
    OpenRouterMessage,
    OpenRouterModelUnavailable,
    OpenRouterRateLimitError,
    OpenRouterResponse,
    OpenRouterResponseFormat,
    OpenRouterRetryConfig,
    RateLimitedDecisionClient,
    get_process_token_bucket,
    record_transcript,
)
from factory.llm_client import api as llm_api


def test_missing_api_key_raises_auth_error() -> None:
    """Verifies that invoking OpenRouterClient without an API key raises OpenRouterAuthError."""
    import os

    orig_key = os.environ.get("OPENROUTER_API_KEY")
    if "OPENROUTER_API_KEY" in os.environ:
        del os.environ["OPENROUTER_API_KEY"]

    try:
        # Instantiating now with no key in env
        client = OpenRouterClient(api_key=None)
        with pytest.raises(OpenRouterAuthError):
            client.invoke([{"role": "user", "content": "Hi"}], model="google/gemini-3.5-flash")
    finally:
        if orig_key is not None:
            os.environ["OPENROUTER_API_KEY"] = orig_key


def test_missing_pricing_entry_raises_budget_usage_error() -> None:
    """Unknown model IDs cannot silently inherit another model's price."""
    client = OpenRouterClient(api_key="test")

    with pytest.raises(BudgetTokenUsageMissing) as exc_info:
        client.calculate_cost("missing/model", input_tokens=1, output_tokens=1)

    assert exc_info.value.module == "llm_client"
    assert exc_info.value.model_id == "missing/model"
    assert exc_info.value.description == "pricing entry missing"


def test_missing_response_usage_raises_budget_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenRouter 200 responses without token usage cannot be costed."""

    class _Message:
        content = "ok"

    class _Choice:
        message = _Message()
        finish_reason = "stop"  # the real SDK Choice always reports a stop reason

    class _Response:
        usage = None
        choices = [_Choice()]
        model = "google/gemini-3.5-flash"

    class _Completions:
        def create(self, **kwargs: object) -> _Response:
            assert kwargs["model"] == "google/gemini-3.5-flash"
            assert kwargs["max_completion_tokens"] == 4096
            assert "max_tokens" not in kwargs
            assert "temperature" not in kwargs
            return _Response()

    class _Chat:
        completions = _Completions()

    class _SDK:
        chat = _Chat()

    client = OpenRouterClient(api_key="test")
    monkeypatch.setattr(client, "_get_client", lambda: _SDK())

    with pytest.raises(BudgetTokenUsageMissing) as exc_info:
        client.invoke(
            [{"role": "user", "content": "hello"}],
            model="google/gemini-3.5-flash",
        )

    assert exc_info.value.module == "llm_client"
    assert exc_info.value.model_id == "google/gemini-3.5-flash"
    assert exc_info.value.description == "usage block absent"


def test_bad_request_model_error_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenRouter invalid-model 400s are model configuration failures, not transient API errors."""

    class _Completions:
        calls = 0

        def create(self, **kwargs: object) -> object:
            del kwargs
            self.calls += 1
            request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
            response = httpx.Response(400, request=request)
            raise BadRequestError(
                "openai/missing-model is not a valid model ID",
                response=response,
                body=None,
            )

    class _Chat:
        completions = _Completions()

    class _SDK:
        chat = _Chat()

    client = OpenRouterClient(api_key="test")
    monkeypatch.setattr(client, "_get_client", lambda: _SDK())

    with pytest.raises(OpenRouterModelUnavailable):
        client.invoke(
            [{"role": "user", "content": "hello"}],
            model="openai/missing-model",
        )

    # A permanent 4xx fails fast: exactly one attempt, no retries.
    assert _SDK.chat.completions.calls == 1


def test_rate_limited_clients_share_process_token_bucket() -> None:
    """Separate wrappers with the same rate/capacity consume the same process bucket."""

    class _Inner:
        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            del messages, model, max_tokens, response_format
            return OpenRouterResponse(
                text="ok",
                model_id_actual="test/model",
                input_tokens=1,
                output_tokens=1,
                cost_usd=0.0,
            )

    rps = 0.01
    capacity = 2.0
    first = RateLimitedDecisionClient(_Inner(), rps=rps, capacity=capacity)
    second = RateLimitedDecisionClient(_Inner(), rps=rps, capacity=capacity)

    first.invoke([], model="test/model")
    second.invoke([], model="test/model")

    shared_bucket = get_process_token_bucket(rps=rps, capacity=capacity)
    assert not shared_bucket.try_acquire()


def _http_response(status_code: int, headers: dict[str, str] | None = None) -> httpx.Response:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return httpx.Response(status_code, headers=headers or {}, request=request)


class _Usage:
    def __init__(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


class _Message:
    def __init__(self, content: str) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str, finish_reason: str = "stop") -> None:
        self.message = _Message(content)
        # The real OpenAI SDK Choice always carries a finish_reason ("stop"/"length"/...).
        self.finish_reason = finish_reason


class _Completion:
    def __init__(self, model: str) -> None:
        self.usage = _Usage(11, 7)
        self.choices = [_Choice("ok")]
        self.model = model


class _ScriptedCompletions:
    """A fake chat.completions whose create() replays a scripted outcome list.

    Each entry is either an Exception (raised) or None (a successful completion).
    Every received kwargs payload is recorded so tests can assert that an
    explicit per-request ``timeout`` was threaded into the SDK call.
    """

    def __init__(self, outcomes: Sequence[Exception | None]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> _Completion:
        self.calls.append(kwargs)
        if not self._outcomes:
            raise AssertionError("create() called more times than scripted")
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        model = kwargs["model"]
        assert isinstance(model, str)
        return _Completion(model)


class _ScriptedChat:
    def __init__(self, completions: _ScriptedCompletions) -> None:
        self.completions = completions


class _ScriptedSDK:
    def __init__(self, outcomes: Sequence[Exception | None]) -> None:
        self.chat = _ScriptedChat(_ScriptedCompletions(outcomes))


def _instant_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace time.sleep in the api module with a recorder (no real waiting)."""
    slept: list[float] = []
    monkeypatch.setattr("factory.llm_client.api.time.sleep", lambda s: slept.append(s))
    return slept


def test_invoke_passes_per_request_timeout_to_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A per-call timeout is threaded into the SDK create() call (it previously was not)."""
    sdk = _ScriptedSDK([None])
    client = OpenRouterClient(api_key="test", timeout_s=12.5)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert sdk.chat.completions.calls[0]["timeout"] == 12.5
    assert client.timeout_s == 12.5


def test_sdk_client_built_with_timeout_and_retries_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pooled OpenAI client is built with our timeout and max_retries=0 (SDK retry off)."""
    captured: dict[str, object] = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            self.chat = _ScriptedChat(_ScriptedCompletions([None]))

    monkeypatch.setattr(llm_api, "OpenAI", _FakeOpenAI)
    client = OpenRouterClient(api_key="test", timeout_s=42.0)
    client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert captured["max_retries"] == 0
    assert captured["base_url"] == llm_api.OPENROUTER_BASE_URL
    timeout = captured["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    # The configured wall-clock ceiling is enforced on the SDK client.
    assert timeout.read == 42.0


def test_client_and_session_reused_across_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single OpenAI client (pooled httpx session) is reused across invocations."""
    construction_count = 0

    class _FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            nonlocal construction_count
            construction_count += 1
            del kwargs
            self.chat = _ScriptedChat(_ScriptedCompletions([None, None, None]))

    monkeypatch.setattr(llm_api, "OpenAI", _FakeOpenAI)
    client = OpenRouterClient(api_key="test")

    for _ in range(3):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert construction_count == 1


def test_timeout_maps_to_connect_error_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    """An SDK APITimeoutError surfaces as OpenRouterConnectError (council -> ModelTimeout)."""
    slept = _instant_sleep(monkeypatch)
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    timeout_exc = APITimeoutError(request=request)
    # Time out on every attempt so the typed terminal error is raised.
    sdk = _ScriptedSDK([timeout_exc, timeout_exc])
    config = OpenRouterRetryConfig(max_attempts=2, base_delay_s=0.5, max_delay_s=1.0)
    client = OpenRouterClient(api_key="test", timeout_s=5.0, retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    with pytest.raises(OpenRouterConnectError):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert len(sdk.chat.completions.calls) == 2  # retried once
    assert len(slept) == 1  # one backoff between the two attempts


def test_connection_error_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transient connection error is retried; a later success returns normally."""
    _instant_sleep(monkeypatch)
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    conn_exc = APIConnectionError(request=request)
    sdk = _ScriptedSDK([conn_exc, None])
    config = OpenRouterRetryConfig(max_attempts=3, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    response = client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert response.text == "ok"
    assert len(sdk.chat.completions.calls) == 2


def test_rate_limit_honors_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 with Retry-After sleeps exactly that many seconds, overriding jitter."""
    slept = _instant_sleep(monkeypatch)
    rate_exc = RateLimitError(
        "slow down",
        response=_http_response(429, {"Retry-After": "7"}),
        body=None,
    )
    sdk = _ScriptedSDK([rate_exc, None])
    config = OpenRouterRetryConfig(max_attempts=3, base_delay_s=1.0, max_delay_s=30.0)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert slept == [7.0]


def test_rate_limit_exhausts_to_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Persistent 429s raise the typed OpenRouterRateLimitError after max_attempts."""
    _instant_sleep(monkeypatch)
    rate_exc = RateLimitError("slow down", response=_http_response(429), body=None)
    sdk = _ScriptedSDK([rate_exc, rate_exc])
    config = OpenRouterRetryConfig(max_attempts=2, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    with pytest.raises(OpenRouterRateLimitError):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")


def test_backoff_uses_full_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backoff delay is a random sample in [0, ceiling]; the RNG is consulted."""
    slept = _instant_sleep(monkeypatch)
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    conn_exc = APIConnectionError(request=request)
    sdk = _ScriptedSDK([conn_exc, conn_exc, None])
    config = OpenRouterRetryConfig(max_attempts=3, base_delay_s=2.0, max_delay_s=100.0)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)
    # Force the jitter sample to the top of each window so we can assert the cap.
    monkeypatch.setattr(client._rng, "uniform", lambda _low, high: high)

    client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    # attempt 0 ceiling = base*2**0 = 2.0; attempt 1 ceiling = base*2**1 = 4.0.
    assert slept == [2.0, 4.0]


def test_backoff_delay_respects_max_delay_cap() -> None:
    """The exponential term is capped by max_delay_s regardless of attempt index."""
    config = OpenRouterRetryConfig(max_attempts=10, base_delay_s=1.0, max_delay_s=5.0)
    rng = random.Random(0)
    for attempt in range(10):
        delay = config.backoff_delay(attempt, rng=rng)
        assert 0.0 <= delay <= 5.0


def test_permanent_auth_error_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 401 fails fast as OpenRouterAuthError without consuming retries."""
    slept = _instant_sleep(monkeypatch)
    auth_exc = AuthenticationError(
        "bad key", response=_http_response(401), body=None
    )
    sdk = _ScriptedSDK([auth_exc, None])
    config = OpenRouterRetryConfig(max_attempts=5, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    with pytest.raises(OpenRouterAuthError):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert len(sdk.chat.completions.calls) == 1
    assert slept == []


def test_permanent_permission_error_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 403 fails fast as OpenRouterError without retrying."""
    _instant_sleep(monkeypatch)
    perm_exc = PermissionDeniedError(
        "forbidden", response=_http_response(403), body=None
    )
    sdk = _ScriptedSDK([perm_exc, None])
    config = OpenRouterRetryConfig(max_attempts=5, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    with pytest.raises(OpenRouterError):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert len(sdk.chat.completions.calls) == 1


def test_server_error_5xx_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 5xx is transient and retried; a later success returns normally."""
    _instant_sleep(monkeypatch)
    server_exc = InternalServerError("boom", response=_http_response(503), body=None)
    sdk = _ScriptedSDK([server_exc, None])
    config = OpenRouterRetryConfig(max_attempts=3, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)
    monkeypatch.setattr(client, "_get_client", lambda: sdk)

    response = client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert response.text == "ok"
    assert len(sdk.chat.completions.calls) == 2


def test_usage_integrity_fault_is_loud_and_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 200 with no usage block is a loud integrity fault, never retried as transient."""
    slept = _instant_sleep(monkeypatch)
    config = OpenRouterRetryConfig(max_attempts=5, base_delay_s=0.1, max_delay_s=0.2)
    client = OpenRouterClient(api_key="test", retry_config=config)

    class _NoUsageCompletion:
        usage = None
        choices = [_Choice("ok")]
        model = "google/gemini-3.5-flash"

    class _NoUsageCompletions:
        def __init__(self) -> None:
            self.calls = 0

        def create(self, **kwargs: object) -> _NoUsageCompletion:
            del kwargs
            self.calls += 1
            return _NoUsageCompletion()

    no_usage = _NoUsageCompletions()

    class _NoUsageChat:
        completions = no_usage

    class _NoUsageSDK:
        chat = _NoUsageChat()

    monkeypatch.setattr(client, "_get_client", lambda: _NoUsageSDK())

    with pytest.raises(BudgetTokenUsageMissing):
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert no_usage.calls == 1  # not retried
    assert slept == []


def test_api_key_is_never_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The API key must never appear in any log record (secret-safety)."""
    secret = "sk-or-super-secret-key-1234567890"
    sdk = _ScriptedSDK([None])
    with caplog.at_level("DEBUG", logger="factory.llm_client"):
        client = OpenRouterClient(api_key=secret)
        monkeypatch.setattr(client, "_get_client", lambda: sdk)
        client.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    for record in caplog.records:
        assert secret not in record.getMessage()


def test_retry_config_reads_env_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry/timeout knobs are config-driven via the documented env vars."""
    monkeypatch.setenv(llm_api.ENV_MAX_ATTEMPTS, "7")
    monkeypatch.setenv(llm_api.ENV_BACKOFF_BASE_S, "0.25")
    monkeypatch.setenv(llm_api.ENV_BACKOFF_MAX_S, "12")
    monkeypatch.setenv(llm_api.ENV_REQUEST_TIMEOUT_S, "33")

    config = OpenRouterRetryConfig.from_env()
    assert config.max_attempts == 7
    assert config.base_delay_s == 0.25
    assert config.max_delay_s == 12.0

    client = OpenRouterClient(api_key="test")
    assert client.timeout_s == 33.0
    assert client.retry_config.max_attempts == 7


def test_malformed_env_knob_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-numeric retry/timeout env value fails loudly (integrity boundary)."""
    monkeypatch.setenv(llm_api.ENV_MAX_ATTEMPTS, "not-a-number")
    with pytest.raises(llm_api.LLMClientError):
        OpenRouterRetryConfig.from_env()


def test_invalid_timeout_rejected() -> None:
    """A non-positive explicit timeout is rejected."""
    with pytest.raises(llm_api.LLMClientError):
        OpenRouterClient(api_key="test", timeout_s=0.0)


def test_record_replay_round_trip(tmp_path: Path) -> None:
    """A recorded response transcript replays deterministically via FileClient (offline)."""
    recorded = [
        OpenRouterResponse(
            text="first",
            model_id_actual="google/gemini-3.5-flash",
            input_tokens=11,
            output_tokens=7,
            cost_usd=0.123,  # ignored on replay; recomputed from pricing
        ),
        OpenRouterResponse(
            text="second",
            model_id_actual="google/gemini-3.5-flash",
            input_tokens=15,
            output_tokens=25,
            cost_usd=0.456,
        ),
    ]
    transcript = tmp_path / "transcript.json"
    record_transcript(transcript, recorded)

    replay = FileClient(transcript)
    first = replay.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")
    second = replay.invoke([{"role": "user", "content": "hi"}], model="google/gemini-3.5-flash")

    assert first.text == "first"
    assert first.input_tokens == 11
    assert first.output_tokens == 7
    assert first.cost_usd > 0.0  # recomputed from the strict pricing table
    assert second.text == "second"
    assert second.input_tokens == 15


def test_invoke_cli_replays_mock_fixture() -> None:
    """The documented invoke CLI works in fixture-backed mock mode."""
    project_root = Path(__file__).resolve().parents[3]

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "factory.llm_client",
            "invoke",
            "--mock-mode",
            "--fixture",
            "sample_round_trip",
            "--model",
            "google/gemini-3.5-flash",
            "--message",
            "Hello",
        ],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=True,
    )

    payload = json.loads(result.stdout)
    assert payload["text"] == "fixture response"
    assert payload["model_id_actual"] == "google/gemini-3.5-flash"
    assert payload["input_tokens"] == 11
    assert payload["output_tokens"] == 7
    assert payload["cost_usd"] > 0.0
