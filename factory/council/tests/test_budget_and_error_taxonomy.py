# test_budget_and_error_taxonomy.py — Wave 1-C deliberation hardening
#
# Proves three production-readiness fixes on the live council call path:
#   1. Budget enforcement gates BEFORE each LLM call and propagates the typed
#      BudgetExhausted hard stop uncaught (never reclassified as CouncilError).
#   2. A failed-then-retried call counts the spend of every billed attempt.
#   3. Failures are routed by exception TYPE (the llm_client typed taxonomy),
#      not by substring-matching the error message.
#
# The LLM client is always mocked; no network call is ever made.

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from factory.artifacts import CouncilId, HypothesisId
from factory.budget import BudgetExhausted, BudgetTracker, HypothesisCaps
from factory.council.api import Council, CouncilError
from factory.council.errors import ModelTimeout, OpenRouterError, PersonaRefusal
from factory.council.mock import MockOpenRouterClient
from factory.llm_client import (
    OpenRouterAuthError,
    OpenRouterConnectError,
    OpenRouterMessage,
    OpenRouterRateLimitError,
    OpenRouterResponse,
    OpenRouterResponseFormat,
)

# A grok stage-1 completion priced from config/pricing/openrouter.yaml
# (input 1.25 / output 2.5 per 1M tokens) at the mock client's fixed
# 150 input / 100 output token counts: 150*1.25/1e6 + 100*2.5/1e6.
_GROK_STAGE1_CALL_COST_USD = 150 * 1.25 / 1_000_000.0 + 100 * 2.5 / 1_000_000.0

_GROK_MODEL_ID = "x-ai/grok-4.3"


def _isolated_tracker(tmp_path: Path) -> BudgetTracker:
    """A BudgetTracker rooted in tmp_path so it never reads the repo's runs/.

    The control directory (and thus the aggregate-halt sentinel) is derived from
    state_path.parent.parent; rooting state under tmp_path isolates the sentinel
    and ledger from any stale workspace state. mock_mode keeps writes in-memory.
    """
    return BudgetTracker(
        state_path=tmp_path / "_budget" / "state.json",
        ledger_path=tmp_path / "_budget" / "ledger.jsonl",
        mock_mode=True,
    )


def _open_hypothesis(
    tracker: BudgetTracker, hypothesis_id: HypothesisId, dollars: float
) -> None:
    tracker.open_hypothesis(
        hypothesis_id,
        HypothesisCaps(
            dollars=dollars,
            tokens=10_000_000,
            wall_clock_seconds=86_400.0,
            iterations=10,
        ),
    )


def _prompt_text(messages: Sequence[OpenRouterMessage]) -> str:
    return "\n".join(message["content"] for message in messages)


def _is_stage1(messages: Sequence[OpenRouterMessage]) -> bool:
    """True when the prompt is a Stage 1 first-opinion solicitation."""
    text = _prompt_text(messages)
    is_stage2_or_3 = (
        "reviewer for a decision council" in text
        or "Chairman for this deliberation cycle" in text
    )
    return not is_stage2_or_3


# --------------------------------------------------------------------------
# Budget enforcement: gate BEFORE the call; hard stop is never swallowed
# --------------------------------------------------------------------------


class _InvokeCountingClient(MockOpenRouterClient):
    """Mock client that records how many times the model was actually invoked."""

    invoke_count = 0

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        type(self).invoke_count += 1
        return super().invoke(
            messages, model=model, max_tokens=max_tokens, response_format=response_format
        )


