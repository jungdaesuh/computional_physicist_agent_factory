"""Public-API behavioral tests for ``factory.validation.api``.

Covers the deterministic check primitives the portfolio composes — conservation,
cross-simulator tolerance policies, and Richardson extrapolation / limiting cases —
which callers reach through ``factory.validation.api``. Assertions are on observable
numeric outcomes.
"""

from __future__ import annotations

from factory.validation.api import (
    ConservationQuantity,
    CrossSimulatorCheck,
    check_conservation,
    check_cross_simulator,
    describe_contract,
    limit_case_passes,
    richardson_extrapolate,
)


def test_conservation_residual_is_absolute_drift_and_grades_against_tolerance() -> None:
    """The residual is |final - initial|; within tolerance passes, beyond it fails."""
    within = check_conservation(
        ConservationQuantity(
            name="energy", initial_value=1.0, final_value=1.0 + 5e-7, tolerance=1e-6
        )
    )
    assert within.residual == abs(1.0 + 5e-7 - 1.0)
    assert within.passed is True

    beyond = check_conservation(
        ConservationQuantity(name="energy", initial_value=1.0, final_value=1.5, tolerance=1e-6)
    )
    assert beyond.residual == 0.5
    assert beyond.passed is False


def test_relative_cross_simulator_tolerance_scales_with_primary_magnitude() -> None:
    """A relative tolerance scales the threshold by |primary|, unlike an absolute one."""
    relative = check_cross_simulator(
        CrossSimulatorCheck(
            observable="iota",
            primary_value=100.0,
            secondary_value=100.5,
            tolerance=0.01,  # 1% of 100 = 1.0 threshold
            tolerance_kind="relative",
        )
    )
    assert relative.delta == 0.5
    assert relative.tolerance == 1.0
    assert relative.passed is True

    # The same delta fails under a tight absolute tolerance.
    absolute = check_cross_simulator(
        CrossSimulatorCheck(
            observable="iota",
            primary_value=100.0,
            secondary_value=100.5,
            tolerance=0.01,
            tolerance_kind="absolute",
        )
    )
    assert absolute.tolerance == 0.01
    assert absolute.passed is False


def test_richardson_extrapolation_recovers_the_continuum_limit() -> None:
    """For f(h)=L + c*h^2 with refinement ratio 2, extrapolation recovers L."""
    # L = 1.0, c = 1.0: coarse at h=2 -> 5.0, fine at h=1 -> 2.0.
    estimate = richardson_extrapolate(
        coarse_value=5.0,
        fine_value=2.0,
        refinement_ratio=2.0,
        observed_order=2.0,
    )
    assert estimate.extrapolated_value == 1.0
    assert estimate.observed_order == 2.0
    assert estimate.residual == 1.0  # |fine - extrapolated|


def test_limit_case_passes_brackets_expected_within_tolerance() -> None:
    """A limiting case passes only when the observed value is within tolerance."""
    assert limit_case_passes(0.999, 1.0, tolerance=1e-2) is True
    assert limit_case_passes(0.5, 1.0, tolerance=1e-2) is False


def test_describe_contract_declares_validation_result_output() -> None:
    """The public contract names ValidationResult as the produced G4 artifact."""
    contract = describe_contract()
    assert contract.module_name == "validation"
    assert contract.produces("ValidationResult")
