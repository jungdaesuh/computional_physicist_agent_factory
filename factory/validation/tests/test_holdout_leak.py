"""C0 held-out-leak pre-flight (spec 009 §5.5.1): hard-halt, no checks run on a leak."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.artifacts import CycleId
from factory.validation import ValidationPortfolio
from factory.validation.checks.holdout_leak import verify_no_holdout_leak
from factory.validation.errors import HeldoutLeakDetected
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)


def test_clean_context_paths_pass() -> None:
    """Paths that do not touch the symmetry tree are accepted."""
    verify_no_holdout_leak((Path("factory/genver/prompts/p.txt"), Path("runs/c/blueprint.py")))


def test_symmetry_path_in_context_raises() -> None:
    """A read path under fixtures/symmetry/ is a leak; raise HeldoutLeakDetected."""
    leak = Path("factory/validation/fixtures/symmetry/quantum-1d/1_parity_reflection.yaml")
    with pytest.raises(HeldoutLeakDetected):
        verify_no_holdout_leak((Path("ok.py"), leak))


def test_portfolio_aborts_before_any_check_on_leak() -> None:
    """run() raises pre-emptively; no ValidationResult is produced when a leak is present."""
    leak = Path("factory/validation/fixtures/symmetry/quantum-1d/1_parity_reflection.yaml")
    candidate = make_candidate("quantum1d-schrodinger-fd", context_paths=(leak,))
    portfolio = ValidationPortfolio.mock_factory(
        cross_runner=StubCrossRunner(secondary_value=0.5)
    )
    with pytest.raises(HeldoutLeakDetected):
        portfolio.run(
            make_hypothesis("ground_state_energy"),
            make_experiment("quantum1d-schrodinger-fd", "ground_state_energy"),
            candidate,
            CycleId("cycle-leak"),
        )
