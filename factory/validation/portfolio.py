# portfolio.py — G4 Validation Portfolio runner (spec 009)
#
# Composes the module's orthogonal physics checks into a single ValidationResult
# over a candidate's RunArtifacts (spec 006). A package of orthogonal defenses:
# ANY single non-skipped check failing fails the portfolio (all checks still run
# for diagnostics — no first-failure abort). No LLM is ever called here; the
# portfolio is pure physics + statistics + hashing.

from __future__ import annotations

import datetime
import math
from datetime import UTC
from typing import Literal

from factory.adapter.types import RunArtifacts
from factory.artifacts import (
    ArtifactHash,
    CheckOutcome,
    CrossSimulatorComparison,
    HypothesisId,
    SimulatorId,
    ValidationResult,
)
from factory.validation.conservation import ConservationQuantity, check_conservation
from factory.validation.cross_sim import CrossSimulatorCheck, check_cross_simulator

_ZERO_HASH = "0" * 64


def run_validation_portfolio(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    primary: RunArtifacts,
    success_metric: str,
    secondary: RunArtifacts | None = None,
    secondary_simulator_id: str | None = None,
    conservation_tolerance: float = 1e-6,
    cross_sim_tolerance: float = 1e-2,
) -> ValidationResult:
    """Run the orthogonal G4 checks over ``primary`` and emit a ValidationResult.

    Args:
        hypothesis_id: Parent hypothesis under test.
        experiment_spec_hash: Provenance hash of the ExperimentSpec that produced the run.
        primary: RunArtifacts from the primary simulator (the oracle).
        success_metric: Observable name the hypothesis pre-registered.
        secondary: Optional RunArtifacts from a second simulator for cross-validation.
            When absent, the cross-simulator check is skipped and the portfolio is
            flagged ``reweighted_for_missing_cross_sim``.
        secondary_simulator_id: Simulator id of the secondary run (for provenance).
        conservation_tolerance: Absolute tolerance for the conservation residual.
        cross_sim_tolerance: Relative tolerance for the cross-simulator comparison.

    Returns:
        A ValidationResult with per-check outcomes, residuals, tolerances, the
        cross-simulator comparison (when run), and an overall pass/fail/inconclusive
        verdict.
    """
    outcomes: list[CheckOutcome] = []
    residuals: dict[str, float] = {}
    tolerances: dict[str, float] = {}

    # --- Check 1: conservation residual (force balance) ---
    force_balance = _as_float(primary.diagnostics.get("force_balance_residual"))
    if force_balance is None:
        outcomes.append(
            CheckOutcome(
                check_name="conservation",
                passed=False,
                residual=None,
                tolerance=conservation_tolerance,
                skipped=False,
                rationale="primary run emitted no force_balance_residual diagnostic",
            )
        )
    else:
        cons = check_conservation(
            ConservationQuantity(
                name="force_balance",
                initial_value=0.0,
                final_value=force_balance,
                tolerance=conservation_tolerance,
            )
        )
        residuals["conservation"] = cons.residual
        tolerances["conservation"] = cons.tolerance
        outcomes.append(
            CheckOutcome(
                check_name="conservation",
                passed=cons.passed,
                residual=cons.residual,
                tolerance=cons.tolerance,
                skipped=False,
                rationale=None,
            )
        )

    # --- Check 2: observable finiteness (numerical sanity) ---
    nonfinite = [k for k, v in primary.observables.items() if not math.isfinite(v)]
    outcomes.append(
        CheckOutcome(
            check_name="observable_finiteness",
            passed=not nonfinite,
            residual=float(len(nonfinite)),
            tolerance=0.0,
            skipped=False,
            rationale=None if not nonfinite else f"non-finite observables: {sorted(nonfinite)}",
        )
    )

    # --- Check 3: cross-simulator agreement (when a second backend is available) ---
    cross_comparison: CrossSimulatorComparison | None = None
    reweighted = False
    primary_value = _as_float(primary.observables.get(success_metric))
    if secondary is None or primary_value is None:
        reweighted = secondary is None
        outcomes.append(
            CheckOutcome(
                check_name="cross_simulator",
                passed=True,
                residual=None,
                tolerance=cross_sim_tolerance,
                skipped=True,
                rationale=(
                    "no secondary simulator available; weight shifted to other checks"
                    if secondary is None
                    else f"primary run missing observable {success_metric!r}"
                ),
            )
        )
    else:
        secondary_value = _as_float(secondary.observables.get(success_metric))
        if secondary_value is None:
            outcomes.append(
                CheckOutcome(
                    check_name="cross_simulator",
                    passed=True,
                    residual=None,
                    tolerance=cross_sim_tolerance,
                    skipped=True,
                    rationale=f"secondary run missing observable {success_metric!r}",
                )
            )
        else:
            xsim = check_cross_simulator(
                CrossSimulatorCheck(
                    observable=success_metric,
                    primary_value=primary_value,
                    secondary_value=secondary_value,
                    tolerance=cross_sim_tolerance,
                    tolerance_kind="relative",
                )
            )
            residuals["cross_simulator"] = xsim.delta
            tolerances["cross_simulator"] = xsim.tolerance
            cross_comparison = CrossSimulatorComparison(
                paired_simulator_id=SimulatorId(secondary_simulator_id or "secondary"),
                observable=success_metric,
                delta=xsim.delta,
                tolerance=xsim.tolerance,
                tolerance_kind="relative",
                passed=xsim.passed,
            )
            outcomes.append(
                CheckOutcome(
                    check_name="cross_simulator",
                    passed=xsim.passed,
                    residual=xsim.delta,
                    tolerance=xsim.tolerance,
                    skipped=False,
                    rationale=None,
                )
            )

    # Verdict: any non-skipped failure fails the portfolio.
    graded = [o for o in outcomes if not o.skipped]
    overall: Literal["pass", "fail", "inconclusive"] = (
        "pass" if all(o.passed for o in graded) else "fail"
    )

    input_hashes: tuple[ArtifactHash, ...] = (primary.parent_experiment_hash,)
    if secondary is not None:
        input_hashes = (*input_hashes, secondary.parent_experiment_hash)

    result = ValidationResult(
        artifact_type="ValidationResult",
        created_at=datetime.datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        per_check_outcomes=tuple(outcomes),
        residuals=residuals,
        tolerances=tolerances,
        cross_simulator_comparison=cross_comparison,
        reweighted_for_missing_cross_sim=reweighted,
        overall_verdict=overall,
        input_hashes_used=input_hashes,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


def _as_float(value: object) -> float | None:
    """Coerce an adapter diagnostic/observable to float, or None when not numeric."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


__all__ = ["run_validation_portfolio"]
