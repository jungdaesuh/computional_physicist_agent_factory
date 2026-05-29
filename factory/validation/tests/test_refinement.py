"""Refinement / Richardson check (spec 009 §5.3): variable-ratio, monotonicity, fallback."""

from __future__ import annotations

from factory.validation.checks.refinement import check_refinement
from factory.validation.config import load_domain_config

_CFG = load_domain_config("plasma-fieldline")


def test_three_grid_richardson_agreement_passes_variable_ratio() -> None:
    """A 3-grid 2nd-order series f(h)=1 + h^2 extrapolates to the claim 1.0 and passes.

    The ratios are non-uniform (h=0.01, 0.03, 0.09 -> ratio 3) so the variable-ratio
    p_obs / r=h_mid/h_fine path is exercised, not a hardcoded factor of 2."""
    grid = {0.01: 1.0 + 0.01**2, 0.03: 1.0 + 0.03**2, 0.09: 1.0 + 0.09**2}
    outcome = check_refinement(grid, 1.0, _CFG)
    assert outcome.passed is True
    assert outcome.details["mode"] == "richardson"
    assert outcome.details["richardson_ran"] is True
    assert abs(float(outcome.details["observed_order"]) - 2.0) < 1e-6
    assert abs(float(outcome.details["refinement_ratio"]) - 3.0) < 1e-6


def test_two_grid_disagreement_fails() -> None:
    """Two grids differing past the tolerance factor fail RefinementInconsistent."""
    grid = {0.01: 1.0, 0.16: 1.5}  # 50% relative difference >> 1e-3
    outcome = check_refinement(grid, 1.0, _CFG)
    assert outcome.passed is False
    assert outcome.error_class == "RefinementInconsistent"
    assert outcome.details["mode"] == "two_grid_relative"


def test_non_monotonic_r_falls_back_and_records_reason() -> None:
    """A non-monotonic sequence refuses Richardson and falls back to the 2-grid test."""
    # f_fine=1.0, f_mid=0.5, f_coarse=0.6 -> R=(0.5-1.0)/(0.6-0.5)=-5 (outside 0<R<1).
    grid = {0.01: 1.0, 0.04: 0.5, 0.16: 0.6}
    outcome = check_refinement(grid, 1.0, _CFG)
    assert outcome.details["reason"] == "richardson_not_applicable_non_monotonic"
    assert "richardson_ran" not in outcome.details


def test_wrong_order_warning_recorded_but_can_still_pass() -> None:
    """A 1st-order series (p_obs~1 vs required 2) records a large order_warning yet passes.

    The answer agrees with the extrapolation (gap within tolerance) even though the
    observed convergence order differs from the expected one (a warning, not a fail)."""
    grid = {0.01: 1.0 + 0.01, 0.03: 1.0 + 0.03, 0.09: 1.0 + 0.09}  # f(h)=1+h -> p_obs~1
    outcome = check_refinement(grid, 1.0, _CFG)
    assert outcome.passed is True
    assert float(outcome.details["order_warning"]) > 0.5


def test_no_refinement_tier_when_required_fails() -> None:
    """A required refinement with <2 grids fails reason=no_refinement_run_supplied."""
    outcome = check_refinement({0.01: 1.0}, 1.0, _CFG)
    assert outcome.passed is False
    assert outcome.details["reason"] == "no_refinement_run_supplied"


def test_reweighting_halves_the_tolerance_factor() -> None:
    """When cross-sim was missing, the tolerance factor is halved before comparison."""
    grid = {0.01: 0.999, 0.04: 0.984, 0.16: 0.94}
    base = check_refinement(grid, 1.0, _CFG, reweighted=False)
    tightened = check_refinement(grid, 1.0, _CFG, reweighted=True)
    assert tightened.tolerance is not None and base.tolerance is not None
    assert tightened.tolerance == base.tolerance / 2.0
    assert tightened.details["reweighted_for_missing_cross_sim"] is True
