"""Conservation check (spec 009 §5.1): residual-vs-tolerance, both kinds, missing diagnostic."""

from __future__ import annotations

from factory.artifacts import CheckId, ConservationTolerance
from factory.validation.checks.conservation import check_conservation
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_passing_quantum_conservation_passes_with_per_invariant_table() -> None:
    """The real quantum passing fixture satisfies both invariants; the table is recorded."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing")
    outcome = check_conservation(artifacts, load_domain_config("quantum-1d"))
    assert outcome.passed is True
    assert outcome.check_id is CheckId.CONSERVATION
    # The per-invariant residual table is present even on PASS (diagnostic completeness).
    assert outcome.details["normalization_residual.passed"] is True
    assert outcome.details["virial_residual.passed"] is True


def test_invariant_violation_fixture_fails_conservation() -> None:
    """The adapter's invariant_violation fixture (residual 0.5) fails the check loudly."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "invariant_violation")
    outcome = check_conservation(artifacts, load_domain_config("quantum-1d"))
    assert outcome.passed is False
    assert outcome.error_class == "ConservationViolated"
    assert outcome.details["normalization_residual.passed"] is False


def test_relative_kind_divides_by_reference_scale() -> None:
    """A relative tolerance grades |raw| / |reference|, not |raw| (classical energy_drift)."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    base = load_domain_config("classical-dynamics")
    # energy_drift ~ 9.5e-15; reference ships as 0.0, so relative divides by the floor.
    relative_cfg = base.model_copy(
        update={
            "conservation_tolerances": (
                ConservationTolerance(invariant="energy_drift", threshold=1.0, kind="relative"),
            )
        }
    )
    outcome = check_conservation(artifacts, relative_cfg)
    assert outcome.details["energy_drift.kind"] == "relative"
    # 9.5e-15 / max(0, 1e-15) = ~9.5 -> exceeds threshold 1.0 -> fails (relative near zero).
    assert outcome.passed is False


def test_missing_required_diagnostic_is_a_hard_fail_not_a_skip() -> None:
    """A required invariant the adapter did not emit fails with reason=diagnostic_missing."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    cfg = load_domain_config("classical-dynamics").model_copy(
        update={
            "conservation_tolerances": (
                ConservationTolerance(invariant="not_emitted", threshold=1e-9, kind="absolute"),
            )
        }
    )
    outcome = check_conservation(artifacts, cfg)
    assert outcome.passed is False
    assert outcome.skipped is False
    assert outcome.details["reason"] == "diagnostic_missing"
