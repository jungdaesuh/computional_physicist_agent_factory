# convergence.py — Check 2: numerical convergence (spec 009 §5.2).
#
# A solver may claim success while its residual norm exceeds tolerance, or peg its
# iteration cap. Both sub-checks must pass: residual_norm <= tolerance AND
# iterations_used <= max_iter_fraction * iteration_cap. The iter-cap-pegged flag is
# recorded in details (a convergence-QUALITY signal, not just a budget signal).

from __future__ import annotations

import time

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.common import (
    DetailValue,
    effective_tolerance,
    make_outcome,
    require_diagnostic_float,
)
from factory.validation.config import PortfolioConfig

_RESIDUAL_KEY = "solver_residual_norm"
_ITER_USED_KEY = "solver_iterations_used"
_ITER_CAP_KEY = "solver_iteration_cap"


def check_convergence(artifacts: RunArtifacts, config: PortfolioConfig) -> CheckOutcome:
    """Grade the solver residual and iteration budget (both must pass)."""
    started = time.perf_counter()

    if _RESIDUAL_KEY not in artifacts.residuals:
        raise KeyError(f"convergence: required residual {_RESIDUAL_KEY!r} absent")
    residual_norm = artifacts.residuals[_RESIDUAL_KEY]
    iterations_used = require_diagnostic_float(artifacts, _ITER_USED_KEY, check="convergence")
    iteration_cap = require_diagnostic_float(artifacts, _ITER_CAP_KEY, check="convergence")

    eff_tol, floored = effective_tolerance(config.solver_residual_tolerance, config.precision_floor)
    residual_passed = residual_norm <= eff_tol
    iter_budget = config.solver_max_iter_fraction * iteration_cap
    iter_passed = iterations_used <= iter_budget
    iter_cap_pegged = iteration_cap > 0 and iterations_used >= iteration_cap

    passed = residual_passed and iter_passed
    details: dict[str, DetailValue] = {
        "residual_norm": residual_norm,
        "residual_tolerance": eff_tol,
        "residual_passed": residual_passed,
        "iterations_used": int(iterations_used),
        "iteration_cap": int(iteration_cap),
        "iter_budget": iter_budget,
        "iter_budget_passed": iter_passed,
        "iter_cap_pegged": iter_cap_pegged,
        "precision_floor_applied": floored,
    }
    error_class = None if passed else "ConvergenceFailed"

    return make_outcome(
        check_id=CheckId.CONVERGENCE,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        residual=residual_norm,
        tolerance=eff_tol,
        tolerance_kind="absolute",
        observed=residual_norm,
        threshold=eff_tol,
        details=details,
        error_class=error_class,
    )


__all__ = ["check_convergence"]
