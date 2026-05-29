"""Behavioral tests for the spec-017 dispatching FidelityLadderScheduler.

These assert observable outcomes (which substrate ran, the promote/kill decision,
the cost/wall-clock carried on ``TierResult``, the errors raised at each boundary),
not internal call counts. The adapter seam is a deterministic in-test fake that
returns real-shaped ``RunArtifacts`` per tier — the scheduler does real grading
against real observables, never fabricated metrics.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.adapter import RunArtifacts
from factory.artifacts import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
    SurrogateProbeResult,
)
from factory.budget import BudgetTracker
from factory.budget.types import HypothesisCaps
from factory.fidelity.api import (
    AdapterRunFailed,
    AdapterRunFn,
    FidelityLadderScheduler,
    LadderEmpty,
    MetricMissing,
    MockSurrogate,
    SurrogatePredictionUnavailable,
    TierBudgetExhausted,
    TierOutOfOrder,
    TierResult,
)
from factory.fidelity.errors import AdapterRunFailed as AdapterRunFailedErr

HASH_A = "a" * 64
HASH_B = "b" * 64
HYP = HypothesisId("HYP-001")
METRIC = "residual"


def _tier(name: str, kind: str, *, cost: float, runtime: float, kill: float | None) -> FidelityTier:
    return FidelityTier(
        name=name,
        kind=kind,  # type: ignore[arg-type]
        cost_estimate_usd=cost,
        expected_runtime_seconds=runtime,
        kill_threshold=kill,
    )


def _spec(ladder: tuple[FidelityTier, ...], *, baseline: float = 0.4) -> ExperimentSpec:
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime(2026, 5, 23, tzinfo=UTC),
        provenance_hash=HASH_A,
        parent_hashes=(HASH_B,),
        hypothesis_id=HYP,
        simulator_id=SimulatorId("primary"),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("baseline"),
            baseline_config={METRIC: baseline},
        ),
        fidelity_ladder=ladder,
        seed_set=(1,),
        success_metric=METRIC,
        kill_criteria=("residual above threshold",),
    )


def _phase_a_ladder() -> tuple[FidelityTier, ...]:
    return (
        _tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),
        _tier("surrogate", "surrogate", cost=0.01, runtime=2.0, kill=0.8),
        _tier("oracle", "oracle", cost=2.0, runtime=200.0, kill=0.2),
    )


def _adapter_returning(metrics_by_tier: dict[str, float]) -> AdapterRunFn:
    """Build an adapter_run_fn fake returning real RunArtifacts keyed by tier name."""

    def run(spec: ExperimentSpec, sandbox_dir: Path, tier_name: str) -> RunArtifacts:
        cost = 0.0 if tier_name == "dry_run" else 2.0
        wall = 0.2 if tier_name == "dry_run" else 30.0
        return RunArtifacts(
            observables={METRIC: metrics_by_tier[tier_name], f"{METRIC}_reference": 0.0},
            residuals={"solver_residual_norm": 1e-9},
            diagnostics={"solver_iterations_used": 1, "solver_iteration_cap": 100},
            sandbox_paths={"run_artifacts": sandbox_dir / "run_artifacts.json"},
            seed=1,
            fidelity_tier=tier_name,
            simulator_version="fake-1.0",
            container_sha="sha256:" + "c" * 64,
            wall_clock_seconds=wall,
            cost_usd=cost,
            parent_experiment_hash=spec.provenance_hash,
        )

    return run


# --------------------------------------------------------------------------
# The ladder actually executes every tier with injected real-ish run fns.
# --------------------------------------------------------------------------


def test_full_phase_a_ladder_dispatches_every_tier_and_completes(tmp_path: Path) -> None:
    """dry_run -> surrogate -> oracle each dispatch, promote, and the ladder completes."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec(_phase_a_ladder()),
        surrogate=MockSurrogate("pass", predicted_value=0.3),
        adapter_run_fn=_adapter_returning({"dry_run": 0.5, "oracle": 0.1}),
        sandbox_root=tmp_path,
    )

    results = []
    while not scheduler.is_complete():
        results.append(scheduler.run_next_tier(HYP))

    assert [r.tier.kind for r in results] == ["dry_run", "surrogate", "oracle"]
    assert all(r.promoted for r in results)
    assert scheduler.kill_reason() is None
    assert len(scheduler.history()) == 3
    assert scheduler.remaining_tiers() == ()


