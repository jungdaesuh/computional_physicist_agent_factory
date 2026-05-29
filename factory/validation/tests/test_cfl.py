"""CFL / temporal-stability check (spec 009 §5.4): time-dependent grade, equilibrium skip."""

from __future__ import annotations

import pytest

from factory.validation.checks.cfl import check_cfl
from factory.validation.config import load_domain_config
from factory.validation.tests.conftest import load_artifacts


def test_time_dependent_within_cap_passes() -> None:
    """The real classical fixture (dt~1e-4, dx~1, v~1) has CFL << cap and passes."""
    artifacts = load_artifacts("classical-orbit-rk", "passing")
    outcome = check_cfl(artifacts, load_domain_config("classical-dynamics"), time_dependent=True)
    assert outcome.passed is True
    assert outcome.skipped is False
    assert float(outcome.details["cfl_number"]) < 0.5


def test_cfl_above_cap_fails() -> None:
    """A dt large enough to push the CFL number over the cap fails CFLViolated."""
    artifacts = load_artifacts("classical-orbit-rk", "passing").model_copy(
        update={
            "diagnostics": {
                **load_artifacts("classical-orbit-rk", "passing").diagnostics,
                "dt": 10.0,  # dt * v_max / dx_min ~ 10 >> 0.5
            }
        }
    )
    outcome = check_cfl(artifacts, load_domain_config("classical-dynamics"), time_dependent=True)
    assert outcome.passed is False
    assert outcome.error_class == "CFLViolated"


def test_equilibrium_code_skips_with_reason() -> None:
    """A time-independent (equilibrium) code skips with the explicit reason; not a FAIL."""
    artifacts = load_artifacts("quantum1d-schrodinger-fd", "passing")
    outcome = check_cfl(artifacts, load_domain_config("quantum-1d"), time_dependent=False)
    assert outcome.skipped is True
    assert outcome.skipped_reason == "time_independent_equilibrium_code"
    assert outcome.passed is True  # skipped does not count toward FAIL


def test_missing_cfl_diagnostic_on_time_dependent_code_raises() -> None:
    """A time-dependent code missing dt/dx_min/v_max raises loudly (not a silent pass)."""
    artifacts = load_artifacts("classical-orbit-rk", "passing").model_copy(
        update={
            "diagnostics": {
                k: v
                for k, v in load_artifacts("classical-orbit-rk", "passing").diagnostics.items()
                if k != "dt"
            }
        }
    )
    with pytest.raises(KeyError):
        check_cfl(artifacts, load_domain_config("classical-dynamics"), time_dependent=True)
