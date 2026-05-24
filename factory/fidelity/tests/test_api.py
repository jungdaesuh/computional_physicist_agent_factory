"""Public-API behavioral tests for the fidelity dispatch surface.

Covers ``run_next_tier`` and ``promote_tier_results`` (the helpers G4 dispatches
through) plus the ``FidelityTierResult.passed_kill_threshold`` kill semantics.
These assert observable outputs/state, not mock call counts.
"""

from __future__ import annotations

from datetime import UTC, datetime

from factory.artifacts.api import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)
from factory.fidelity.api import (
    FidelityDecisionAction,
    FidelityDispatchResult,
    FidelityLadderScheduler,
    FidelityTierDecision,
    FidelityTierResult,
    promote_tier_results,
    run_next_tier,
)

HASH_A = "a" * 64
HASH_B = "b" * 64


def _three_tier_spec() -> ExperimentSpec:
    """A cheap-to-expensive ladder: dry_run -> surrogate -> oracle."""
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime(2026, 5, 23, tzinfo=UTC),
        provenance_hash=HASH_A,
        parent_hashes=(HASH_B,),
        hypothesis_id=HypothesisId("HYP-001"),
        simulator_id=SimulatorId("primary"),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("baseline"),
            baseline_config={"mode": "test"},
        ),
        fidelity_ladder=(
            FidelityTier(
                name="dry",
                kind="dry_run",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=1.0,
            ),
            FidelityTier(
                name="surrogate",
                kind="surrogate",
                cost_estimate_usd=0.01,
                expected_runtime_seconds=2.0,
                kill_threshold=0.8,
            ),
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=2.0,
                expected_runtime_seconds=200.0,
                kill_threshold=0.2,
            ),
        ),
        seed_set=(1,),
        success_metric="residual",
        kill_criteria=("residual above tier threshold",),
    )


def test_run_next_tier_dispatches_first_tier_and_records_its_metric() -> None:
    """run_next_tier dispatches the cheapest tier and converts its metric to a result."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    captured: list[FidelityTierDecision] = []

    def dispatcher(decision: FidelityTierDecision) -> FidelityDispatchResult:
        captured.append(decision)
        return FidelityDispatchResult(metric_value=0.15, output_ref="run://dry/0")

    outcome = run_next_tier(scheduler, (), dispatcher)

    # The dispatcher was handed the cheapest (dry_run) tier.
    assert len(captured) == 1
    assert captured[0].tier_kind == "dry_run"
    assert outcome.decision.action == FidelityDecisionAction.DISPATCH
    # The dispatcher's metric became an observable tier result at the right index.
    assert outcome.result is not None
    assert outcome.result.tier_index == 0
    assert outcome.result.tier_name == "dry"
    assert outcome.result.metric_value == 0.15
    assert outcome.result.passed_kill_threshold is True
    assert outcome.output_ref == "run://dry/0"


def test_run_next_tier_does_not_dispatch_when_next_action_is_stop() -> None:
    """When the next action is STOP (a tier was killed), no dispatcher runs."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    killed = (
        scheduler.result_for(0, 0.1),  # dry passes
        scheduler.result_for(1, 0.95),  # surrogate exceeds its 0.8 kill threshold
    )

    def dispatcher(_decision: FidelityTierDecision) -> FidelityDispatchResult:
        raise AssertionError("dispatcher must not run when the scheduler says STOP")

    outcome = run_next_tier(scheduler, killed, dispatcher)

    assert outcome.decision.action == FidelityDecisionAction.STOP
    assert outcome.decision.tier_name == "surrogate"
    assert outcome.result is None
    assert outcome.output_ref is None


def test_run_next_tier_does_not_dispatch_when_ladder_complete() -> None:
    """When every tier has passed, run_next_tier reports COMPLETE without dispatching."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    all_passed = (
        scheduler.result_for(0, 0.1),
        scheduler.result_for(1, 0.1),
        scheduler.result_for(2, 0.1),
    )

    def dispatcher(_decision: FidelityTierDecision) -> FidelityDispatchResult:
        raise AssertionError("dispatcher must not run once the ladder is complete")

    outcome = run_next_tier(scheduler, all_passed, dispatcher)

    assert outcome.decision.action == FidelityDecisionAction.COMPLETE
    assert outcome.decision.reason == "fidelity_ladder_complete"
    assert outcome.result is None
    assert outcome.output_ref is None


def test_promote_tier_results_appends_new_result_immutably() -> None:
    """A produced result is appended; the input tuple is not mutated."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    existing = (scheduler.result_for(0, 0.1),)
    new = scheduler.result_for(1, 0.3)

    promoted = promote_tier_results(existing, new)

    assert promoted == (existing[0], new)
    assert len(existing) == 1  # original is untouched (immutable append)


def test_promote_tier_results_returns_existing_when_no_new_result() -> None:
    """A non-dispatch step (new_result is None) leaves the result history unchanged."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    existing = (scheduler.result_for(0, 0.1),)

    promoted = promote_tier_results(existing, None)

    assert promoted is existing


def test_kill_threshold_uses_lower_is_better_inclusive_boundary() -> None:
    """metric == kill_threshold passes; strictly above fails (lower is better)."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())

    at_threshold = scheduler.result_for(1, 0.8)  # surrogate kill_threshold is 0.8
    just_above = scheduler.result_for(1, 0.8 + 1e-9)

    assert at_threshold.passed_kill_threshold is True
    assert just_above.passed_kill_threshold is False


def test_run_next_tier_then_promote_drives_a_full_dispatch_loop() -> None:
    """Iterating run_next_tier + promote_tier_results walks dry_run -> surrogate -> oracle."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    metrics_by_kind = {"dry_run": 0.5, "surrogate": 0.3, "oracle": 0.1}
    dispatched_kinds: list[str] = []

    def dispatcher(decision: FidelityTierDecision) -> FidelityDispatchResult:
        dispatched_kinds.append(decision.tier_kind)
        return FidelityDispatchResult(
            metric_value=metrics_by_kind[decision.tier_kind],
            output_ref=f"run://{decision.tier_kind}",
        )

    results: tuple[FidelityTierResult, ...] = ()
    for _ in range(10):  # generous upper bound; loop exits on COMPLETE
        outcome = run_next_tier(scheduler, results, dispatcher)
        if outcome.decision.action is not FidelityDecisionAction.DISPATCH:
            break
        results = promote_tier_results(results, outcome.result)

    # Each tier dispatched exactly once, cheapest first, and the ladder completed.
    assert dispatched_kinds == ["dry_run", "surrogate", "oracle"]
    assert scheduler.next_decision(results).action == FidelityDecisionAction.COMPLETE
