# conftest.py — pytest fixtures for the surrogate module tests.
#
# Shared builders: a finalized ExperimentSpec with controllable feature knobs, a
# learnable training-row generator over the FEATURE_SCHEMA feature space, and an
# in-memory EvidenceLedgerReader stub that returns those rows for the registry path.

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import numpy as np
import pytest

from factory.artifacts import (
    ArtifactHash,
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)
from factory.artifacts.core import _ArtifactBase
from factory.ledger import LedgerTrainingRow
from factory.ledger import TrainingDataQuery as LedgerTrainingDataQuery
from factory.surrogate.training import TrainingExample

_ZERO_HASH = "0" * 64


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def make_experiment_spec(
    *,
    metric_value: float = 1.0,
    solver_residual_norm: float = 1e-9,
    scale: float = 1.0,
    seed_count: int = 4,
    success_metric: str = "iota",
) -> ExperimentSpec:
    """A finalized ExperimentSpec whose baseline_config carries the feature knobs."""
    return _finalize(
        ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            hypothesis_id=HypothesisId("h"),
            simulator_id=SimulatorId("sim_a"),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId("sim_a"),
                baseline_config={
                    "metric_value": metric_value,
                    "solver_residual_norm": solver_residual_norm,
                    "scale": scale,
                },
            ),
            fidelity_ladder=(
                FidelityTier(
                    name="dry_run",
                    kind="dry_run",
                    cost_estimate_usd=0.0,
                    expected_runtime_seconds=1.0,
                    kill_threshold=None,
                ),
            ),
            seed_set=tuple(range(seed_count)),
            success_metric=success_metric,
            kill_criteria=("aspect_ratio > 10.0",),
        )
    )


def learnable_examples(n: int = 60, *, seed: int = 0) -> tuple[TrainingExample, ...]:
    """Training rows where target = 2 * metric_value, in-distribution around 1.0."""
    rng = np.random.default_rng(seed)
    rows: list[TrainingExample] = []
    for _ in range(n):
        metric = float(rng.uniform(0.5, 1.5))
        residual = float(rng.uniform(0.0, 0.01))
        scale = float(rng.uniform(0.9, 1.1))
        rows.append(
            TrainingExample(features=(metric, residual, scale, 4.0), target=metric * 2.0)
        )
    return tuple(rows)


class StubLedgerReader:
    """Minimal EvidenceLedgerReader stand-in returning fixed training rows."""

    def __init__(self, rows: Sequence[LedgerTrainingRow]) -> None:
        self._rows = tuple(rows)

    def query_observable(self, _q: LedgerTrainingDataQuery) -> Sequence[LedgerTrainingRow]:
        return self._rows


def make_ledger_rows(n: int = 60, *, seed: int = 0) -> tuple[LedgerTrainingRow, ...]:
    """LedgerTrainingRow rows carrying SSOT-shaped (dim-4) feature vectors."""
    examples = learnable_examples(n, seed=seed)
    rows: list[LedgerTrainingRow] = []
    for index, example in enumerate(examples):
        provenance = ArtifactHash(f"{index:064x}")
        rows.append(
            LedgerTrainingRow(
                hypothesis_id=HypothesisId("h"),
                feature_vector=example.features,
                true_value=example.target,
                uncertainty=0.0,
                provenance_hash=provenance,
            )
        )
    return tuple(rows)


@pytest.fixture
def in_distribution_spec() -> ExperimentSpec:
    return make_experiment_spec(metric_value=1.0, scale=1.0)


@pytest.fixture
def ood_spec() -> ExperimentSpec:
    return make_experiment_spec(metric_value=100.0, solver_residual_norm=50.0, scale=99.0)