def test_budget_exhausted_gates_before_any_llm_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cap below the first reservation aborts with no model invoked at all."""
    _InvokeCountingClient.invoke_count = 0
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _InvokeCountingClient)

    tracker = _isolated_tracker(tmp_path)
    hypothesis_id = HypothesisId("hyp-cap-too-small")
    # A cap far below any single-call estimate (estimates price max_tokens on
    # both rates, i.e. cents per call) so the first check_and_deduct trips.
    _open_hypothesis(tracker, hypothesis_id, dollars=1e-9)

    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)

    with pytest.raises(BudgetExhausted) as excinfo:
        council.deliberate(
            council_id=CouncilId.C1_WORTHINESS,
            question="Should this gate pass?",
            context={"hypothesis_id": str(hypothesis_id)},
            budget_tracker=tracker,
        )

    assert excinfo.value.tier == "hypothesis"
    assert excinfo.value.surface == "dollars"
    # The hard stop fired BEFORE the LLM was ever called.
    assert _InvokeCountingClient.invoke_count == 0


def test_budget_exhausted_is_not_reclassified_as_council_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Stage 1 fan-out must not wrap a budget hard stop in CouncilError."""
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _InvokeCountingClient)

    tracker = _isolated_tracker(tmp_path)
    hypothesis_id = HypothesisId("hyp-hardstop")
    _open_hypothesis(tracker, hypothesis_id, dollars=1e-9)

    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)

    # BudgetExhausted subclasses BudgetError, not CouncilError. If the fan-out
    # swallowed it, pytest.raises(BudgetExhausted) would fail because the call
    # would instead raise CouncilError.
    assert not issubclass(BudgetExhausted, CouncilError)
    with pytest.raises(BudgetExhausted):
        council.deliberate(
            council_id=CouncilId.C1_WORTHINESS,
            question="Should this gate pass?",
            context={"hypothesis_id": str(hypothesis_id)},
            budget_tracker=tracker,
        )


def test_generous_budget_records_spend_and_completes(
    tmp_path: Path,
) -> None:
    """With headroom, deliberation completes and the tracker accrues real spend."""
    tracker = _isolated_tracker(tmp_path)
    hypothesis_id = HypothesisId("hyp-generous")
    _open_hypothesis(tracker, hypothesis_id, dollars=100.0)

    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": str(hypothesis_id)},
        budget_tracker=tracker,
    )

    assert verdict.total_cost_usd > 0.0
    remaining = tracker.remaining(hypothesis_id)
    # Committing real spend reduces the hypothesis dollar headroom below the cap.
    assert remaining.hypothesis.dollars < 100.0


def test_deliberate_budget_argument_overrides_constructor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tracker passed to deliberate() takes effect even if the constructor had none."""
    _InvokeCountingClient.invoke_count = 0
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _InvokeCountingClient)

    tracker = _isolated_tracker(tmp_path)
    hypothesis_id = HypothesisId("hyp-override")
    _open_hypothesis(tracker, hypothesis_id, dollars=1e-9)

    # No budget_tracker on the constructor; supplied only per-call.
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    with pytest.raises(BudgetExhausted):
        council.deliberate(
            council_id=CouncilId.C1_WORTHINESS,
            question="Should this gate pass?",
            context={"hypothesis_id": str(hypothesis_id)},
            budget_tracker=tracker,
        )
    assert _InvokeCountingClient.invoke_count == 0


# --------------------------------------------------------------------------
# Retried spend: every billed attempt is counted
# --------------------------------------------------------------------------


class _GrokStage1RetryClient(MockOpenRouterClient):
    """Bills tokens on grok's first Stage 1 attempt but returns invalid JSON.

    The first grok Stage 1 call returns a usage block (billed) with a body that
    fails JSON validation, forcing exactly one retry; the retry returns valid
    JSON. All other calls behave like the standard mock. This reproduces a
    failed-then-retried call that consumed real tokens on both attempts.
    """

    def __init__(self) -> None:
        super().__init__()
        self.grok_stage1_attempts = 0

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        if model == _GROK_MODEL_ID and _is_stage1(messages):
            self.grok_stage1_attempts += 1
            if self.grok_stage1_attempts == 1:
                # Billed (real token counts) but unparseable -> triggers retry.
                return OpenRouterResponse(
                    text="this is not valid json",
                    model_id_actual=model,
                    input_tokens=150,
                    output_tokens=100,
                    cost_usd=0.0,
                )
        return super().invoke(
            messages, model=model, max_tokens=max_tokens, response_format=response_format
        )


def _baseline_total_cost(tmp_path: Path) -> float:
    """Total cost of a clean deliberation with no forced retries."""
    council = Council(
        lineup=Council.mock_lineup(), session_dir=tmp_path / "baseline", mock_mode=True
    )
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-baseline"},
    )
    return verdict.total_cost_usd


def test_failed_then_retried_attempt_counts_billed_spend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retried grok Stage 1 call adds exactly one extra grok call's cost."""
    baseline = _baseline_total_cost(tmp_path)

    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _GrokStage1RetryClient)
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path / "retry", mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-retry"},
    )

    # The first (billed, invalid-JSON) grok attempt plus the successful retry
    # means grok Stage 1 is counted twice: total exceeds baseline by exactly one
    # grok Stage 1 call cost.
    assert verdict.total_cost_usd == pytest.approx(baseline + _GROK_STAGE1_CALL_COST_USD)


