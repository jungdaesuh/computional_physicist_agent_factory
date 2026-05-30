"""Real substrate tests: onboard the 6 shipped manifests with REAL smoke.

These prove the catalog substrate is content-ful and the smoke gate is real:
- all six contract simulators onboard with their solver run through the smoke
  seam and compared to the pinned analytic reference (observed vs reference),
- a perturbed reference makes the SAME real solver output fail loud (no canned
  pass), and
- the three cross-simulator equivalence pairs are persisted bidirectionally.

The smoke runtime is injected with the real reference solvers (the W2-ADAPTER
adapters ship in a parallel wave); the catalog itself never computes physics.
"""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import pytest

from factory.catalog.api import Catalog, EntryStatus
from factory.catalog.errors import ManifestValidationError, SmokeTestFailed
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory

SHIPPED_MANIFEST_ROOT = Path("factory/catalog/manifests")
LICENSE_DB = Path("factory/catalog/data")

SIMULATOR_IDS = (
    "quantum1d-schrodinger-fd",
    "quantum1d-schrodinger-numerov",
    "classical-orbit-rk",
    "classical-orbit-symplectic",
    "fieldline-biotsavart",
    "fieldline-quadrature",
)

EQUIVALENCE_PAIRS = (
    ("ground_state_energy", "quantum1d-schrodinger-fd", "quantum1d-schrodinger-numerov"),
    ("orbital_energy_drift", "classical-orbit-rk", "classical-orbit-symplectic"),
    ("rotational_transform", "fieldline-biotsavart", "fieldline-quadrature"),
)


def _catalog(tmp_path: Path) -> Catalog:
    """A real (non-mock) catalog over a tmp registry + the shipped license db."""
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=LICENSE_DB,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def test_six_shipped_manifests_onboard_with_real_smoke(tmp_path: Path) -> None:
    """Every shipped manifest onboards; its solver output matches the reference."""
    catalog = _catalog(tmp_path)

    for simulator_id in SIMULATOR_IDS:
        source = SHIPPED_MANIFEST_ROOT / simulator_id
        entry = catalog.onboard(source / "manifest.yaml")
        assert entry.simulator_id == simulator_id
        assert entry.status == EntryStatus.ACTIVE
        # Real smoke ran: the record carries a measured residual within tolerance,
        # produced by comparing the solver output to the analytic reference.
        assert entry.last_smoke_test.passed is True
        assert entry.last_smoke_test.diff_path is None
        assert entry.last_smoke_test.image_sha.startswith("sha256:")
        # image_sha is a real deterministic build digest, not the canned literal.
        assert entry.last_smoke_test.image_sha != "sha256:successful_smoke_test"

    active = catalog.list_entries(EntryStatus.ACTIVE)
    assert {e.simulator_id for e in active} == set(SIMULATOR_IDS)


def test_observed_smoke_residuals_are_within_tolerance(tmp_path: Path) -> None:
    """The measured residuals are small and real (E0, drift, iota all converge)."""
    catalog = _catalog(tmp_path)
    residuals: dict[str, float] = {}
    for simulator_id in SIMULATOR_IDS:
        entry = catalog.onboard(SHIPPED_MANIFEST_ROOT / simulator_id / "manifest.yaml")
        residuals[simulator_id] = entry.last_smoke_test.max_field_residual

    # FD is grid-limited (~6e-6 relative); the rest converge much tighter.
    assert residuals["quantum1d-schrodinger-fd"] < 1.0e-4
    assert residuals["quantum1d-schrodinger-numerov"] < 1.0e-6
    assert residuals["classical-orbit-rk"] < 1.0e-8
    assert residuals["classical-orbit-symplectic"] < 1.0e-6
    assert residuals["fieldline-biotsavart"] < 1.0e-6
    assert residuals["fieldline-quadrature"] < 1.0e-8