def test_dry_run_tier_does_real_adapter_work_against_its_observable(tmp_path: Path) -> None:
    """The dry_run tier grades the real adapter observable, not a placeholder."""
    captured_tier_names: list[str] = []

    def run(spec: ExperimentSpec, sandbox_dir: Path, tier_name: str) -> RunArtifacts:
        captured_tier_names.append(tier_name)
        return _adapter_returning({"dry_run": 0.5})(spec, sandbox_dir, tier_name)

    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),)),
        adapter_run_fn=run,
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)

    # The Discretizer tier name reached the adapter (coarse-grid selection seam).
    assert captured_tier_names == ["dry_run"]
    assert result.metric_value == 0.5
    assert result.promoted is True


# --------------------------------------------------------------------------
# TierResult carries the real measured cost / wall-clock.
# --------------------------------------------------------------------------


def test_tier_result_carries_real_cost_and_wall_clock_from_substrate(tmp_path: Path) -> None:
    """TierResult.cost_usd / wall_clock_seconds come from the adapter, not hard-coded 0."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=2.0, runtime=200.0, kill=0.2),)),
        adapter_run_fn=_adapter_returning({"oracle": 0.1}),
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)

    assert result.cost_usd == 2.0
    assert result.wall_clock_seconds == 30.0
    assert result.underlying_artifact_hash == HASH_A


def test_surrogate_tier_result_is_free_and_carries_probe_hash(tmp_path: Path) -> None:
    """The surrogate probe charges zero cost and carries the probe provenance hash."""
    surrogate = MockSurrogate("pass", predicted_value=0.25)
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("surrogate", "surrogate", cost=0.01, runtime=2.0, kill=0.8),)),
        surrogate=surrogate,
        adapter_run_fn=_adapter_returning({}),
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)

    assert result.cost_usd == 0.0
    assert result.wall_clock_seconds == 0.0
    assert result.metric_value == 0.25
    assert result.underlying_artifact_hash is not None
    assert result.underlying_artifact_hash != HASH_A  # the probe's own hash


# --------------------------------------------------------------------------
# Escalation promotes; early-stop kills.
# --------------------------------------------------------------------------


def test_surrogate_escalate_promotes_with_escalated_flag(tmp_path: Path) -> None:
    """pass_vs_baseline='escalate' promotes (defer to oracle) with escalated=True."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec(_phase_a_ladder()),
        surrogate=MockSurrogate("escalate", predicted_value=0.9),
        adapter_run_fn=_adapter_returning({"dry_run": 0.5, "oracle": 0.1}),
        sandbox_root=tmp_path,
    )
    scheduler.run_next_tier(HYP)  # dry_run promotes
    surrogate_result = scheduler.run_next_tier(HYP)

    # Even though predicted_value 0.9 exceeds the 0.8 kill threshold, escalate
    # defers to the oracle and does NOT re-grade the surrogate prediction.
    assert surrogate_result.escalated is True
    assert surrogate_result.promoted is True
    assert surrogate_result.kill_reason is None
    assert not scheduler.is_complete()  # oracle still to run


def test_surrogate_fail_kills_the_ladder_early(tmp_path: Path) -> None:
    """pass_vs_baseline='fail' kills the ladder; the oracle never runs."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec(_phase_a_ladder()),
        surrogate=MockSurrogate("fail"),
        adapter_run_fn=_adapter_returning({"dry_run": 0.5, "oracle": 0.1}),
        sandbox_root=tmp_path,
    )
    scheduler.run_next_tier(HYP)  # dry_run promotes
    killed = scheduler.run_next_tier(HYP)  # surrogate fails

    assert killed.promoted is False
    assert killed.kill_reason == "surrogate predicted miss vs baseline"
    assert scheduler.is_complete()
    assert scheduler.kill_reason() == "surrogate predicted miss vs baseline"
    # Calling again after a kill is a caller bug.
    with pytest.raises(LadderEmpty):
        scheduler.run_next_tier(HYP)


def test_kill_threshold_violation_kills_the_adapter_tier(tmp_path: Path) -> None:
    """An adapter tier whose observable exceeds kill_threshold (lower-is-better) kills."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=0.3),)),
        adapter_run_fn=_adapter_returning({"dry_run": 0.95}),  # 0.95 > 0.3
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)

    assert result.promoted is False
    assert result.kill_reason is not None
    assert "exceeded kill_threshold" in result.kill_reason


