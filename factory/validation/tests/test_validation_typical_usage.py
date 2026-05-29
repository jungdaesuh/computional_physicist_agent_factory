"""Canonical typical-usage test for the G4 validation portfolio (spec 009 §7).

Constructs a passing candidate from a REAL adapter fixture, runs the full
nine-check portfolio, and asserts PASS with every non-skipped check passing and a
self-consistent provenance hash. New check-coverage tests copy this pattern."""

from __future__ import annotations

from factory.artifacts import CheckId, CycleId, ValidationVerdict
from factory.validation import ValidationPortfolio, describe_contract
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)

_SIM = "quantum1d-schrodinger-fd"
_METRIC = "ground_state_energy"


def test_contract_declares_validation_result_output() -> None:
    """The module contract consumes the hypothesis + experiment and emits a result."""
    contract = describe_contract()
    assert contract.module_name == "validation"
    assert contract.spec_id == "009"
    assert contract.produces("ValidationResult")
    assert contract.requires("RunOutputs")


def test_passing_candidate_yields_pass_with_all_nine_checks() -> None:
    """A real quantum candidate that satisfies every check yields a PASS verdict."""
    candidate = make_candidate(_SIM, seed_values={1: 0.5, 2: 0.5000001, 3: 0.4999999})
    runner = StubCrossRunner(secondary_value=candidate.pre_registered_metric_value)
    portfolio = ValidationPortfolio.mock_factory(cross_runner=runner)

    result = portfolio.run(
        make_hypothesis(_METRIC),
        make_experiment(_SIM, _METRIC),
        candidate,
        CycleId("cycle-typical"),
    )

    assert result.verdict is ValidationVerdict.PASS
    assert result.overall_verdict == "pass"
    present = {o.check_id for o in result.per_check_outcomes}
    assert present == set(CheckId)
    assert all(o.passed for o in result.per_check_outcomes if not o.skipped)
    # The named SPEC §2 field is emitted True because a secondary simulator ran, and it
    # stays in lock-step with the comparison object the gate router reads as a proxy.
    assert result.cross_simulator_present is True
    assert result.cross_sim_comparison is not None
    assert result.cross_sim_comparison.secondary_simulator_id is not None
    # The emitted artifact is self-consistent and the provenance block is populated.
    result.verify_self()
    assert result.provenance is not None
    assert result.provenance.code_hash == candidate.code_hash
    assert result.pre_registered_metric_name == _METRIC