def test_every_shipped_domain_has_cross_simulator_coverage(tmp_path: Path) -> None:
    """Each shipped domain exposes ≥1 cross-validatable observable (SPEC §11 SSOT).

    The 6 real sims span 3 domains, each a bidirectionally-paired couple on one shared
    observable. ``cross_simulator_coverage()`` is the single source of truth the
    validation/state-machine layers read to tick "cross-sim enabled for ≥1 observable in
    each active domain"; this asserts it on the real substrate (no fabricated manifests).
    """
    catalog = _catalog(tmp_path)
    catalog.onboard_shipped_manifests()

    coverage = catalog.cross_simulator_coverage()

    # The three shipped domains each expose their one paired observable.
    assert coverage["quantum-1d"] == ("ground_state_energy",)
    assert coverage["classical-dynamics"] == ("orbital_energy_drift",)
    assert coverage["plasma-fieldline"] == ("rotational_transform",)


def test_three_equivalence_pairs_persist_bidirectionally(tmp_path: Path) -> None:
    """The cross-simulator equivalence map is content-ful (G4 precondition)."""
    catalog = _catalog(tmp_path)
    for simulator_id in SIMULATOR_IDS:
        catalog.onboard(SHIPPED_MANIFEST_ROOT / simulator_id / "manifest.yaml")

    for observable, sim_a, sim_b in EQUIVALENCE_PAIRS:
        pairs = catalog.equivalence_pairs(observable)
        directed = {(observable, p.cross_simulator_id) for p in pairs}
        # both directions present
        assert (observable, sim_a) in directed
        assert (observable, sim_b) in directed
        # every equivalence pair records an informative (non-empty) agreement note —
        # behavior ("the map is content-ful"), not a brittle pinned phrase
        assert all(p.notes and p.notes.strip() for p in pairs)


def test_real_smoke_fails_loud_on_reference_drift(tmp_path: Path) -> None:
    """A perturbed reference makes the same real solver fail the smoke gate.

    Proves the verdict is computed from the residual, not canned: only the
    reference number changed; the solver and tolerance are untouched.
    """
    catalog = _catalog(tmp_path)
    simulator_id = "classical-orbit-rk"

    # Copy the shipped tree into a writable source dir and corrupt only the
    # reference value (drift = 0.5 >> 1e-8 absolute tolerance for a ~0 drift).
    source = tmp_path / "src" / simulator_id
    shutil.copytree(SHIPPED_MANIFEST_ROOT / simulator_id, source)
    reference_path = source / "smoke" / "reference_output.json"
    reference_path.write_text(
        '{"observables": {"orbital_energy_drift": 0.5}}\n', encoding="utf-8"
    )

    with pytest.raises(SmokeTestFailed) as exc:
        catalog.onboard(source / "manifest.yaml")
    assert "classical-orbit-rk" in str(exc.value)
    assert simulator_id not in {e.simulator_id for e in catalog.list_entries()}


def test_reverify_quarantines_on_reference_drift(tmp_path: Path) -> None:
    """Reverification quarantines (does not raise) when smoke regresses."""
    catalog = _catalog(tmp_path)
    catalog.onboard(SHIPPED_MANIFEST_ROOT / "fieldline-quadrature" / "manifest.yaml")

    # Corrupt the reference now living under manifest_root, then reverify.
    reference_path = (
        catalog.manifest_root / "fieldline-quadrature" / "smoke" / "reference_output.json"
    )
    reference_path.write_text(
        '{"observables": {"rotational_transform": 0.9}}\n', encoding="utf-8"
    )

    report = catalog.reverify_all()
    assert "fieldline-quadrature" in report.entries_quarantined
    assert "fieldline-quadrature" not in report.entries_passed


# ==========================================================================
# Thread-safety: the catalog connection survives the gate worker thread
# ==========================================================================


