"""Committed result fixtures (spec 009 LOCAL DEBUG): each drives the expected verdict.

Exercises the named candidate-output fixtures end-to-end through the mock-factory
portfolio so the runbook's reproduce-in-mock-mode path stays real."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.adapter import RunArtifacts
from factory.artifacts import CheckId, CycleId, HypothesisId, ValidationVerdict
from factory.validation import ValidationPortfolio
from factory.validation.candidate import candidate_from_artifacts
from factory.validation.tests.conftest import StubCrossRunner, make_experiment, make_hypothesis

_RESULTS = Path("factory/validation/fixtures/results")


def _run(fixture: str, simulator_id: str, metric: str, *, agree: bool):  # type: ignore[no-untyped-def]
    artifacts = RunArtifacts.model_validate(
        json.loads((_RESULTS / fixture).read_text(encoding="utf-8"))
    )
    value = float(artifacts.observables[metric])
    candidate = candidate_from_artifacts(
        artifacts,
        hypothesis_id=HypothesisId("hyp-1"),
        primary_simulator_id=simulator_id,
        pre_registered_metric_name=metric,
        seed_values={1: value, 2: value, 3: value},
        code_hash="sha256:code",
        env_hash="sha256:env",
    )
    runner = StubCrossRunner(secondary_value=value if agree else value + 10.0)
    portfolio = ValidationPortfolio.mock_factory(cross_runner=runner)
    return portfolio.run(
        make_hypothesis(metric), make_experiment(simulator_id, metric), candidate, CycleId("c")
    )


def test_passing_candidate_fixture_passes() -> None:
    result = _run(
        "passing_candidate.json", "quantum1d-schrodinger-fd", "ground_state_energy", agree=True
    )
    assert result.verdict is ValidationVerdict.PASS


def test_conservation_violated_fixture_fails_on_conservation() -> None:
    result = _run(
        "conservation_violated.json", "quantum1d-schrodinger-fd", "ground_state_energy", agree=True
    )
    conservation = next(o for o in result.per_check_outcomes if o.check_id is CheckId.CONSERVATION)
    assert conservation.passed is False
    assert result.verdict is ValidationVerdict.FAIL


def test_refinement_inconsistent_fixture_fails_on_refinement() -> None:
    result = _run(
        "refinement_inconsistent.json", "classical-orbit-rk", "orbital_energy_drift", agree=True
    )
    refinement = next(o for o in result.per_check_outcomes if o.check_id is CheckId.REFINEMENT)
    assert refinement.passed is False
    assert result.verdict is ValidationVerdict.FAIL


@pytest.mark.parametrize(
    "fixture", ["passing_candidate.json", "conservation_violated.json", "symmetry_failed.json"]
)
def test_every_result_fixture_yields_all_nine_checks(fixture: str) -> None:
    """No matter the verdict, the portfolio always emits all nine check_ids."""
    sim, metric = (
        ("fieldline-biotsavart", "rotational_transform")
        if fixture == "symmetry_failed.json"
        else ("quantum1d-schrodinger-fd", "ground_state_energy")
    )
    result = _run(fixture, sim, metric, agree=True)
    assert {o.check_id for o in result.per_check_outcomes} == set(CheckId)