def test_retried_attempt_committed_to_budget_tracker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both billed grok attempts are committed against the budget tracker."""
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _GrokStage1RetryClient)

    tracker = _isolated_tracker(tmp_path)
    hypothesis_id = HypothesisId("hyp-retry-tracked")
    _open_hypothesis(tracker, hypothesis_id, dollars=100.0)

    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    verdict = council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": str(hypothesis_id)},
        budget_tracker=tracker,
    )

    # Token accounting reflects the extra billed attempt: every mock completion
    # bills 250 tokens (150 input + 100 output).
    used_tokens = 10_000_000 - tracker.remaining(hypothesis_id).hypothesis.tokens
    # 4 stage1 + 4 stage2 + 1 stage3 = 9 base calls, plus 1 retried grok call = 10
    # billed completions at 250 tokens each.
    assert used_tokens == 10 * 250
    assert verdict.chairman_decision == "qualified"


# --------------------------------------------------------------------------
# Typed error taxonomy: route by exception type, not by message substring
# --------------------------------------------------------------------------


class _Stage1TypedErrorClient(MockOpenRouterClient):
    """Raises a configured typed llm_client exception on grok's Stage 1 call."""

    raised_exception: Exception = RuntimeError("unset")

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: OpenRouterResponseFormat | None = None,
    ) -> OpenRouterResponse:
        if model == _GROK_MODEL_ID and _is_stage1(messages):
            raise type(self).raised_exception
        return super().invoke(
            messages, model=model, max_tokens=max_tokens, response_format=response_format
        )


def _run_with_stage1_error(tmp_path: Path) -> None:
    council = Council(lineup=Council.mock_lineup(), session_dir=tmp_path, mock_mode=True)
    council.deliberate(
        council_id=CouncilId.C1_WORTHINESS,
        question="Should this gate pass?",
        context={"hypothesis_id": "hyp-typed"},
    )


def test_connect_error_routes_to_model_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed OpenRouterConnectError maps to ModelTimeout (not a string match)."""
    _Stage1TypedErrorClient.raised_exception = OpenRouterConnectError("socket reset by peer")
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _Stage1TypedErrorClient)

    # call_llm raises ModelTimeout; the Stage 1 fan-out wraps non-budget errors
    # in CouncilError, but the cause chain preserves the typed ModelTimeout.
    with pytest.raises(CouncilError) as excinfo:
        _run_with_stage1_error(tmp_path)
    assert isinstance(excinfo.value.__cause__, ModelTimeout)


def test_auth_error_routes_to_openrouter_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed OpenRouterAuthError maps to the council OpenRouterError."""
    # Message deliberately contains 'timeout' to prove routing is by TYPE, not
    # by substring: string-sniffing would misroute this to ModelTimeout.
    _Stage1TypedErrorClient.raised_exception = OpenRouterAuthError(
        "request failed after timeout window: invalid api key"
    )
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _Stage1TypedErrorClient)

    with pytest.raises(CouncilError) as excinfo:
        _run_with_stage1_error(tmp_path)
    cause = excinfo.value.__cause__
    assert isinstance(cause, OpenRouterError)
    assert not isinstance(cause, ModelTimeout)


