# refinement.py — Check 3: refinement / Richardson convergence (spec 009 §5.3).
#
# Consumes `refinement_grid_values` (a {grid-scale h -> metric} map the adapter
# populates, >=2 entries). 2 grids: relative-difference gate. >=3 grids: a
# monotonic-convergence R gate, then variable-ratio observed-order p_obs and
# Richardson extrapolation with the ACTUAL fine-grid ratio r = h_mid/h_fine (never
# a hardcoded 2), compared against the claimed value. Non-monotonic R falls back to
# the 2-grid test and records that Richardson did NOT run. No tier + required ->
# RefinementInconsistent(reason=no_refinement_run_supplied).

from __future__ import annotations

import math
import time

from factory.artifacts import CheckId, CheckOutcome
from factory.validation.checks.common import (
    DetailValue,
    ToleranceKind,
    effective_tolerance,
    make_outcome,
)
from factory.validation.config import PortfolioConfig


def check_refinement(
    refinement_grid_values: dict[float, float],
    claimed_value: float,
    config: PortfolioConfig,
    *,
    reweighted: bool = False,
) -> CheckOutcome:
    """Grade grid-refinement consistency; emit the full diagnostic table.

    `claimed_value` is the candidate's pre-registered metric value (the claim
    Richardson is checked against). `reweighted` halves the tolerance factor when
    cross-sim was missing (§5.8.3); the actually-used tolerance is recorded."""
    started = time.perf_counter()
    base_factor = config.richardson_tolerance_factor / 2.0 if reweighted else (
        config.richardson_tolerance_factor
    )
    tol_factor, floored = effective_tolerance(base_factor, config.precision_floor)

    if not config.refinement_required and len(refinement_grid_values) < 2:
        return make_outcome(
            check_id=CheckId.REFINEMENT,
            passed=True,
            skipped=True,
            skipped_reason="refinement_not_required_for_domain",
            duration_seconds=time.perf_counter() - started,
            details={"grid_count": len(refinement_grid_values)},
        )
    if len(refinement_grid_values) < 2:
        return _fail(
            started,
            tol_factor,
            reason="no_refinement_run_supplied",
            details={"grid_count": len(refinement_grid_values)},
            reweighted=reweighted,
            floored=floored,
        )

    # Sort finest (smallest h) first.
    ordered = sorted(refinement_grid_values.items(), key=lambda kv: kv[0])
    details: dict[str, DetailValue] = {
        "grid_count": len(ordered),
        "richardson_tolerance_factor": tol_factor,
        "reweighted_for_missing_cross_sim": reweighted,
        "precision_floor_applied": floored,
    }
    for grid_h, value in ordered:
        details[f"grid.{grid_h:.6g}"] = value

    if len(ordered) == 2:
        return _two_grid(started, ordered, tol_factor, config, details)
    return _richardson(started, ordered, claimed_value, config, tol_factor, details)


def _two_grid(
    started: float,
    ordered: list[tuple[float, float]],
    tol_factor: float,
    config: PortfolioConfig,
    details: dict[str, DetailValue],
) -> CheckOutcome:
    """Difference between the two finest grids vs the tolerance factor.

    Near-zero finest value -> absolute difference (relative is undefined as the
    quantity converges to zero); otherwise relative."""
    (_, f_fine), (_, f_coarse) = ordered[0], ordered[-1]
    kind: ToleranceKind
    if abs(f_fine) < config.near_zero_threshold:
        delta = abs(f_fine - f_coarse)
        kind = "absolute"
    else:
        delta = abs(f_fine - f_coarse) / max(abs(f_fine), config.precision_floor)
        kind = "relative"
    passed = delta <= tol_factor
    if "mode" not in details:
        details["mode"] = "two_grid_relative"
    details["dispersion_branch"] = kind
    details["grid_difference"] = delta
    return make_outcome(
        check_id=CheckId.REFINEMENT,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        residual=delta,
        tolerance=tol_factor,
        tolerance_kind=kind,
        observed=delta,
        threshold=tol_factor,
        details=details,
        error_class=None if passed else "RefinementInconsistent",
    )


