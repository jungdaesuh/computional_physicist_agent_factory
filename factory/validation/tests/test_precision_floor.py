"""Finite-precision floor (spec 009 §5, FIX_PLAN §15.7): tolerances floored, flag recorded."""

from __future__ import annotations

from factory.validation.checks.common import effective_tolerance
from factory.validation.checks.convergence import check_convergence
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_floor_raises_a_below_floor_tolerance() -> None:
    """A prescribed tolerance below the floor is raised to the floor and flagged."""
    eff, applied = effective_tolerance(1e-30, 1e-15)
    assert eff == 1e-15
    assert applied is True


def test_floor_leaves_an_above_floor_tolerance_unchanged() -> None:
    """A prescribed tolerance above the floor is unchanged and not flagged."""
    eff, applied = effective_tolerance(1e-6, 1e-15)
    assert eff == 1e-6
    assert applied is False


def test_check_records_precision_floor_applied_flag() -> None:
    """A check run with an artificially tight residual tolerance floors it and records the flag."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing")
    cfg = load_domain_config("quantum-1d").model_copy(
        update={"solver_residual_tolerance": 1e-30, "precision_floor": 1e-3}
    )
    outcome = check_convergence(artifacts, cfg)
    assert outcome.details["precision_floor_applied"] is True
    assert outcome.tolerance == 1e-3
