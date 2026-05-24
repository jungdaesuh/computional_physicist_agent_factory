from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factory.artifacts.api import (
    CheckOutcome,
    ControlDefinition,
    CrossSimulatorComparison,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
    ValidationResult,
)
from factory.fidelity.api import (
    FidelityDecisionAction,
    FidelityLadderScheduler,
    FidelityTierResult,
    LadderEmpty,
    TierOutOfOrder,
)

HASH_A = "a" * 64
HASH_B = "b" * 64


def _three_tier_spec() -> ExperimentSpec:
    """A dry_run -> surrogate -> oracle ladder with no cross-simulator tier."""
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


def _five_tier_spec() -> ExperimentSpec:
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
                name="medium",
                kind="mid_fidelity",
                cost_estimate_usd=0.2,
                expected_runtime_seconds=20.0,
                kill_threshold=0.4,
            ),
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=2.0,
                expected_runtime_seconds=200.0,
                kill_threshold=0.2,
            ),
            FidelityTier(
                name="cross",
                kind="cross_simulator",
                cost_estimate_usd=3.0,
                expected_runtime_seconds=300.0,
                kill_threshold=None,
            ),
        ),
        seed_set=(1,),
        success_metric="residual",
        kill_criteria=("residual above tier threshold",),
    )


def _validation_with_cross_simulator(passed: bool) -> ValidationResult:
    return ValidationResult(
        artifact_type="ValidationResult",
        created_at=datetime(2026, 5, 23, tzinfo=UTC),
        provenance_hash=HASH_B,
        parent_hashes=(HASH_A,),
        hypothesis_id=HypothesisId("HYP-001"),
        experiment_spec_hash=HASH_A,
        per_check_outcomes=(
            CheckOutcome(
                check_name="residual",
                passed=True,
                residual=0.1,
                tolerance=0.2,
                skipped=False,
                rationale=None,
            ),
        ),
        residuals={"residual": 0.1},
        tolerances={"residual": 0.2},
        cross_simulator_comparison=CrossSimulatorComparison(
            paired_simulator_id=SimulatorId("secondary"),
            observable="residual",
            delta=0.01,
            tolerance=0.02,
            tolerance_kind="absolute",
            passed=passed,
        ),
        reweighted_for_missing_cross_sim=False,
        overall_verdict="pass" if passed else "fail",
        input_hashes_used=(HASH_A,),
    )


def test_scheduler_traverses_five_tier_ladder_and_requires_cross_simulator() -> None:
    scheduler = FidelityLadderScheduler(_five_tier_spec())

    first_decision = scheduler.next_decision()
    assert first_decision.action == FidelityDecisionAction.DISPATCH
    assert first_decision.tier_kind == "dry_run"

    completed_results = (
        scheduler.result_for(0, 0.2),
        scheduler.result_for(1, 0.3),
        scheduler.result_for(2, 0.3),
        scheduler.result_for(3, 0.1),
    )
    cross_decision = scheduler.next_decision(completed_results)
    assert cross_decision.action == FidelityDecisionAction.DISPATCH
    assert cross_decision.tier_kind == "cross_simulator"
    assert cross_decision.requires_cross_simulator

    satisfied_schedule = scheduler.schedule(
        completed_results,
        validation_result=_validation_with_cross_simulator(passed=True),
    )
    assert satisfied_schedule.decisions[-1].action == FidelityDecisionAction.COMPLETE
    assert satisfied_schedule.next_decision.reason == "fidelity_ladder_complete"


def test_scheduler_stops_when_tier_fails_kill_threshold() -> None:
    scheduler = FidelityLadderScheduler(_five_tier_spec())
    failed_surrogate = (
        scheduler.result_for(0, 0.2),
        scheduler.result_for(1, 0.9),
    )

    decision = scheduler.next_decision(failed_surrogate)

    assert decision.action == FidelityDecisionAction.STOP
    assert decision.tier_name == "surrogate"
    assert decision.reason == "tier_result_failed_kill_threshold"


def test_ladder_promotes_dry_run_to_surrogate_to_oracle_in_order() -> None:
    """Passing each tier promotes dispatch to the next, cheapest-first."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())

    # Nothing run yet: dispatch the cheapest tier.
    assert scheduler.next_decision().tier_kind == "dry_run"

    # dry_run passes -> surrogate is dispatched next.
    after_dry = scheduler.next_decision((scheduler.result_for(0, 0.5),))
    assert after_dry.action == FidelityDecisionAction.DISPATCH
    assert after_dry.tier_kind == "surrogate"

    # surrogate passes -> oracle is dispatched next.
    after_surrogate = scheduler.next_decision(
        (scheduler.result_for(0, 0.5), scheduler.result_for(1, 0.3))
    )
    assert after_surrogate.action == FidelityDecisionAction.DISPATCH
    assert after_surrogate.tier_kind == "oracle"

    # oracle passes -> the ladder is complete (no cross-simulator tier here).
    after_oracle = scheduler.next_decision(
        (
            scheduler.result_for(0, 0.5),
            scheduler.result_for(1, 0.3),
            scheduler.result_for(2, 0.1),
        )
    )
    assert after_oracle.action == FidelityDecisionAction.COMPLETE
    assert after_oracle.reason == "fidelity_ladder_complete"


def test_killed_tier_blocks_promotion_of_all_downstream_tiers() -> None:
    """A tier that fails its kill threshold halts the ladder; later tiers WAIT, never dispatch."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    schedule = scheduler.schedule(
        (
            scheduler.result_for(0, 0.5),  # dry_run passes
            scheduler.result_for(1, 0.95),  # surrogate exceeds its 0.8 kill threshold
        )
    )

    by_index = {d.tier_index: d for d in schedule.decisions}
    assert by_index[0].action == FidelityDecisionAction.COMPLETE
    assert by_index[1].action == FidelityDecisionAction.STOP
    # The expensive oracle tier is never dispatched once a cheaper tier was killed.
    assert by_index[2].action == FidelityDecisionAction.WAIT
    assert by_index[2].reason == "blocked_by_stop"
    assert schedule.next_decision.action == FidelityDecisionAction.STOP
    assert schedule.next_decision.tier_index == 1


def test_empty_ladder_is_rejected_at_construction() -> None:
    """An ExperimentSpec with no fidelity tiers cannot construct a scheduler."""
    spec = _three_tier_spec().model_copy(update={"fidelity_ladder": ()})

    with pytest.raises(LadderEmpty):
        FidelityLadderScheduler(spec)


def test_result_naming_mismatch_is_rejected_as_out_of_order() -> None:
    """A result whose tier_name does not match the ladder at its index is rejected."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    mislabeled = FidelityTierResult(
        tier_index=0,
        tier_name="not-the-dry-tier",
        tier_kind="dry_run",
        metric_value=0.1,
        passed_kill_threshold=True,
    )

    with pytest.raises(TierOutOfOrder, match="does not match"):
        scheduler.schedule((mislabeled,))


def test_duplicate_result_for_same_tier_is_rejected() -> None:
    """Two results for the same tier index are a ledger inconsistency and are rejected."""
    scheduler = FidelityLadderScheduler(_three_tier_spec())
    first = scheduler.result_for(0, 0.1)
    duplicate = scheduler.result_for(0, 0.2)

    with pytest.raises(TierOutOfOrder, match="duplicate"):
        scheduler.schedule((first, duplicate))