def _richardson(
    started: float,
    ordered: list[tuple[float, float]],
    claimed_value: float,
    config: PortfolioConfig,
    tol_factor: float,
    details: dict[str, DetailValue],
) -> CheckOutcome:
    """3+ grids: monotonicity R gate, variable-ratio p_obs, claim comparison."""
    (h_fine, f_fine), (h_mid, f_mid), (h_coarse, f_coarse) = ordered[0], ordered[1], ordered[2]

    denom_r = f_coarse - f_mid
    if denom_r == 0.0:
        # Coarse and mid coincide: cannot form R or p_obs; fall back to 2-grid.
        details["reason"] = "richardson_not_applicable_non_monotonic"
        details["R"] = 0.0
        return _two_grid(started, ordered, tol_factor, config, details)

    r_ratio = (f_mid - f_fine) / denom_r
    details["R"] = r_ratio
    monotonic = config.richardson_monotonicity_r_lo < r_ratio < config.richardson_monotonicity_r_hi
    if not monotonic:
        # Richardson is only meaningful for a monotonically-converging sequence.
        details["reason"] = "richardson_not_applicable_non_monotonic"
        details["mode"] = "two_grid_fallback_non_monotonic"
        return _two_grid(started, ordered, tol_factor, config, details)

    # Observed order with the ACTUAL coarse->mid ratio (correct for variable ratios).
    r_cm = h_coarse / h_mid
    ratio_arg = (f_coarse - f_mid) / (f_mid - f_fine)
    if ratio_arg <= 0.0 or r_cm <= 1.0:
        details["reason"] = "richardson_not_applicable_non_monotonic"
        details["mode"] = "two_grid_fallback_non_monotonic"
        return _two_grid(started, ordered, tol_factor, config, details)
    p_obs = math.log(ratio_arg) / math.log(r_cm)

    # Extrapolate with the actual fine-grid ratio r = h_mid / h_fine (NOT 2).
    r_mf = h_mid / h_fine
    f_extrap = f_fine + (f_fine - f_mid) / (r_mf**p_obs - 1.0)

    gap, branch, kind = _claim_gap(claimed_value, f_extrap, config)
    passed = gap <= tol_factor
    order_warning = abs(p_obs - config.richardson_required_order)

    details["mode"] = "richardson"
    details["dispersion_branch"] = branch
    details["observed_order"] = p_obs
    details["expected_order"] = config.richardson_required_order
    details["order_warning"] = order_warning
    details["refinement_ratio"] = r_mf
    details["extrapolated_value"] = f_extrap
    details["claim_value"] = claimed_value
    details["extrapolation_gap"] = gap
    details["richardson_ran"] = True

    return make_outcome(
        check_id=CheckId.REFINEMENT,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        residual=gap,
        tolerance=tol_factor,
        tolerance_kind=kind,
        observed=gap,
        threshold=tol_factor,
        details=details,
        error_class=None if passed else "RefinementInconsistent",
    )


def _claim_gap(
    claimed: float, extrap: float, config: PortfolioConfig
) -> tuple[float, str, ToleranceKind]:
    """Gap of the claim vs the extrapolated continuum value.

    Relative comparison is undefined for a quantity that legitimately converges to
    zero (e.g. an energy drift). Mirroring the statistical near-zero rule (§5.7.3),
    when |claim| < near_zero_threshold the gap is ABSOLUTE; otherwise relative."""
    if abs(claimed) < config.near_zero_threshold:
        return abs(claimed - extrap), "absolute", "absolute"
    gap = abs(claimed - extrap) / max(abs(claimed), config.precision_floor)
    return gap, "relative", "relative"


def _fail(
    started: float,
    tol_factor: float,
    *,
    reason: str,
    details: dict[str, DetailValue],
    reweighted: bool,
    floored: bool,
) -> CheckOutcome:
    details["reason"] = reason
    details["richardson_tolerance_factor"] = tol_factor
    details["reweighted_for_missing_cross_sim"] = reweighted
    details["precision_floor_applied"] = floored
    return make_outcome(
        check_id=CheckId.REFINEMENT,
        passed=False,
        duration_seconds=time.perf_counter() - started,
        tolerance=tol_factor,
        details=details,
        error_class="RefinementInconsistent",
    )


__all__ = ["check_refinement"]
