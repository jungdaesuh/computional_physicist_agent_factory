"""Determinism (spec 009 §5.10): re-running yields the same inputs_hash + per-check outcomes."""

from __future__ import annotations

from factory.artifacts import CycleId, ValidationResult
from factory.validation import ValidationPortfolio
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)

_SIM = "quantum1d-schrodinger-fd"
_METRIC = "ground_state_energy"


def _run() -> ValidationResult:
    candidate = make_candidate(_SIM, seed_values={1: 0.5, 2: 0.5000001, 3: 0.4999999})
    portfolio = ValidationPortfolio.mock_factory(
        cross_runner=StubCrossRunner(secondary_value=candidate.pre_registered_metric_value)
    )
    return portfolio.run(
        make_hypothesis(_METRIC),
        make_experiment(_SIM, _METRIC),
        candidate,
        CycleId("cycle-det"),
    )


def test_inputs_hash_and_outcomes_are_reproducible() -> None:
    """The bootstrap RNG is seeded, so the inputs_hash and per-check pass/fail match exactly."""
    first = _run()
    second = _run()
    assert first.inputs_hash == second.inputs_hash
    assert first.portfolio_config_hash == second.portfolio_config_hash
    first_pass = [(o.check_id, o.passed, o.skipped) for o in first.per_check_outcomes]
    second_pass = [(o.check_id, o.passed, o.skipped) for o in second.per_check_outcomes]
    assert first_pass == second_pass
    # The 95% CI is reproducible bit-for-bit (the only uncertainty C3 may cite).
    assert first.pre_registered_metric_uncertainty == second.pre_registered_metric_uncertainty
