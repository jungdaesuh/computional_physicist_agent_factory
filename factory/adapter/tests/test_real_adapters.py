"""Tests for the six real physics adapters: analytic reference + determinism.

Each adapter wraps a real numpy/scipy solver. These tests assert (1) the computed
observable matches the analytic reference within the contract tolerance, (2) re-runs
are bit-identical (deterministic given seed), (3) the §3.1 RunArtifacts keys are
populated, and (4) the real adapters are NOT ReferenceAdapter subclasses (so the G4
fixture-safety downgrade does not apply to them).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.adapter.api import load
from factory.adapter.simulators.base import ReferenceAdapter
from factory.adapter.types import RunArtifacts
from factory.artifacts import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)

HASH_A = "a" * 64
HASH_B = "b" * 64

# (simulator_id, baseline_config, success_metric, expected_observable, rel_tol, abs_tol)
ReferenceCase = tuple[str, dict[str, object], str, float, float | None, float | None]
_REFERENCE_CASES: tuple[ReferenceCase, ...] = (
    ("quantum1d-schrodinger-fd", {"omega": 1.0}, "ground_state_energy", 0.5, 1e-4, None),
    (
        "quantum1d-schrodinger-numerov",
        {"potential": "infinite_square_well", "well_length": 1.0},
        "ground_state_energy",
        math.pi**2 / 2.0,
        1e-6,
        None,
    ),
    (
        "classical-orbit-rk",
        {"semi_major_axis": 1.0, "gravitational_parameter": 1.0},
        "orbital_energy_drift",
        0.0,
        None,
        1e-8,
    ),
    (
        "classical-orbit-symplectic",
        {"semi_major_axis": 1.0, "gravitational_parameter": 1.0},
        "orbital_energy_drift",
        0.0,
        None,
        1e-6,
    ),
    (
        "fieldline-biotsavart",
        {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
        "rotational_transform",
        0.28098669,
        1e-6,
        None,
    ),
    (
        "fieldline-quadrature",
        {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
        "rotational_transform",
        0.28098669,
        1e-6,
        None,
    ),
)

_ALL_COMMON_DIAGNOSTIC_KEYS = (
    "conservation_diagnostics",
    "refinement_grid_values",
    "limiting_case_observable",
    "symmetry_holdout_observable",
    "solver_iterations_used",
    "solver_iteration_cap",
)


def _experiment_spec(
    simulator_id: str, baseline: Mapping[str, object], metric: str
) -> ExperimentSpec:
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime(2026, 5, 29, tzinfo=UTC),
        provenance_hash=HASH_A,
        parent_hashes=(HASH_B,),
        hypothesis_id=HypothesisId("HYP-001"),
        simulator_id=SimulatorId(simulator_id),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("baseline"),
            baseline_config=baseline,  # type: ignore[arg-type]
        ),
        fidelity_ladder=(
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=1.0,
            ),
        ),
        seed_set=(7,),
        success_metric=metric,
        kill_criteria=(f"{metric} <= 1.0",),
    )


@pytest.mark.parametrize(
    ("simulator_id", "baseline", "metric", "expected", "rel_tol", "abs_tol"),
    _REFERENCE_CASES,
    ids=[case[0] for case in _REFERENCE_CASES],
)
def test_real_adapter_matches_analytic_reference(
    tmp_path: Path,
    simulator_id: str,
    baseline: dict[str, object],
    metric: str,
    expected: float,
    rel_tol: float | None,
    abs_tol: float | None,
) -> None:
    """The computed observable matches the analytic reference within tolerance."""
    adapter = load(simulator_id)
    artifacts = adapter.run(_experiment_spec(simulator_id, baseline, metric), tmp_path)

    assert isinstance(artifacts, RunArtifacts)
    observed = artifacts.observables[metric]
    if abs_tol is not None:
        assert abs(observed - expected) <= abs_tol, f"{simulator_id}: {observed} vs {expected}"
    else:
        assert rel_tol is not None
        assert math.isclose(observed, expected, rel_tol=rel_tol), (
            f"{simulator_id}: {observed} vs {expected} (rel_tol={rel_tol})"
        )
    # The reference is carried as its own observable for the conservation/limiting checks.
    assert metric + "_reference" in artifacts.observables


@pytest.mark.parametrize(
    ("simulator_id", "baseline", "metric", "expected", "rel_tol", "abs_tol"),
    _REFERENCE_CASES,
    ids=[case[0] for case in _REFERENCE_CASES],
)
def test_real_adapter_populates_section_3_1_keys(
    tmp_path: Path,
    simulator_id: str,
    baseline: dict[str, object],
    metric: str,
    expected: float,
    rel_tol: float | None,
    abs_tol: float | None,
) -> None:
    """Every always-on §3.1 RunArtifacts key is populated with a real value."""
    del expected, rel_tol, abs_tol  # this test asserts presence, not the value
    adapter = load(simulator_id)
    artifacts = adapter.run(_experiment_spec(simulator_id, baseline, metric), tmp_path)

    assert "solver_residual_norm" in artifacts.residuals
    for key in _ALL_COMMON_DIAGNOSTIC_KEYS:
        assert key in artifacts.diagnostics, f"{simulator_id} missing diagnostics.{key}"
    assert len(artifacts.diagnostics["refinement_grid_values"]) >= 3  # type: ignore[arg-type]
    assert artifacts.diagnostics["conservation_diagnostics"]  # non-empty per-invariant table
    # Provenance fields are real, not literals.
    assert artifacts.container_sha.startswith("sha256:")
    assert artifacts.simulator_version.startswith("numpy==")
    assert artifacts.wall_clock_seconds >= 0.0
    assert "run_artifacts" in artifacts.sandbox_paths
    assert "raw_solver_output" in artifacts.sandbox_paths


def test_real_adapters_are_not_reference_adapters() -> None:
    """Real adapters sit outside ReferenceAdapter so G4 grades their real physics."""
    for case in _REFERENCE_CASES:
        adapter = load(case[0])
        assert not isinstance(adapter, ReferenceAdapter), case[0]


@pytest.mark.parametrize(
    ("simulator_id", "baseline", "metric"),
    [(case[0], case[1], case[2]) for case in _REFERENCE_CASES],
    ids=[case[0] for case in _REFERENCE_CASES],
)
def test_real_adapter_is_deterministic(
    tmp_path: Path,
    simulator_id: str,
    baseline: dict[str, object],
    metric: str,
) -> None:
    """Two runs of the same adapter produce bit-identical observables/diagnostics."""
    spec = _experiment_spec(simulator_id, baseline, metric)
    first = load(simulator_id).run(spec, tmp_path / "first")
    second = load(simulator_id).run(spec, tmp_path / "second")
    assert first.observables == second.observables
    assert first.residuals == second.residuals
    assert first.diagnostics == second.diagnostics
    assert first.container_sha == second.container_sha


def test_cross_simulator_pairs_agree_on_shared_observable(tmp_path: Path) -> None:
    """The two solvers per domain agree on the shared observable (G4 precondition)."""
    pairs = (
        ("quantum1d-schrodinger-fd", "quantum1d-schrodinger-numerov", "ground_state_energy",
         {"omega": 1.0}, {"potential": "harmonic", "omega": 1.0}, 1e-4),
        ("classical-orbit-rk", "classical-orbit-symplectic", "orbital_energy_drift",
         {"semi_major_axis": 1.0, "gravitational_parameter": 1.0},
         {"semi_major_axis": 1.0, "gravitational_parameter": 1.0}, 1e-5),
        ("fieldline-biotsavart", "fieldline-quadrature", "rotational_transform",
         {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
         {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0}, 1e-6),
    )
    for sim_a, sim_b, metric, base_a, base_b, tol in pairs:
        art_a = load(sim_a).run(_experiment_spec(sim_a, base_a, metric), tmp_path / sim_a)
        art_b = load(sim_b).run(_experiment_spec(sim_b, base_b, metric), tmp_path / sim_b)
        value_a = art_a.observables[metric]
        value_b = art_b.observables[metric]
        if metric == "orbital_energy_drift":
            assert abs(value_a - value_b) <= tol, f"{sim_a} vs {sim_b}: {value_a} {value_b}"
        else:
            assert math.isclose(value_a, value_b, rel_tol=tol), (
                f"{sim_a} vs {sim_b}: {value_a} {value_b}"
            )


# (simulator_id, baseline, metric, holdout rel-tolerance): the symmetry holdout must
# RECOVER the primary observable under a REAL transform (parity / rotation / stellarator
# reflection), so the spec-009 anti-invariant-hacking check has a non-tautological basis.
_SYMMETRY_CASES = (
    ("quantum1d-schrodinger-fd", {"omega": 1.0}, "ground_state_energy", 1e-6),
    ("quantum1d-schrodinger-numerov",
     {"potential": "infinite_square_well", "well_length": 1.0}, "ground_state_energy", 1e-9),
    ("classical-orbit-rk",
     {"semi_major_axis": 1.0, "gravitational_parameter": 1.0}, "orbital_energy_drift", 1e-6),
    ("classical-orbit-symplectic",
     {"semi_major_axis": 1.0, "gravitational_parameter": 1.0}, "orbital_energy_drift", 1e-6),
    ("fieldline-biotsavart",
     {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
     "rotational_transform", 1e-6),
    ("fieldline-quadrature",
     {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
     "rotational_transform", 1e-6),
)


@pytest.mark.parametrize(
    ("simulator_id", "baseline", "metric", "rel_tol"),
    _SYMMETRY_CASES,
    ids=[case[0] for case in _SYMMETRY_CASES],
)
def test_symmetry_holdout_recovers_observable_under_real_transform(
    tmp_path: Path,
    simulator_id: str,
    baseline: dict[str, object],
    metric: str,
    rel_tol: float,
) -> None:
    """The held-out symmetry transform reproduces the primary observable (true physics).

    For drift observables (~0) we compare absolutely; otherwise relatively. The holdout
    is a genuine recomputation under the transform (parity x->-x for quantum, IC
    rotation for classical, stellarator reflection for plasma), NOT an identical re-run.
    """
    adapter = load(simulator_id)
    artifacts = adapter.run(_experiment_spec(simulator_id, baseline, metric), tmp_path)
    primary = artifacts.observables[metric]
    holdout = artifacts.diagnostics["symmetry_holdout_observable"]
    assert isinstance(holdout, float)
    if metric == "orbital_energy_drift":
        assert abs(primary - holdout) <= rel_tol, (simulator_id, primary, holdout)
    else:
        assert math.isclose(primary, holdout, rel_tol=rel_tol), (simulator_id, primary, holdout)


def test_symmetry_holdout_is_a_real_recomputation_not_an_echo(tmp_path: Path) -> None:
    """The holdout is computed on a TRANSFORMED problem, not by re-emitting the primary.

    For the FD solver the parity-reflected, displaced solve lands a few ULP from the
    primary (a genuine independent computation), unlike the old tautology that returned
    the bit-identical primary value. (The Numerov ISW and the symmetric quadrature are
    exactly invariant, so they are exempt from the strict-inequality check.)
    """
    fd = load("quantum1d-schrodinger-fd")
    spec = _experiment_spec("quantum1d-schrodinger-fd", {"omega": 1.0}, "ground_state_energy")
    fd_art = fd.run(spec, tmp_path)
    fd_primary = fd_art.observables["ground_state_energy"]
    fd_holdout = fd_art.diagnostics["symmetry_holdout_observable"]
    assert isinstance(fd_holdout, float)
    # Recomputed on the parity-reflected, displaced well: invariant yet not bit-identical.
    assert fd_primary != fd_holdout
    assert math.isclose(fd_primary, fd_holdout, rel_tol=1e-6)