def test_rate_limit_error_routes_to_openrouter_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed OpenRouterRateLimitError maps to the council OpenRouterError."""
    _Stage1TypedErrorClient.raised_exception = OpenRouterRateLimitError("429 too many requests")
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _Stage1TypedErrorClient)

    with pytest.raises(CouncilError) as excinfo:
        _run_with_stage1_error(tmp_path)
    cause = excinfo.value.__cause__
    assert isinstance(cause, OpenRouterError)
    assert not isinstance(cause, ModelTimeout)


def test_refusal_json_routes_to_persona_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A billed response with refusal text that fails JSON parsing -> PersonaRefusal."""

    class _RefusalClient(MockOpenRouterClient):
        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            if model == _GROK_MODEL_ID and _is_stage1(messages):
                # Not valid JSON, and the body reads as a safety refusal. Both
                # attempts fail identically, so the mapped error is raised.
                return OpenRouterResponse(
                    text="I cannot fulfill this request as it violates my safety guidelines.",
                    model_id_actual=model,
                    input_tokens=150,
                    output_tokens=100,
                    cost_usd=0.0,
                )
            return super().invoke(
                messages, model=model, max_tokens=max_tokens, response_format=response_format
            )

    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _RefusalClient)

    with pytest.raises(CouncilError) as excinfo:
        _run_with_stage1_error(tmp_path)
    assert isinstance(excinfo.value.__cause__, PersonaRefusal)


def test_unknown_exception_routes_to_openrouter_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generic untyped error still maps to the council OpenRouterError."""
    _Stage1TypedErrorClient.raised_exception = RuntimeError("vendor unavailable")
    monkeypatch.setattr("factory.council.mock.MockOpenRouterClient", _Stage1TypedErrorClient)

    with pytest.raises(CouncilError) as excinfo:
        _run_with_stage1_error(tmp_path)
    assert isinstance(excinfo.value.__cause__, OpenRouterError)


# --------------------------------------------------------------------------
# Rate limiter wiring (live path) — verified without network
# --------------------------------------------------------------------------


def test_live_client_is_wrapped_in_rate_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live call path wraps its client in the token-bucket rate limiter."""
    from factory.council import deliberation
    from factory.llm_client import RateLimitedDecisionClient

    monkeypatch.delenv("COUNCIL_OPENROUTER_RPS", raising=False)
    wrapped = deliberation._resolve_rate_limited_client(MockOpenRouterClient())
    assert isinstance(wrapped, RateLimitedDecisionClient)


def test_rate_limiter_acquires_a_token_per_invoke(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each wrapped invoke draws from the shared bucket (the throttle is live)."""
    from factory.council import deliberation
    from factory.llm_client.limiter import TokenBucket

    monkeypatch.delenv("COUNCIL_OPENROUTER_RPS", raising=False)
    wrapped = deliberation._resolve_rate_limited_client(MockOpenRouterClient())

    acquired: list[float] = []
    real_acquire = TokenBucket.acquire

    def _spy_acquire(self: TokenBucket, tokens: float = 1.0) -> None:
        acquired.append(tokens)
        real_acquire(self, tokens)

    monkeypatch.setattr(TokenBucket, "acquire", _spy_acquire)
    wrapped.invoke(
        [{"role": "user", "content": "hello"}],
        model=_GROK_MODEL_ID,
        max_tokens=16,
    )
    assert acquired == [1.0]


def test_rate_limiter_bypassed_when_rps_non_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-positive COUNCIL_OPENROUTER_RPS disables throttling (returns raw client)."""
    from factory.council import deliberation

    monkeypatch.setenv("COUNCIL_OPENROUTER_RPS", "0")
    inner = MockOpenRouterClient()
    assert deliberation._resolve_rate_limited_client(inner) is inner
