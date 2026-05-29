"""Gate-outcome mapping (spec 009 §5.11): the only place `inconclusive` is introduced.

`gate_outcome_for` is the SSOT W4 wires spec 003's G4 to call. PASS -> pass.
FAIL -> inconclusive ONLY when no secondary was available AND refinement+symmetry
did not disambiguate; otherwise FAIL -> fail."""

from __future__ import annotations

from datetime import UTC, datetime

from factory.artifacts import (
    CheckId,
    CheckOutcome,
    CrossSimComparison,
    SimulatorId,
    ValidationResult,
    ValidationVerdict,
)
from factory.validation.portfolio import gate_outcome_for

_ZERO = "0" * 64


def _outcome(check_id: CheckId, passed: bool) -> CheckOutcome:
    return CheckOutcome(
        check_name=check_id.value,
        passed=passed,
        residual=None,
        tolerance=None,
        skipped=False,
        rationale=None,
        check_id=check_id,
    )


def _result(
    *,
    verdict: ValidationVerdict,
    secondary: bool,
    refinement_passed: bool,
    symmetry_passed: bool,
) -> ValidationResult:
    # For a FAIL verdict the model validator requires at least one failing non-skipped
    # check; conservation carries that failure so refinement/symmetry can vary freely.
    def _passed(cid: CheckId) -> bool:
        if cid is CheckId.REFINEMENT:
            return refinement_passed
        if cid is CheckId.SYMMETRY_HOLDOUT:
            return symmetry_passed
        if cid is CheckId.CONSERVATION:
            return verdict is ValidationVerdict.PASS
        return True

    outcomes = tuple(_outcome(cid, _passed(cid)) for cid in CheckId)
    comparison = CrossSimComparison(
        primary_simulator_id=SimulatorId("primary"),
        secondary_simulator_id=SimulatorId("secondary") if secondary else None,
        primary_value=1.0,
        secondary_value=1.0 if secondary else None,
        tolerance=1e-3 if secondary else None,
        tolerance_kind="relative" if secondary else None,
        agreement=True if secondary else None,
        equivalence_map_version="map-v1",
    )
    return ValidationResult(
        artifact_type="ValidationResult",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO,
        hypothesis_id="hyp-1",  # type: ignore[arg-type]
        experiment_spec_hash=_ZERO,
        per_check_outcomes=outcomes,
        residuals={},
        tolerances={},
        cross_simulator_comparison=None,
        reweighted_for_missing_cross_sim=not secondary,
        overall_verdict="pass" if verdict is ValidationVerdict.PASS else "fail",
        input_hashes_used=(_ZERO,),
        verdict=verdict,
        cross_sim_comparison=comparison,
    )


def test_pass_maps_to_pass() -> None:
    result = _result(
        verdict=ValidationVerdict.PASS, secondary=True, refinement_passed=True, symmetry_passed=True
    )
    assert gate_outcome_for(result) == "pass"


def test_fail_with_secondary_maps_to_fail() -> None:
    """A FAIL with a secondary present is a hard fail (disagreement was elsewhere)."""
    result = _result(
        verdict=ValidationVerdict.FAIL,
        secondary=True,
        refinement_passed=True,
        symmetry_passed=True,
    )
    assert gate_outcome_for(result) == "fail"


def test_fail_no_secondary_but_refinement_and_symmetry_pass_maps_to_fail() -> None:
    """No secondary but refinement+symmetry disambiguated -> the FAIL stands."""
    result = _result(
        verdict=ValidationVerdict.FAIL,
        secondary=False,
        refinement_passed=True,
        symmetry_passed=True,
    )
    assert gate_outcome_for(result) == "fail"


def test_fail_no_secondary_and_refinement_failed_maps_to_inconclusive() -> None:
    """No secondary AND refinement/symmetry did not disambiguate -> inconclusive."""
    result = _result(
        verdict=ValidationVerdict.FAIL,
        secondary=False,
        refinement_passed=False,
        symmetry_passed=True,
    )
    assert gate_outcome_for(result) == "inconclusive"
