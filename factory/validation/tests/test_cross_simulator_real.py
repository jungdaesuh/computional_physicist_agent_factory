# test_cross_simulator_real.py — Cross-simulator closure for ALL active domains (spec 009 §5.8).
#
# The capstone (tests/integration/test_capstone_positive_finding.py) proves the cross-
# simulator check end-to-end for quantum-1d (FD<->Numerov) through run_portfolio. The
# other two active domains had only a BARE two-adapter agreement check
# (factory/adapter/tests/test_real_adapters.py) that never touched the production
# runner/check seam. This closes that gap: it drives the REAL
# CatalogCrossSimulatorRunner — finding the sibling via the REAL catalog equivalence
# map and re-solving with the REAL registered adapter — through the EXACT
# check_cross_simulator call the portfolio makes, for BOTH remaining pairs:
#   - classical-dynamics: orbit-rk <-> orbit-symplectic on orbital_energy_drift
#   - plasma-fieldline:    biotsavart <-> quadrature  on rotational_transform
# Both run a genuine independent second solve (no stub), so the comparison verdict is
# real. A companion test pins the portfolio's `cross_simulator_present` emission for the
# no-secondary branch (the True branch is proven in test_validation_typical_usage.py).

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.adapter import load
from factory.artifacts import (
    ControlDefinition,
    CycleId,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)
from factory.catalog import Catalog
from factory.catalog.build import MockContainerRuntime
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.validation import ValidationPortfolio
from factory.validation.checks.cross_simulator import check_cross_simulator
from factory.validation.config import load_domain_config
from factory.validation.cross_runner import CatalogCrossSimulatorRunner
from factory.validation.tests.conftest import (
    StubCrossRunner,
    make_candidate,
    make_experiment,
    make_hypothesis,
)

_ZERO = "0" * 64
_LICENSE_DB = Path("factory/catalog/data")
_SHIPPED_MANIFESTS = Path("factory/catalog/manifests")

# (domain, primary_id, expected_sibling_id, shared_observable, shared_baseline_config).
# The baseline_config is shared by both solvers in a pair (same physical problem); the
# runner copies it onto the sibling's ExperimentSpec so the sibling re-solves the SAME
# system the primary did. Values mirror the contract references in
# factory/adapter/tests/test_real_adapters.py.
_CROSS_SIM_PAIRS: tuple[tuple[str, str, str, str, dict[str, float]], ...] = (
    (
        "classical-dynamics",
        "classical-orbit-rk",
        "classical-orbit-symplectic",
        "orbital_energy_drift",
        {"semi_major_axis": 1.0, "gravitational_parameter": 1.0},
    ),
    (
        "plasma-fieldline",
        "fieldline-biotsavart",
        "fieldline-quadrature",
        "rotational_transform",
        {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0},
    ),
)


def _seed_real_catalog(tmp_path: Path) -> Catalog:
    """Onboard the six shipped manifests into a file-backed registry with REAL smoke.

    Mirrors the acceptance-suite substrate: a file-backed registry plus the injected
    reference smoke runtime so `onboard_shipped_manifests` runs each shipped solver
    through the real smoke gate and persists the entries (with their bidirectional
    cross-simulator equivalence pairs)."""
    catalog = Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=_LICENSE_DB,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    catalog.onboard_shipped_manifests()
    return catalog


def _experiment_spec(
    simulator_id: str, observable: str, baseline: dict[str, float]
) -> ExperimentSpec:
    """An ExperimentSpec whose baseline_config the cross-runner copies onto the sibling."""
    return ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime(2026, 5, 29, tzinfo=UTC),
        provenance_hash=_ZERO,
        parent_hashes=(),
        hypothesis_id=HypothesisId("HYP-1"),
        simulator_id=SimulatorId(simulator_id),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId(simulator_id),
            baseline_config=baseline,  # type: ignore[arg-type]
        ),
        fidelity_ladder=(
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=None,
            ),
        ),
        seed_set=(7,),
        success_metric=observable,
        kill_criteria=(f"{observable} out of bounds",),
    )


@pytest.mark.parametrize(
    ("domain", "primary_id", "sibling_id", "observable", "baseline"),
    _CROSS_SIM_PAIRS,
    ids=[pair[0] for pair in _CROSS_SIM_PAIRS],
)
def test_real_cross_simulator_agreement_for_active_domain(
    tmp_path: Path,
    domain: str,
    primary_id: str,
    sibling_id: str,
    observable: str,
    baseline: dict[str, float],
) -> None:
    """The production runner re-solves the catalog sibling and AGREES on the observable.

    Exercises the full production cross-sim path for a non-quantum domain: the REAL
    CatalogCrossSimulatorRunner selects the sibling from the REAL equivalence map and
    runs the REAL registered adapter, fed through the SAME check_cross_simulator call
    the portfolio makes. The primary value comes from a real primary solve (not a
    hand-picked literal), so the agreement verdict is computed from two independent
    real solves, not asserted into existence."""
    catalog = _seed_real_catalog(tmp_path)
    config = load_domain_config(domain)

    primary_spec = _experiment_spec(primary_id, observable, baseline)
    primary_artifacts = load(primary_id).run(primary_spec, tmp_path / "primary" / primary_id)
    primary_value = float(primary_artifacts.observables[observable])

    runner = CatalogCrossSimulatorRunner(
        catalog=catalog,
        experiment_spec=primary_spec,
        sandbox_dir=tmp_path / "cross" / primary_id,
    )
    result = check_cross_simulator(
        runner=runner,
        primary_simulator_id=primary_id,
        observable=observable,
        primary_value=primary_value,
        equivalence_map_version=catalog.version_hash(),
        config=config,
    )

    # A real independent sibling solve ran and the two simulators agree within the
    # equivalence-map tolerance — the cross-simulator defense is real for this domain.
    assert result.secondary_available is True
    assert result.comparison.secondary_simulator_id == sibling_id
    assert result.comparison.agreement is True
    assert result.outcome.passed is True
    assert result.outcome.error_class is None
    # The sibling re-solved the SAME problem (a real value, not a fabricated echo).
    assert result.comparison.secondary_value is not None


def test_portfolio_marks_cross_simulator_absent_when_no_secondary() -> None:
    """`cross_simulator_present` is emitted False when no secondary simulator ran.

    The True branch is proven in test_validation_typical_usage.py (a secondary runs and
    the field is True). Here a runner with no sibling makes the portfolio record the
    cross-sim check as unavailable; the named field must then be False AND stay in
    lock-step with the (None) comparison object the gate router reads."""
    candidate = make_candidate(
        "quantum1d-schrodinger-fd", seed_values={1: 0.5, 2: 0.5000001, 3: 0.4999999}
    )
    portfolio = ValidationPortfolio.mock_factory(cross_runner=StubCrossRunner(available=False))

    result = portfolio.run(
        make_hypothesis("ground_state_energy"),
        make_experiment("quantum1d-schrodinger-fd", "ground_state_energy"),
        candidate,
        CycleId("cycle-no-secondary"),
    )

    assert result.cross_simulator_present is False
    assert result.cross_sim_comparison is not None
    assert result.cross_sim_comparison.secondary_simulator_id is None
    result.verify_self()