def test_catalog_reads_work_from_a_different_thread(tmp_path: Path) -> None:
    """A catalog built on the main thread is readable from a worker thread.

    The spec-003 §5.2 orchestrator runs each gate body inside a per-gate-timeout
    WORKER THREAD; the live G0/G1.5/G2.5 catalog reads happen there, on a different
    thread than the one that constructed the Catalog. Before the ``check_same_thread``
    fix this raised ``sqlite3.ProgrammingError`` ("created in thread ... used in
    thread ..."); this test fails against that old behavior. Uses a file-backed
    (mock_mode=False) registry — the production handle shape the gates read.
    """
    from factory.catalog.build import MockContainerRuntime

    catalog = Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=LICENSE_DB,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    catalog.onboard(SHIPPED_MANIFEST_ROOT / "fieldline-biotsavart" / "manifest.yaml")

    observed: dict[str, object] = {}

    def read_from_worker() -> None:
        # The exact reads the live gates issue from their worker thread.
        observed["ids"] = sorted(e.simulator_id for e in catalog.list_entries())
        observed["version_hash"] = catalog.version_hash()
        observed["for_observable"] = [
            e.simulator_id for e in catalog.list_for_observable("rotational_transform")
        ]
        observed["error"] = None

    worker = threading.Thread(target=read_from_worker)
    worker.start()
    worker.join()

    # No ProgrammingError crossed the thread boundary, and the reads returned the
    # real onboarded entry (the cross-thread handoff produced correct data).
    assert observed["error"] is None
    assert observed["ids"] == ["fieldline-biotsavart"]
    assert observed["for_observable"] == ["fieldline-biotsavart"]
    assert isinstance(observed["version_hash"], str) and observed["version_hash"]


# ==========================================================================
# Substrate SSOT: seed exactly the six real sims; firewall the echo fixtures
# ==========================================================================


def test_onboard_shipped_manifests_seeds_exactly_the_six_real_sims(tmp_path: Path) -> None:
    """``onboard_shipped_manifests`` populates the substrate with the six real sims."""
    catalog = _catalog(tmp_path)

    entries = catalog.onboard_shipped_manifests()

    assert {e.simulator_id for e in entries} == set(SIMULATOR_IDS)
    assert {e.simulator_id for e in catalog.list_entries(EntryStatus.ACTIVE)} == set(SIMULATOR_IDS)
    # No echo fixture was seeded — the live selector will rank only real sims.
    assert "sim_a" not in {e.simulator_id for e in entries}
    assert "sim_b" not in {e.simulator_id for e in entries}


def test_live_catalog_refuses_echo_fixture_onboarding(tmp_path: Path) -> None:
    """A live (no-test-seam) catalog rejects an echo-fixture id; a mock one accepts it.

    Echo fixtures (sim_a/sim_b) compute no real physics; admitting them into the live
    substrate would let the selector rank a fake against the real simulators. The
    firewall keys on the catalog's posture, not the manifest content, so the SAME
    manifest tree is refused live and accepted in mock mode.
    """
    from factory.selector.tests.test_api import create_and_onboard_sim

    live_catalog = Catalog(
        registry_path=tmp_path / "live" / "registry.sqlite",
        manifest_root=tmp_path / "live" / "manifests",
        license_db_path=LICENSE_DB,
        builder_backend="mock",
        mock_mode=False,  # live posture, and NO injected smoke seam
    )
    with pytest.raises(ManifestValidationError, match="echo-fixture"):
        create_and_onboard_sim(live_catalog, tmp_path / "live", "sim_a", ["iota"])

    # The same echo fixture onboards fine into a mock-posture catalog (test paths rely
    # on sim_a/sim_b), so existing mock-mode coverage is preserved.
    mock_catalog = _catalog(tmp_path / "mock")
    create_and_onboard_sim(mock_catalog, tmp_path / "mock", "sim_a", ["iota"])
    assert "sim_a" in {e.simulator_id for e in mock_catalog.list_entries()}
