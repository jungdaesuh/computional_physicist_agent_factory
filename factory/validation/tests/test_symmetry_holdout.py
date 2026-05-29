"""Held-out symmetry check (spec 009 §5.5): invariance, violation, held-out fixture source."""

from __future__ import annotations

from factory.validation.checks.symmetry_holdout import check_symmetry_holdout
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_symmetry_invariance_passes_and_loads_held_out_cases() -> None:
    """When the transformed observable equals the primary, the check passes."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing")
    cfg = load_domain_config("quantum-1d")
    primary = float(artifacts.observables["ground_state_energy"])
    outcome = check_symmetry_holdout(artifacts, cfg, primary_value=primary)
    assert outcome.passed is True
    assert outcome.details["cases_run"] == 5
    # Cases are loaded from the held-out fixture directory, not anywhere code-gen sees.
    assert "fixtures/symmetry/quantum-1d" in str(outcome.details["fixture_path"])


def test_symmetry_violation_fails() -> None:
    """A transformed observable far from the primary fails SymmetryHeldOutFailed."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing").model_copy(
        update={
            "diagnostics": {
                **load_artifacts("quantum1d-schrodinger-fd", "passing").diagnostics,
                "symmetry_holdout_observable": 99.0,  # nowhere near the primary 0.5
            }
        }
    )
    cfg = load_domain_config("quantum-1d")
    outcome = check_symmetry_holdout(artifacts, cfg, primary_value=0.5)
    assert outcome.passed is False
    assert outcome.error_class == "SymmetryHeldOutFailed"
    assert "cases_failed" in outcome.details


def test_reweighting_halves_symmetry_tolerance() -> None:
    """When cross-sim was missing, the symmetry tolerance is halved (§5.8.3)."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    cfg = load_domain_config("classical-dynamics")
    primary = float(artifacts.observables["orbital_energy_drift"])
    base = check_symmetry_holdout(artifacts, cfg, primary_value=primary, reweighted=False)
    tightened = check_symmetry_holdout(artifacts, cfg, primary_value=primary, reweighted=True)
    assert tightened.tolerance is not None and base.tolerance is not None
    assert tightened.tolerance == base.tolerance / 2.0
