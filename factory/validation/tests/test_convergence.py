"""Convergence check (spec 009 §5.2): residual-vs-tolerance + iter-cap-pegged warning."""

from __future__ import annotations

from factory.validation.checks.convergence import check_convergence
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_converged_run_passes() -> None:
    """The real quantum passing fixture's residual norm is within tolerance."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing")
    outcome = check_convergence(artifacts, load_domain_config("quantum-1d"))
    assert outcome.passed is True
    assert outcome.details["residual_passed"] is True


def test_high_residual_claiming_success_fails() -> None:
    """A residual norm above tolerance fails ConvergenceFailed even if iters are fine."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing").model_copy(
        update={"residuals": {"solver_residual_norm": 10.0}}
    )
    outcome = check_convergence(artifacts, load_domain_config("quantum-1d"))
    assert outcome.passed is False
    assert outcome.error_class == "ConvergenceFailed"
    assert outcome.details["residual_passed"] is False


def test_iter_cap_pegged_flag_is_surfaced() -> None:
    """A solver at its iteration cap raises the iter_cap_pegged diagnostic flag."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    outcome = check_convergence(artifacts, load_domain_config("classical-dynamics"))
    # The classical fixture runs iterations_used == iteration_cap (2048/2048).
    assert outcome.details["iter_cap_pegged"] is True
    # It still passes overall because the residual norm and budget fraction are satisfied.
    assert outcome.passed is True
