# cross_simulator.py — Check 8: cross-simulator agreement (spec 009 §5.8).
#
# The strongest single defense against simulator-specific bugs. It ACTUALLY
# re-runs the candidate's pre-registered metric on a sibling simulator (found via
# the catalog `cross_simulator_equivalence_map`) and compares per the pair's
# `tolerance_kind` (absolute / relative / mixed=ASME V&V 20 max-rule). When no
# sibling exists: require -> immediate FAIL (reason=secondary_unavailable_and_required);
# else reweight refinement+symmetry (handled by the orchestrator) and record the
# comparison as unavailable. `CrossSimComparison` is populated REGARDLESS, with the
# catalog version_hash so a map change re-litigates (spec 012).

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

from factory.artifacts import (
    CheckId,
    CheckOutcome,
    CrossSimComparison,
    SimulatorId,
)
from factory.validation.checks.common import (
    DetailValue,
    ToleranceKind,
    effective_tolerance,
    make_outcome,
)
from factory.validation.config import PortfolioConfig


@dataclass(frozen=True)
class SecondaryRun:
    """The sibling simulator id + its computed value of the SAME metric."""

    secondary_simulator_id: str
    secondary_value: float
    tolerance: float
    tolerance_kind: ToleranceKind
    tolerance_relative: float | None = None
    tolerance_absolute: float | None = None


class CrossSimulatorRunner(Protocol):
    """Re-executes the candidate's metric on the lowest-cost sibling simulator.

    Returns None when no sibling exists for the observable. The production
    implementation queries the catalog equivalence map + Selector + adapter; tests
    inject a deterministic stub. This is the architectural seam that keeps the
    portfolio decoupled from the (expensive) secondary solve."""

    def run_secondary(
        self,
        *,
        primary_simulator_id: str,
        observable: str,
    ) -> SecondaryRun | None: ...


@dataclass(frozen=True)
class CrossSimulatorResult:
    """The outcome, the rich comparison, and whether a secondary actually ran."""

    outcome: CheckOutcome
    comparison: CrossSimComparison
    secondary_available: bool


def check_cross_simulator(
    *,
    runner: CrossSimulatorRunner,
    primary_simulator_id: str,
    observable: str,
    primary_value: float,
    equivalence_map_version: str,
    config: PortfolioConfig,
) -> CrossSimulatorResult:
    """Run the sibling, compare per the equivalence pair's tolerance kind."""
    started = time.perf_counter()
    secondary = runner.run_secondary(
        primary_simulator_id=primary_simulator_id, observable=observable
    )

    if secondary is None:
        return _unavailable(
            started, primary_simulator_id, primary_value, equivalence_map_version, config
        )

    delta = abs(primary_value - secondary.secondary_value)
    threshold = _threshold(secondary, primary_value, config)
    agreement = delta <= threshold
    details: dict[str, DetailValue] = {
        "primary_simulator_id": primary_simulator_id,
        "secondary_simulator_id": secondary.secondary_simulator_id,
        "primary_value": primary_value,
        "secondary_value": secondary.secondary_value,
        "delta": delta,
        "comparison_kind": secondary.tolerance_kind,
        "threshold": threshold,
        "equivalence_map_version": equivalence_map_version,
    }
    if secondary.tolerance_kind == "relative":
        details["relative_difference"] = delta / max(abs(primary_value), config.precision_floor)

    comparison = CrossSimComparison(
        primary_simulator_id=SimulatorId(primary_simulator_id),
        secondary_simulator_id=SimulatorId(secondary.secondary_simulator_id),
        primary_value=primary_value,
        secondary_value=secondary.secondary_value,
        tolerance=threshold,
        tolerance_kind=secondary.tolerance_kind,
        agreement=agreement,
        equivalence_map_version=equivalence_map_version,
    )
    outcome = make_outcome(
        check_id=CheckId.CROSS_SIMULATOR,
        passed=agreement,
        duration_seconds=time.perf_counter() - started,
        residual=delta,
        tolerance=threshold,
        tolerance_kind=secondary.tolerance_kind,
        tolerance_relative=secondary.tolerance_relative,
        tolerance_absolute=secondary.tolerance_absolute,
        observed=secondary.secondary_value,
        expected=primary_value,
        threshold=threshold,
        details=details,
        error_class=None if agreement else "CrossSimulatorDisagreement",
    )
    return CrossSimulatorResult(outcome=outcome, comparison=comparison, secondary_available=True)


def _threshold(secondary: SecondaryRun, primary_value: float, config: PortfolioConfig) -> float:
    """Per FIX_PLAN §15.6: absolute floored; relative scales |primary|; mixed = max-rule."""
    if secondary.tolerance_kind == "absolute":
        floor_value = secondary.tolerance_absolute or secondary.tolerance
        eff, _ = effective_tolerance(floor_value, config.precision_floor)
        return eff
    if secondary.tolerance_kind == "relative":
        rel = secondary.tolerance_relative or secondary.tolerance
        return rel * abs(primary_value)
    # mixed (ASME V&V 20): max(relative*|primary|, absolute) — both scalars required.
    if secondary.tolerance_relative is None or secondary.tolerance_absolute is None:
        # A mixed pair without both scalars is a config defect: fall back to the
        # single tolerance as an absolute bound (loud-by-comparison, never silent pass).
        eff, _ = effective_tolerance(secondary.tolerance, config.precision_floor)
        return eff
    return max(
        secondary.tolerance_relative * abs(primary_value),
        secondary.tolerance_absolute,
    )


def _unavailable(
    started: float,
    primary_simulator_id: str,
    primary_value: float,
    equivalence_map_version: str,
    config: PortfolioConfig,
) -> CrossSimulatorResult:
    """No sibling: required -> FAIL; else record unavailable (orchestrator reweights)."""
    comparison = CrossSimComparison(
        primary_simulator_id=SimulatorId(primary_simulator_id),
        secondary_simulator_id=None,
        primary_value=primary_value,
        secondary_value=None,
        tolerance=None,
        tolerance_kind=None,
        agreement=None,
        equivalence_map_version=equivalence_map_version,
    )
    if config.require_cross_simulator:
        details: dict[str, DetailValue] = {
            "reason": "secondary_unavailable_and_required",
            "primary_simulator_id": primary_simulator_id,
            "equivalence_map_version": equivalence_map_version,
        }
        outcome = make_outcome(
            check_id=CheckId.CROSS_SIMULATOR,
            passed=False,
            duration_seconds=time.perf_counter() - started,
            details=details,
            error_class="CrossSimulatorDisagreement",
        )
        return CrossSimulatorResult(
            outcome=outcome, comparison=comparison, secondary_available=False
        )

    outcome = make_outcome(
        check_id=CheckId.CROSS_SIMULATOR,
        passed=True,
        skipped=True,
        skipped_reason="no_secondary_simulator_available",
        duration_seconds=time.perf_counter() - started,
        details={
            "primary_simulator_id": primary_simulator_id,
            "equivalence_map_version": equivalence_map_version,
        },
    )
    return CrossSimulatorResult(outcome=outcome, comparison=comparison, secondary_available=False)


__all__ = [
    "CrossSimulatorResult",
    "CrossSimulatorRunner",
    "SecondaryRun",
    "check_cross_simulator",
]
