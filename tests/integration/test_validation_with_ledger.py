"""Integration: a full mock-mode G4 portfolio run over a committed result fixture.

Loads the `passing_candidate.json` result fixture, runs the whole nine-check
portfolio via the mock factory, and asserts the emitted ValidationResult is
PASS, self-consistent (the hash that would be persisted to the ledger verifies),
and reproducible (same inputs_hash on a re-run)."""

from __future__ import annotations

import json
from pathlib import Path

from factory.adapter import RunArtifacts
from factory.artifacts import CycleId, HypothesisId, ValidationVerdict
from factory.validation import ValidationPortfolio
from factory.validation.candidate import candidate_from_artifacts
from factory.validation.tests.conftest import StubCrossRunner, make_experiment, make_hypothesis

_RESULTS = Path("factory/validation/fixtures/results")
_SIM = "quantum1d-schrodinger-fd"
_METRIC = "ground_state_energy"


def _candidate():  # type: ignore[no-untyped-def]
    artifacts = RunArtifacts.model_validate(
        json.loads((_RESULTS / "passing_candidate.json").read_text(encoding="utf-8"))
    )
    value = float(artifacts.observables[_METRIC])
    return candidate_from_artifacts(
        artifacts,
        hypothesis_id=HypothesisId("hyp-1"),
        primary_simulator_id=_SIM,
        pre_registered_metric_name=_METRIC,
        seed_values={1: value, 2: value + 1e-7, 3: value - 1e-7},
        code_hash="sha256:code",
        env_hash="sha256:env",
    )


def test_mock_mode_portfolio_passes_and_is_reproducible() -> None:
    """The committed passing fixture validates to PASS with a verifiable, stable hash."""
    candidate = _candidate()
    portfolio = ValidationPortfolio.mock_factory(
        cross_runner=StubCrossRunner(secondary_value=candidate.pre_registered_metric_value)
    )
    first = portfolio.run(
        make_hypothesis(_METRIC), make_experiment(_SIM, _METRIC), candidate, CycleId("c")
    )
    second = portfolio.run(
        make_hypothesis(_METRIC), make_experiment(_SIM, _METRIC), candidate, CycleId("c")
    )

    assert first.verdict is ValidationVerdict.PASS
    first.verify_self()  # the hash that would be written to the ledger is self-consistent
    assert first.inputs_hash == second.inputs_hash
    assert first.provenance is not None and first.provenance.seed == candidate.run_artifacts.seed
