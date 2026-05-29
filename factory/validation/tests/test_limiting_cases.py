"""Limiting-case check (spec 009 §5.6): analytic-limit recovery via the adapter observable."""

from __future__ import annotations

from factory.validation.checks.limiting_case import check_limiting_cases
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_classical_vanishing_gravity_limit_recovers_zero() -> None:
    """The classical GM->0 limit observable (~1e-13) matches the analytic 0 within tol."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    outcome = check_limiting_cases(
        artifacts, load_domain_config("classical-dynamics"), reference=0.0
    )
    assert outcome.passed is True
    assert outcome.details["vanishing_gravity_limit.passed"] is True


def test_limit_observable_far_from_expected_fails() -> None:
    """A limit observable far from the analytic answer fails LimitingCaseFailed."""
    artifacts = load_artifacts("classical-orbit-rk", "passing").model_copy(
        update={
            "diagnostics": {
                **load_artifacts("classical-orbit-rk", "passing").diagnostics,
                "limiting_case_observable": 5.0,  # analytic limit is 0
            }
        }
    )
    outcome = check_limiting_cases(
        artifacts, load_domain_config("classical-dynamics"), reference=0.0
    )
    assert outcome.passed is False
    assert outcome.error_class == "LimitingCaseFailed"


def test_plasma_limit_records_transform_and_expected() -> None:
    """The per-case details record the transform fn and analytic expected for triage."""
    artifacts = load_artifacts("fieldline-quadrature", "passing")
    outcome = check_limiting_cases(artifacts, load_domain_config("plasma-fieldline"), reference=0.3)
    assert outcome.passed is True
    assert outcome.details["vanishing_field_limit.expected"] == 0.0
    assert "vanishing_field_transform" in str(outcome.details["vanishing_field_limit.transform_fn"])