def test_higher_is_better_metric_kills_below_threshold(tmp_path: Path) -> None:
    """With higher_is_better, a metric below kill_threshold kills (directionality honored)."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=2.0, runtime=10.0, kill=0.5),)),
        adapter_run_fn=_adapter_returning({"oracle": 0.1}),  # 0.1 < 0.5
        sandbox_root=tmp_path,
        success_metric_kind="higher_is_better",
    )
    result = scheduler.run_next_tier(HYP)

    assert result.promoted is False
    assert result.kill_reason is not None
    assert "fell below kill_threshold" in result.kill_reason


def test_none_kill_threshold_promotes_unconditionally(tmp_path: Path) -> None:
    """A tier with kill_threshold=None always promotes regardless of metric."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=2.0, runtime=10.0, kill=None),)),
        adapter_run_fn=_adapter_returning({"oracle": 999.0}),
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)
    assert result.promoted is True


# --------------------------------------------------------------------------
# Budget reserve -> commit, and exhaustion mid-ladder.
# --------------------------------------------------------------------------


def test_budget_exhaustion_mid_ladder_raises_tier_budget_exhausted(tmp_path: Path) -> None:
    """The oracle tier (cost 2.0) over a 0.5 cap raises TierBudgetExhausted mid-ladder."""
    tracker = BudgetTracker(mock_mode=True)
    tracker.open_hypothesis(
        HYP, HypothesisCaps(dollars=0.5, tokens=10**9, wall_clock_seconds=10**9, iterations=100)
    )
    ladder = (
        _tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),
        _tier("oracle", "oracle", cost=2.0, runtime=200.0, kill=0.2),
    )
    scheduler = FidelityLadderScheduler(
        experiment=_spec(ladder),
        adapter_run_fn=_adapter_returning({"dry_run": 0.5, "oracle": 0.1}),
        budget=tracker,
        sandbox_root=tmp_path,
    )
    scheduler.run_next_tier(HYP)  # dry_run reserves 0.0, fits

    with pytest.raises(TierBudgetExhausted):
        scheduler.run_next_tier(HYP)  # oracle reservation 2.0 > 0.5 remaining


def test_budget_reservation_commits_actual_cost(tmp_path: Path) -> None:
    """A promoted adapter tier commits the actual RunArtifacts cost to the tracker."""
    tracker = BudgetTracker(mock_mode=True)
    tracker.open_hypothesis(
        HYP, HypothesisCaps(dollars=100.0, tokens=10**9, wall_clock_seconds=10**9, iterations=100)
    )
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=5.0, runtime=10.0, kill=0.2),)),
        adapter_run_fn=_adapter_returning({"oracle": 0.1}),  # actual cost 2.0
        budget=tracker,
        sandbox_root=tmp_path,
    )
    scheduler.run_next_tier(HYP)

    # The reservation (estimate 5.0) is released and the ACTUAL 2.0 is recorded.
    remaining = tracker.remaining(HYP)
    assert remaining.hypothesis.dollars == pytest.approx(98.0)


# --------------------------------------------------------------------------
# Error boundaries: surrogate unavailable, metric missing, adapter failure.
# --------------------------------------------------------------------------


