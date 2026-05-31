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
    CheckId,
    ControlDefinition,
    CycleId,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
    ValidationVerdict,
)
from factory.catalog import Catalog, EquivalencePair
from factory.catalog.build import MockContainerRuntime
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.validation import ValidationPortfolio, run_portfolio
from factory.validation.candidate import candidate_from_artifacts
from factory.validation.checks.cross_simulator import SecondaryRun, check_cross_simulator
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


class _FixedSecondaryRunner:
    """Returns a `mixed` SecondaryRun at a fixed value, carrying the two distinct legs.

    A thin seam to feed check_cross_simulator a `mixed` SecondaryRun whose distinct
    legs were produced by the REAL `CatalogCrossSimulatorRunner._split_tolerance`, so
    the check's ASME max-rule is exercised on the real split (not a hand-built one)."""

    def __init__(self, secondary_value: float, secondary: SecondaryRun) -> None:
        self._secondary = SecondaryRun(
            secondary_simulator_id=secondary.secondary_simulator_id,
            secondary_value=secondary_value,
            tolerance=secondary.tolerance,
            tolerance_kind=secondary.tolerance_kind,
            tolerance_relative=secondary.tolerance_relative,
            tolerance_absolute=secondary.tolerance_absolute,
        )

    def run_secondary(self, *, primary_simulator_id: str, observable: str) -> SecondaryRun:
        del primary_simulator_id, observable
        return self._secondary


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


@pytest.mark.parametrize(
    ("domain", "primary_id", "sibling_id", "observable", "baseline"),
    _CROSS_SIM_PAIRS,
    ids=[pair[0] for pair in _CROSS_SIM_PAIRS],
)
def test_run_portfolio_cross_sim_present_for_classical_and_fieldline(
    tmp_path: Path,
    domain: str,
    primary_id: str,
    sibling_id: str,
    observable: str,
    baseline: dict[str, float],
) -> None:
    """`run_portfolio` runs a REAL sibling solve and agrees for the two non-quantum domains.

    Closes the E2E gap: quantum-1d was the only domain proven cross-sim through the
    production `run_portfolio` entry point. Here run_portfolio builds its OWN real
    CatalogCrossSimulatorRunner (no stub override) from the REAL seeded catalog, which
    finds the sibling via the real equivalence map and re-solves with the real adapter.
    The named SPEC §2 field `cross_simulator_present` must be True and the comparison's
    `agreement` must be True — two independent real solves, not an asserted literal."""
    catalog = _seed_real_catalog(tmp_path)

    primary_spec = _experiment_spec(primary_id, observable, baseline)
    primary_sandbox = tmp_path / "primary" / primary_id
    primary_artifacts = load(primary_id).run(primary_spec, primary_sandbox)
    primary_value = float(primary_artifacts.observables[observable])

    # A real promote-time candidate whose artifact path lives under tmp, so the
    # portfolio's real cross-runner sandboxes the sibling solve beside it. The 3-seed
    # ensemble pins the real primary value so the statistical check has a real input.
    candidate = candidate_from_artifacts(
        primary_artifacts,
        hypothesis_id=HypothesisId("HYP-1"),
        primary_simulator_id=primary_id,
        pre_registered_metric_name=observable,
        seed_values={1: primary_value, 2: primary_value, 3: primary_value},
        candidate_artifact_path=tmp_path / "candidate" / primary_id / "run_artifacts.json",
    )

    result = run_portfolio(
        hypothesis=make_hypothesis(observable),
        experiment=primary_spec,
        candidate_run_output=candidate,
        cycle_id=CycleId(f"cycle-e2e-{domain}"),
        catalog=catalog,
    )

    # The production runner re-solved the catalog sibling and the two simulators agree.
    assert result.cross_simulator_present is True
    assert result.cross_sim_comparison is not None
    assert result.cross_sim_comparison.secondary_simulator_id == sibling_id
    assert result.cross_sim_comparison.agreement is True
    result.verify_self()


