"""Tests for the fixture-backed mock adapters (spec 006 §5.3, gap A10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.adapter.api import load
from factory.adapter.simulators.mock_adapter import fixture_dir, load_fixture_artifacts
from factory.adapter.types import RunArtifacts, assert_output_schema_satisfied
from factory.artifacts import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)

_REAL_SIMULATOR_IDS = (
    "classical-orbit-rk",
    "classical-orbit-symplectic",
    "fieldline-biotsavart",
    "fieldline-quadrature",
    "quantum1d-schrodinger-fd",
    "quantum1d-schrodinger-numerov",
)
_REQUIRED_FIXTURES = ("passing", "invariant_violation", "runtime_failure")


def _spec(simulator_id: str, metric: str) -> ExperimentSpec:
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime(2026, 5, 29, tzinfo=UTC),
        provenance_hash="c" * 64,
        parent_hashes=("b" * 64,),
        hypothesis_id=HypothesisId("HYP-001"),
        simulator_id=SimulatorId(simulator_id),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("baseline"), baseline_config={}
        ),
        fidelity_ladder=(
            FidelityTier(
                name="dry_run",
                kind="dry_run",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=1.0,
            ),
        ),
        seed_set=(7,),
        success_metric=metric,
        kill_criteria=(f"{metric} <= 1.0",),
    )


@pytest.mark.parametrize("simulator_id", _REAL_SIMULATOR_IDS)
def test_each_real_adapter_ships_three_fixtures(simulator_id: str) -> None:
    directory = fixture_dir(simulator_id)
    assert directory.is_dir(), simulator_id
    for fixture_name in _REQUIRED_FIXTURES:
        assert (directory / f"{fixture_name}.json").is_file(), (simulator_id, fixture_name)


@pytest.mark.parametrize("simulator_id", _REAL_SIMULATOR_IDS)
def test_every_fixture_parses_and_satisfies_schema(simulator_id: str) -> None:
    schema = load(simulator_id).output_schema()
    for fixture_path in sorted(fixture_dir(simulator_id).glob("*.json")):
        artifacts = RunArtifacts.model_validate(
            json.loads(fixture_path.read_text(encoding="utf-8"))
        )
        assert_output_schema_satisfied(schema, artifacts)


@pytest.mark.parametrize("simulator_id", _REAL_SIMULATOR_IDS)
def test_mock_run_returns_fixture_without_solver(tmp_path: Path, simulator_id: str) -> None:
    metric = load(simulator_id).pre_registered_metric  # type: ignore[attr-defined]
    mock = load(simulator_id, mock_mode=True)
    artifacts = mock.run(_spec(simulator_id, metric), tmp_path)
    assert isinstance(artifacts, RunArtifacts)
    passing = load_fixture_artifacts(simulator_id, "passing")
    assert artifacts.observables[metric] == passing.observables[metric]
    assert artifacts.sandbox_paths["run_artifacts"].exists()
    # The mock re-paths and re-stamps provenance to the live spec.
    assert artifacts.parent_experiment_hash == "c" * 64
    assert artifacts.seed == 7


@pytest.mark.parametrize("simulator_id", _REAL_SIMULATOR_IDS)
def test_invariant_violation_fixture_breaks_conservation(simulator_id: str) -> None:
    """The adversarial fixture carries a large conservation residual for spec 009."""
    passing = load_fixture_artifacts(simulator_id, "passing")
    violation = load_fixture_artifacts(simulator_id, "invariant_violation")
    passing_conservation = passing.diagnostics["conservation_diagnostics"]
    violation_conservation = violation.diagnostics["conservation_diagnostics"]
    assert isinstance(violation_conservation, dict)
    assert violation_conservation != passing_conservation
    assert max(abs(float(v)) for v in violation_conservation.values()) > 0.1
