# cfl.py — Check 4: CFL / temporal stability (spec 009 §5.4).
#
# Time-dependent simulators must satisfy cfl_number = dt*v_max/dx_min <= cfl_max,
# else the solver produces numbers that look converged but are physically
# meaningless. Time-independent (equilibrium) codes skip with an explicit reason
# (does NOT count toward FAIL). Dispatch is on the adapter's `time_dependent`
# attribute (the SSOT applicability signal — W2 §3.1), never ExperimentSpec. A
# missing CFL diagnostic on a time-dependent code is a LOUD CFLViolated.

from __future__ import annotations

import time

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.common import DetailValue, make_outcome, require_diagnostic_float
from factory.validation.config import PortfolioConfig

_EQUILIBRIUM_REASON = "time_independent_equilibrium_code"


def check_cfl(
    artifacts: RunArtifacts,
    config: PortfolioConfig,
    *,
    time_dependent: bool,
) -> CheckOutcome:
    """Grade the CFL number for a time-dependent code; skip equilibrium codes."""
    started = time.perf_counter()

    if not time_dependent:
        return make_outcome(
            check_id=CheckId.CFL,
            passed=True,
            skipped=True,
            skipped_reason=_EQUILIBRIUM_REASON,
            duration_seconds=time.perf_counter() - started,
            details={"time_dependent": False},
        )

    dt_key, dx_key, v_key = config.cfl_diagnostic_keys
    dt = require_diagnostic_float(artifacts, dt_key, check="cfl")
    dx_min = require_diagnostic_float(artifacts, dx_key, check="cfl")
    v_max = require_diagnostic_float(artifacts, v_key, check="cfl")

    cfl_number = dt * v_max / max(dx_min, config.precision_floor)
    passed = cfl_number <= config.cfl_max
    details: dict[str, DetailValue] = {
        "time_dependent": True,
        "dt": dt,
        "dx_min": dx_min,
        "v_max": v_max,
        "cfl_number": cfl_number,
        "cfl_max": config.cfl_max,
    }
    return make_outcome(
        check_id=CheckId.CFL,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        residual=cfl_number,
        tolerance=config.cfl_max,
        tolerance_kind="absolute",
        observed=cfl_number,
        threshold=config.cfl_max,
        details=details,
        error_class=None if passed else "CFLViolated",
    )


__all__ = ["check_cfl"]