def test_run_portfolio_cross_sim_disagreement_classical_orbit(tmp_path: Path) -> None:
    """`run_portfolio` runs a REAL sibling solve that DISAGREES, failing the verdict.

    Companion to the agreement E2E above: drives ONE genuine two-solve DISAGREEMENT
    all the way through the production `run_portfolio` with the REAL seeded catalog
    (no stub, no monkeypatch, no contrived tolerance). The divergence is REAL physics,
    not asserted into existence:

      - Primary `classical-orbit-rk` (scipy DOP853 adaptive RK at rtol=1e-12) conserves
        energy to drift ~1e-12 for ANY orbit — its accuracy adapts to the dynamics.
      - Sibling `classical-orbit-symplectic` (velocity-Verlet) integrates at the oracle
        tier's FIXED dt=1e-4 (classical_verlet_tier_config). Its bounded energy drift is
        oscillatory, not vanishing, and GROWS as the orbit tightens because a fixed dt
        becomes coarse relative to faster dynamics (manifest pathology
        `classical-verlet-resonant-step-aliasing`, detection_hint `dt > T/50`).

    `semi_major_axis=0.01` (vs the agreement test's 1.0) is the only physics knob both
    adapters read from `baseline_config` (both `problem_config`s pull semi_major_axis +
    gravitational_parameter; dt is a tier knob, NOT plumbed through baseline_config).
    At a=0.01 the period shrinks ~1000x, so the fixed-dt symplectic drift measured here
    is ~1.23e-3 while RK stays ~1.23e-12 — a delta ~1.23e-3, roughly 123x the REAL
    equivalence-pair tolerance (1e-5 absolute, from both classical manifests). That is
    deep inside the divergence band (the boundary is ~a=0.02 at exactly 1x tol), so the
    verdict does not hinge on a knife-edge: it is a genuine, robust two-solve mismatch.

    Asserts the PUBLIC ValidationResult surface: `cross_simulator_present` True (a real
    sibling actually solved), `cross_sim_comparison.agreement` False (the two real
    values differ beyond tolerance), and the overall `verdict` FAIL — the disagreement
    propagates to the public verdict, not just an internal step."""
    catalog = _seed_real_catalog(tmp_path)

    primary_id = "classical-orbit-rk"
    sibling_id = "classical-orbit-symplectic"
    observable = "orbital_energy_drift"
    # A tight, fast orbit: fixed-dt symplectic drift grows past 1e-5 while adaptive RK
    # stays ~1e-12. semi_major_axis is the shared physics knob both solvers read.
    baseline = {"semi_major_axis": 0.01, "gravitational_parameter": 1.0}

    primary_spec = _experiment_spec(primary_id, observable, baseline)
    primary_sandbox = tmp_path / "primary" / primary_id
    primary_artifacts = load(primary_id).run(primary_spec, primary_sandbox)
    primary_value = float(primary_artifacts.observables[observable])

    candidate = candidate_from_artifacts(
        primary_artifacts,
        hypothesis_id=HypothesisId("HYP-1"),
        primary_simulator_id=primary_id,
        pre_registered_metric_name=observable,
        seed_values={1: primary_value, 2: primary_value, 3: primary_value},
        candidate_artifact_path=tmp_path / "candidate" / primary_id / "run_artifacts.json",
    )

    result = run_portfolio(
        hypothesis=make_hypothesis(observable),
        experiment=primary_spec,
        candidate_run_output=candidate,
        cycle_id=CycleId("cycle-e2e-disagreement"),
        catalog=catalog,
    )

    # A REAL independent sibling solve ran (not a no-secondary skip).
    assert result.cross_simulator_present is True
    assert result.cross_sim_comparison is not None
    assert result.cross_sim_comparison.secondary_simulator_id == sibling_id

    # The two real solves differ beyond the REAL 1e-5 absolute equivalence tolerance.
    comparison = result.cross_sim_comparison
    assert comparison.agreement is False
    assert comparison.tolerance is not None
    assert comparison.tolerance == pytest.approx(1e-5)  # the manifest's real pair tol
    assert comparison.primary_value is not None
    assert comparison.secondary_value is not None
    real_delta = abs(comparison.primary_value - comparison.secondary_value)
    assert real_delta > comparison.tolerance  # a genuine mismatch, not asserted-equal
    # Sanity: the symplectic sibling diverged (large bounded drift), RK conserved (~0).
    assert comparison.secondary_value > 1e-4
    assert comparison.primary_value < 1e-6

    # The PUBLIC verdict reflects the disagreement (fail-closed); not just an internal
    # step. The named cross-sim check is the failing, non-skipped one driving it.
    assert result.verdict is ValidationVerdict.FAIL
    assert result.overall_verdict == "fail"
    cross_outcome = next(
        outcome
        for outcome in result.per_check_outcomes
        if outcome.check_id == CheckId.CROSS_SIMULATOR
    )
    assert cross_outcome.passed is False
    assert cross_outcome.skipped is False
    assert cross_outcome.error_class == "CrossSimulatorDisagreement"
    result.verify_self()


