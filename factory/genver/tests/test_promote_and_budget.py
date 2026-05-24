"""Atomic promotion (reuses promote.py) + budget-trio propagation (W1-C contract)."""

from __future__ import annotations

from pathlib import Path

import pytest

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.budget import BudgetExhausted, BudgetTracker
from factory.genver.promote import (
    PromotionCandidate,
    StageResult,
    ValidationStage,
    promote_candidate,
)

from .conftest import ScriptedClient, fenced


def _passing_runner(stage: ValidationStage, path: Path) -> StageResult:
    del path
    return StageResult(stage_name=stage.name, passed=True, output="ok")


def _failing_runner(stage: ValidationStage, path: Path) -> StageResult:
    del path
    return StageResult(stage_name=stage.name, passed=False, output="boom")


def test_promote_atomic_on_stage_pass(tmp_path: Path) -> None:
    staging = tmp_path / "staging" / "candidate.json"
    staging.parent.mkdir(parents=True)
    staging.write_text('{"ok": true}', encoding="utf-8")
    dest = tmp_path / "promoted" / "candidate.json"

    candidate = PromotionCandidate(
        staging_path=staging,
        destination_path=dest,
        validation_stages=(ValidationStage(name="smoke", command=("true",)),),
    )
    result = promote_candidate(candidate, _passing_runner)
    assert result.promoted
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == '{"ok": true}'


def test_no_promote_on_stage_fail(tmp_path: Path) -> None:
    staging = tmp_path / "staging" / "candidate.json"
    staging.parent.mkdir(parents=True)
    staging.write_text('{"ok": true}', encoding="utf-8")
    dest = tmp_path / "promoted" / "candidate.json"

    candidate = PromotionCandidate(
        staging_path=staging,
        destination_path=dest,
        validation_stages=(ValidationStage(name="smoke", command=("false",)),),
    )
    result = promote_candidate(candidate, _failing_runner)
    assert not result.promoted
    assert not dest.exists()  # nothing promoted when a stage fails


class _SimpleClient:
    """A client returning one valid WRITE_FILE response. No network."""

    def invoke(  # type: ignore[no-untyped-def]
        self,
        messages: object,
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: object | None = None,
    ):
        from factory.llm_client import OpenRouterResponse

        del messages, max_tokens, response_format
        return OpenRouterResponse(
            text=fenced("write_file", {"path": "h.py", "content": "x=1\n"}),
            model_id_actual=model,
            input_tokens=10,
            output_tokens=10,
            cost_usd=0.01,
        )


class _RaisingTracker:
    """A BudgetTracker stand-in whose record()/remaining() exercise the hard-stop path.

    record() raises BudgetExhausted (a BudgetError). run() must let it propagate
    UNCAUGHT (W1-C contract #2): the only exceptions run() intercepts are the
    soft _CostCapReached and _ToolParseError, never a BudgetError.
    """

    def remaining(self, hypothesis_id: object):  # type: ignore[no-untyped-def]
        from factory.budget import HypothesisCaps, RemainingBudget, TimeWindowCaps

        del hypothesis_id
        caps = HypothesisCaps(
            dollars=100.0, tokens=1_000_000, wall_clock_seconds=1e9, iterations=10
        )
        window = TimeWindowCaps(dollars=100.0, tokens=1_000_000, wall_clock_seconds=1e9)
        return RemainingBudget(hypothesis=caps, day=window, aggregate=window)

    def record(self, **kwargs: object):  # type: ignore[no-untyped-def]
        del kwargs
        raise BudgetExhausted("hypothesis", "dollars", 0.01, 0.0)


def test_budget_error_propagates_uncaught(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """A hard BudgetError raised from .record() propagates out of run() (W1-C contract #2)."""
    from factory.budget import BudgetError

    with pytest.raises(BudgetError):
        genver.run(
            experiment_spec,
            sandbox_dir,
            client=_SimpleClient(),
            budget_tracker=_RaisingTracker(),  # type: ignore[arg-type]
            cost_cap_usd=100.0,
        )


def test_remaining_zero_halts_with_cost_capped(
    experiment_spec: ExperimentSpec, sandbox_dir: Path, tmp_path: Path
) -> None:
    """When the hypothesis budget headroom is exhausted, the agent halts COST_CAPPED (soft)."""
    tracker = BudgetTracker(
        config_path=tmp_path / "budget.yaml",
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    # Drive the per-hypothesis dollar cap to zero so remaining() reports no headroom.
    tracker._default_hyp_dollars = 0.0
    result = genver.run(
        experiment_spec,
        sandbox_dir,
        client=_SimpleClient(),
        budget_tracker=tracker,
        cost_cap_usd=100.0,
    )
    assert result.outcome is genver.GenVerOutcome.COST_CAPPED
    assert result.iteration_count == 0  # halted before the first round-trip


def test_budget_exhausted_is_not_swallowed_as_cost_capped(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """Sanity contrast: the SOFT cost_cap is COST_CAPPED, the HARD budget error raises.

    (COST_CAPPED is exercised in test_run_outcomes; here we only assert the soft
    path does not raise, to keep the two halt semantics clearly distinct.)
    """
    client = ScriptedClient(
        [fenced("write_file", {"path": "h.py", "content": "x=1\n"})], cost_per_call=1.0
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=0.5)
    assert result.outcome is genver.GenVerOutcome.COST_CAPPED
