# conservation.py — Check 1: conservation / invariants (spec 009 §5.1).
#
# Reads `diagnostics["conservation_diagnostics"]` (a per-invariant residual map
# the adapter populates — W2 §3.1) and grades each declared
# `ConservationTolerance` entry. `absolute` uses |raw|; `relative` divides by the
# per-invariant reference scale `diagnostics["<invariant>_reference"]`. A missing
# required diagnostic is a HARD fail (ConservationViolated, reason=diagnostic_missing)
# — the adapter must emit it; the validator never invents physics or silently passes.

from __future__ import annotations

import time

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CheckOutcome, ConservationTolerance
from factory.validation.checks.common import (
    DetailValue,
    diagnostic_mapping,
    effective_tolerance,
    make_outcome,
    require_diagnostic_float,
)
from factory.validation.config import PortfolioConfig

_CONSERVATION_KEY = "conservation_diagnostics"


def check_conservation(artifacts: RunArtifacts, config: PortfolioConfig) -> CheckOutcome:
    """Grade every declared conservation invariant against its floored tolerance.

    The per-invariant table is recorded in `details` even on PASS, so triage is
    one read away (runbook §2.3.1)."""
    started = time.perf_counter()
    table = diagnostic_mapping(artifacts, _CONSERVATION_KEY, check="conservation")

    details: dict[str, DetailValue] = {}
    any_floor = False
    worst_residual = 0.0
    all_passed = True
    missing: list[str] = []

    for entry in config.conservation_tolerances:
        eff_tol, floored = effective_tolerance(entry.threshold, config.precision_floor)
        any_floor = any_floor or floored
        if entry.invariant not in table:
            # A required invariant the adapter did not emit: hard fail, not a skip.
            missing.append(entry.invariant)
            all_passed = False
            details[f"{entry.invariant}.missing"] = True
            continue
        raw = table[entry.invariant]
        residual = _residual_under_test(artifacts, entry, raw, config)
        passed = residual <= eff_tol
        all_passed = all_passed and passed
        worst_residual = max(worst_residual, residual)
        details[f"{entry.invariant}.raw"] = raw
        details[f"{entry.invariant}.kind"] = entry.kind
        details[f"{entry.invariant}.residual"] = residual
        details[f"{entry.invariant}.tolerance"] = eff_tol
        details[f"{entry.invariant}.passed"] = passed

    details["precision_floor_applied"] = any_floor
    rationale: str | None = None
    error_class: str | None = None
    if missing:
        rationale = f"required conservation diagnostics absent: {sorted(missing)}"
        error_class = "ConservationViolated"
        details["reason"] = "diagnostic_missing"
    elif not all_passed:
        error_class = "ConservationViolated"

    return make_outcome(
        check_id=CheckId.CONSERVATION,
        passed=all_passed,
        duration_seconds=time.perf_counter() - started,
        residual=worst_residual,
        tolerance=config.precision_floor if not config.conservation_tolerances else None,
        details=details,
        error_class=error_class,
        rationale=rationale,
    )


def _residual_under_test(
    artifacts: RunArtifacts,
    entry: ConservationTolerance,
    raw: float,
    config: PortfolioConfig,
) -> float:
    """Absolute uses |raw|; relative divides by the floored per-invariant reference."""
    if entry.kind == "absolute":
        return abs(raw)
    reference = require_diagnostic_float(
        artifacts, f"{entry.invariant}_reference", check="conservation"
    )
    return abs(raw) / max(abs(reference), config.precision_floor)


__all__ = ["check_conservation"]