def test_mixed_pair_uses_both_legs_via_runner(tmp_path: Path) -> None:
    """`_split_tolerance` returns DISTINCT legs for a `mixed` pair, governing the max-rule.

    Before the fix the runner degenerated a `mixed` pair to one scalar; now it returns
    both legs intact, and check_cross_simulator applies the ASME V&V 20 max-rule
    max(relative*|primary|, absolute). This pins that the two legs are independently
    load-bearing: with a tiny relative leg the ABSOLUTE leg governs, so a |delta| just
    inside the absolute leg AGREES while one just outside DISAGREES. A legacy `mixed`
    pair with no legs falls back to the single scalar (back-compat), proven too."""
    runner = CatalogCrossSimulatorRunner(
        catalog=_seed_real_catalog(tmp_path),
        experiment_spec=make_experiment("classical-orbit-rk", "orbital_energy_drift"),
        sandbox_dir=tmp_path / "cross",
    )

    distinct = EquivalencePair(
        observable="orbital_energy_drift",
        cross_simulator_id="classical-orbit-symplectic",
        tolerance=0.0,
        tolerance_kind="mixed",
        tolerance_relative=1e-15,
        tolerance_absolute=1.0,
    )
    relative_leg, absolute_leg = runner._split_tolerance(distinct)
    assert relative_leg == 1e-15
    assert absolute_leg == 1.0  # NOT degenerated to the single `tolerance` (0.0)

    template = SecondaryRun(
        secondary_simulator_id="classical-orbit-symplectic",
        secondary_value=0.0,
        tolerance=distinct.tolerance,
        tolerance_kind="mixed",
        tolerance_relative=relative_leg,
        tolerance_absolute=absolute_leg,
    )
    config = load_domain_config("classical-dynamics")
    # The absolute leg (1.0) dominates the negligible relative leg: a |delta| of 0.5
    # agrees (inside 1.0), a |delta| of 1.5 disagrees (outside 1.0). Both legs in force.
    agree = check_cross_simulator(
        runner=_FixedSecondaryRunner(2.0, template),
        primary_simulator_id="classical-orbit-rk",
        observable="orbital_energy_drift",
        primary_value=2.5,
        equivalence_map_version="v-mixed",
        config=config,
    )
    assert agree.comparison.tolerance == 1.0  # max-rule picked the absolute leg
    assert agree.comparison.agreement is True

    disagree = check_cross_simulator(
        runner=_FixedSecondaryRunner(4.0, template),
        primary_simulator_id="classical-orbit-rk",
        observable="orbital_energy_drift",
        primary_value=2.5,
        equivalence_map_version="v-mixed",
        config=config,
    )
    assert disagree.comparison.agreement is False

    # Back-compat: a legacy `mixed` pair with no distinct legs degenerates to the single
    # scalar (both legs equal `tolerance`), so an older registry row never loses force.
    legacy = EquivalencePair(
        observable="orbital_energy_drift",
        cross_simulator_id="classical-orbit-symplectic",
        tolerance=0.25,
        tolerance_kind="mixed",
    )
    assert runner._split_tolerance(legacy) == (0.25, 0.25)