def test_surrogate_probe_raising_factory_error_becomes_unavailable(tmp_path: Path) -> None:
    """A surrogate seam that raises FactoryError surfaces as SurrogatePredictionUnavailable."""
    from factory.artifacts import FactoryError

    class RaisingSurrogate:
        def predict(
            self, *, observable: str, candidate: ExperimentSpec, baseline_value: float
        ) -> SurrogateProbeResult:
            raise FactoryError(
                f"no trained surrogate for {observable} on {candidate.hypothesis_id} "
                f"vs {baseline_value}"
            )

    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("surrogate", "surrogate", cost=0.0, runtime=1.0, kill=0.8),)),
        surrogate=RaisingSurrogate(),
        adapter_run_fn=_adapter_returning({}),
        sandbox_root=tmp_path,
    )
    with pytest.raises(SurrogatePredictionUnavailable):
        scheduler.run_next_tier(HYP)


def test_missing_success_metric_raises_metric_missing(tmp_path: Path) -> None:
    """An adapter returning no success-metric observable raises MetricMissing, not a kill."""

    def run(spec: ExperimentSpec, _sandbox_dir: Path, tier_name: str) -> RunArtifacts:
        return RunArtifacts(
            observables={"some_other_metric": 0.1},
            residuals={"solver_residual_norm": 1e-9},
            diagnostics={},
            sandbox_paths={},
            seed=1,
            fidelity_tier=tier_name,
            simulator_version="fake-1.0",
            container_sha="sha256:" + "c" * 64,
            wall_clock_seconds=1.0,
            cost_usd=0.0,
            parent_experiment_hash=spec.provenance_hash,
        )

    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),)),
        adapter_run_fn=run,
        sandbox_root=tmp_path,
    )
    with pytest.raises(MetricMissing):
        scheduler.run_next_tier(HYP)


def test_adapter_raising_factory_error_is_wrapped_as_adapter_run_failed(tmp_path: Path) -> None:
    """An adapter that raises FactoryError surfaces as AdapterRunFailed with cause chained."""
    from factory.artifacts import FactoryError

    def run(_spec: ExperimentSpec, _sandbox_dir: Path, _tier_name: str) -> RunArtifacts:
        raise FactoryError("simulator crashed")

    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=2.0, runtime=10.0, kill=0.2),)),
        adapter_run_fn=run,
        sandbox_root=tmp_path,
    )
    with pytest.raises(AdapterRunFailed) as excinfo:
        scheduler.run_next_tier(HYP)
    assert isinstance(excinfo.value.__cause__, FactoryError)


def test_adapter_failure_cancels_the_budget_reservation(tmp_path: Path) -> None:
    """A failed adapter run releases its reservation (no headroom is consumed)."""
    from factory.artifacts import FactoryError

    tracker = BudgetTracker(mock_mode=True)
    tracker.open_hypothesis(
        HYP, HypothesisCaps(dollars=10.0, tokens=10**9, wall_clock_seconds=10**9, iterations=100)
    )

    def run(_spec: ExperimentSpec, _sandbox_dir: Path, _tier_name: str) -> RunArtifacts:
        raise FactoryError("boom")

    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("oracle", "oracle", cost=5.0, runtime=10.0, kill=0.2),)),
        adapter_run_fn=run,
        budget=tracker,
        sandbox_root=tmp_path,
    )
    with pytest.raises(AdapterRunFailedErr):
        scheduler.run_next_tier(HYP)

    # The reservation was cancelled, so the full cap is still available.
    assert tracker.remaining(HYP).hypothesis.dollars == pytest.approx(10.0)


# --------------------------------------------------------------------------
# Construction-time validation (spec 017 §5.1).
# --------------------------------------------------------------------------


def test_empty_ladder_raises_ladder_empty() -> None:
    spec = _spec(_phase_a_ladder()).model_copy(update={"fidelity_ladder": ()})
    with pytest.raises(LadderEmpty):
        FidelityLadderScheduler(experiment=spec, adapter_run_fn=_adapter_returning({}))


def test_over_long_ladder_raises_tier_out_of_order() -> None:
    long_ladder = tuple(
        _tier(f"dry{i}", "dry_run", cost=0.0, runtime=1.0, kill=1.0) for i in range(9)
    )
    with pytest.raises(TierOutOfOrder, match="exceeds defensive cap"):
        FidelityLadderScheduler(
            experiment=_spec(long_ladder), adapter_run_fn=_adapter_returning({})
        )


