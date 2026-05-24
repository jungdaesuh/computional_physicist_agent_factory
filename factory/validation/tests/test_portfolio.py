"""Regression tests for the G4 validation portfolio runner."""

from __future__ import annotations

from factory.adapter.types import RunArtifacts
from factory.artifacts import HypothesisId
from factory.validation.portfolio import run_validation_portfolio

_ZERO_HASH = "0" * 64


def _run(*, metric: float = 1.0, residual: float = 1e-9, finite: bool = True) -> RunArtifacts:
    observables = {"iota": metric if finite else float("nan"), "success_metric": metric}
    return RunArtifacts(
        observables=observables,
        residuals={"solver_residual_norm": residual},
        diagnostics={"force_balance_residual": residual},
        sandbox_paths={},
        seed=1,
        fidelity_tier="oracle",
        simulator_version="ref-1.0",
        container_sha="sha256:ref",
        wall_clock_seconds=0.0,
        cost_usd=0.0,
        parent_experiment_hash=_ZERO_HASH,
    )


def test_well_formed_run_passes_and_reweights_when_no_secondary() -> None:
    """A converged single-simulator run passes; cross-sim is skipped and reweighted."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(),
        success_metric="iota",
    )
    assert result.overall_verdict == "pass"
    assert result.reweighted_for_missing_cross_sim is True
    by_name = {o.check_name: o for o in result.per_check_outcomes}
    assert by_name["conservation"].passed is True
    assert by_name["observable_finiteness"].passed is True
    assert by_name["cross_simulator"].skipped is True


def test_cross_simulator_disagreement_fails_the_portfolio() -> None:
    """A >tolerance disagreement between two simulators fails the portfolio."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(metric=1.0),
        success_metric="iota",
        secondary=_run(metric=1.05),
        secondary_simulator_id="sim_b",
        cross_sim_tolerance=1e-2,
    )
    assert result.overall_verdict == "fail"
    assert result.cross_simulator_comparison is not None
    assert result.cross_simulator_comparison.passed is False
    assert result.reweighted_for_missing_cross_sim is False


def test_nonfinite_observable_fails_the_portfolio() -> None:
    """A non-finite observable fails the numerical-sanity check."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(finite=False),
        success_metric="iota",
    )
    assert result.overall_verdict == "fail"
    by_name = {o.check_name: o for o in result.per_check_outcomes}
    assert by_name["observable_finiteness"].passed is False


def test_conservation_failure_fails_the_portfolio() -> None:
    """A conservation residual above tolerance fails the portfolio."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(residual=1.0),
        success_metric="iota",
        conservation_tolerance=1e-6,
    )
    assert result.overall_verdict == "fail"


def test_missing_force_balance_diagnostic_fails_conservation_loudly() -> None:
    """A run that emits no force_balance_residual fails conservation (not skipped)."""
    no_diagnostic = RunArtifacts(
        observables={"iota": 1.0},
        residuals={"solver_residual_norm": 1e-9},
        diagnostics={},  # the conservation diagnostic is absent
        sandbox_paths={},
        seed=1,
        fidelity_tier="oracle",
        simulator_version="ref-1.0",
        container_sha="sha256:ref",
        wall_clock_seconds=0.0,
        cost_usd=0.0,
        parent_experiment_hash=_ZERO_HASH,
    )

    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=no_diagnostic,
        success_metric="iota",
    )

    assert result.overall_verdict == "fail"
    conservation = {o.check_name: o for o in result.per_check_outcomes}["conservation"]
    # The missing diagnostic is a graded failure, NOT a silent skip.
    assert conservation.passed is False
    assert conservation.skipped is False
    assert conservation.rationale is not None
    assert "force_balance_residual" in conservation.rationale


def test_cross_simulator_agreement_records_a_passing_comparison() -> None:
    """Two agreeing simulators record a passing CrossSimulatorComparison and pass overall."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(metric=1.0),
        success_metric="iota",
        secondary=_run(metric=1.001),  # within the 1e-2 relative tolerance
        secondary_simulator_id="sim_b",
        cross_sim_tolerance=1e-2,
    )

    assert result.overall_verdict == "pass"
    assert result.reweighted_for_missing_cross_sim is False
    comparison = result.cross_simulator_comparison
    assert comparison is not None
    assert comparison.passed is True
    assert comparison.paired_simulator_id == "sim_b"
    assert comparison.observable == "iota"
    # The graded cross-simulator residual is surfaced for diagnostics.
    assert result.residuals["cross_simulator"] == comparison.delta


def test_secondary_present_but_primary_missing_metric_skips_without_reweighting() -> None:
    """When the primary lacks the success metric, cross-sim is skipped but NOT reweighted.

    Reweighting is reserved for the honest "no secondary backend at all" path; a
    secondary that simply cannot be compared must not silently shift the verdict.
    """
    primary_without_metric = RunArtifacts(
        observables={"some_other_observable": 1.0},
        residuals={"solver_residual_norm": 1e-9},
        diagnostics={"force_balance_residual": 1e-9},
        sandbox_paths={},
        seed=1,
        fidelity_tier="oracle",
        simulator_version="ref-1.0",
        container_sha="sha256:ref",
        wall_clock_seconds=0.0,
        cost_usd=0.0,
        parent_experiment_hash=_ZERO_HASH,
    )

    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=primary_without_metric,
        success_metric="iota",
        secondary=_run(metric=1.0),
        secondary_simulator_id="sim_b",
    )

    cross = {o.check_name: o for o in result.per_check_outcomes}["cross_simulator"]
    assert cross.skipped is True
    assert result.cross_simulator_comparison is None
    # A secondary WAS supplied, so the honest "missing cross-sim" reweight flag stays false.
    assert result.reweighted_for_missing_cross_sim is False


def test_passing_portfolio_emits_self_consistent_provenance() -> None:
    """The emitted ValidationResult carries a hash that verifies against its content."""
    result = run_validation_portfolio(
        hypothesis_id=HypothesisId("h"),
        experiment_spec_hash=_ZERO_HASH,
        primary=_run(),
        success_metric="iota",
    )

    result.verify_self()
    # The verdict literal only ever resolves to pass/fail in this runner.
    assert result.overall_verdict in {"pass", "fail"}