def test_out_of_order_kinds_raise_tier_out_of_order() -> None:
    bad = (
        _tier("oracle", "oracle", cost=2.0, runtime=10.0, kill=0.2),
        _tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),  # cheaper after oracle
    )
    with pytest.raises(TierOutOfOrder, match="non-decreasing"):
        FidelityLadderScheduler(experiment=_spec(bad), adapter_run_fn=_adapter_returning({}))


def test_surrogate_tier_without_surrogate_seam_raises_in_dispatch_mode() -> None:
    """In dispatching mode (adapter_run_fn injected), a surrogate tier needs a seam."""
    with pytest.raises(TierOutOfOrder, match="surrogate tier"):
        FidelityLadderScheduler(
            experiment=_spec(_phase_a_ladder()),
            surrogate=None,
            adapter_run_fn=_adapter_returning({"dry_run": 0.5, "oracle": 0.1}),
        )


# --------------------------------------------------------------------------
# Cross-simulator dispatch (spec 017 §5.3).
# --------------------------------------------------------------------------


def test_cross_simulator_tier_dispatches_to_the_sibling_simulator(tmp_path: Path) -> None:
    """A CROSS_SIMULATOR tier runs the adapter against the resolved sibling simulator id."""
    seen_simulator_ids: list[str] = []

    def run(spec: ExperimentSpec, sandbox_dir: Path, tier_name: str) -> RunArtifacts:
        seen_simulator_ids.append(str(spec.simulator_id))
        return _adapter_returning({"oracle": 0.1, "cross": 0.1})(spec, sandbox_dir, tier_name)

    ladder = (
        _tier("oracle", "oracle", cost=2.0, runtime=10.0, kill=0.2),
        _tier("cross", "cross_simulator", cost=3.0, runtime=20.0, kill=None),
    )
    scheduler = FidelityLadderScheduler(
        experiment=_spec(ladder),
        adapter_run_fn=run,
        sandbox_root=tmp_path,
        second_simulator_resolver=lambda _e: "sibling-sim",
    )
    scheduler.run_next_tier(HYP)  # oracle on primary
    scheduler.run_next_tier(HYP)  # cross_simulator on sibling

    assert seen_simulator_ids == ["primary", "sibling-sim"]


def test_cross_simulator_without_resolver_raises_tier_out_of_order(tmp_path: Path) -> None:
    ladder = (_tier("cross", "cross_simulator", cost=3.0, runtime=20.0, kill=None),)
    scheduler = FidelityLadderScheduler(
        experiment=_spec(ladder),
        adapter_run_fn=_adapter_returning({"cross": 0.1}),
        sandbox_root=tmp_path,
    )
    with pytest.raises(TierOutOfOrder, match="second_simulator_resolver"):
        scheduler.run_next_tier(HYP)


# --------------------------------------------------------------------------
# Telemetry (spec 017 §5.4): emits are safe no-ops until the namespace is opened.
# --------------------------------------------------------------------------


def test_run_next_tier_emits_without_raising_when_no_emitter_bound(tmp_path: Path) -> None:
    """The factory.fidelity.* emits resolve to a no-op (no active emitter) and never raise."""
    scheduler = FidelityLadderScheduler(
        experiment=_spec((_tier("dry_run", "dry_run", cost=0.0, runtime=1.0, kill=1.0),)),
        adapter_run_fn=_adapter_returning({"dry_run": 0.5}),
        sandbox_root=tmp_path,
    )
    result = scheduler.run_next_tier(HYP)  # emits tier_started + tier_promoted + ladder_complete
    assert isinstance(result, TierResult)
    assert result.promoted is True


def test_events_module_declares_the_spec_017_telemetry_suffixes() -> None:
    """events.py registers exactly the spec 017 §5.4 event names under factory.fidelity."""
    from factory.fidelity import events

    assert events.NAMESPACE == "factory.fidelity"
    assert set(events.REGISTERED_EVENTS) == {
        "tier_started",
        "tier_promoted",
        "tier_killed",
        "ladder_complete",
        "ladder_warning",
    }
