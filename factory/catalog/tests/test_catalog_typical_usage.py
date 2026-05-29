# test_catalog_typical_usage.py — Integration test showing typical usage
#
# This test acts as live documentation for the module's public API. It onboards
# two mock solvers through the REAL pipeline (validate -> license -> build ->
# smoke -> persist), where smoke runs the solver through the execution seam (a
# reference runtime here) and compares to a pinned reference — no canned verdict.

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from factory.catalog.api import Catalog, EntryStatus
from factory.catalog.errors import EntryQuarantined
from factory.catalog.tests._manifest_helpers import make_valid_manifest_dict, write_manifest_tree
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory

logger = logging.getLogger("factory.catalog.tests")

# Re-exported for the sibling test modules that build on this helper.
__all__ = ["make_valid_manifest_dict"]


def _mock_catalog(tmp_path: Path) -> Catalog:
    """A mock catalog wired with the real reference smoke runtime."""
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True, exist_ok=True)
    (license_db / "licenses-osi.json").write_text(
        '{"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}',
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        '{"carve_outs": []}', encoding="utf-8"
    )
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def test_catalog_typical_usage(tmp_path: Path) -> None:
    """Demonstrates typical usage of the catalog module."""
    logger.info("Running typical usage test for catalog")
    catalog = _mock_catalog(tmp_path)

    # Onboard solver-a (smoke runs the echo reference solver against a matching
    # reference value -> passes for real).
    solver_a_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a",
        make_valid_manifest_dict("solver-a"),
    )
    entry = catalog.onboard(solver_a_path)
    assert entry.simulator_id == "solver-a"
    assert entry.status == EntryStatus.ACTIVE
    assert entry.image_sha.startswith("sha256:")
    assert entry.last_smoke_test.passed is True

    retrieved = catalog.get("solver-a")
    assert retrieved.simulator_id == "solver-a"
    assert retrieved.manifest_hash == entry.manifest_hash

    active_entries = catalog.list_entries(EntryStatus.ACTIVE)
    assert len(active_entries) == 1
    assert active_entries[0].simulator_id == "solver-a"

    obs_entries = catalog.list_for_observable("mean_observable")
    assert len(obs_entries) == 1
    assert obs_entries[0].simulator_id == "solver-a"

    v_hash = catalog.version_hash()
    assert len(v_hash) == 64

    # Onboard solver-b declaring the reverse equivalence pair on mean_observable.
    solver_b_dict = make_valid_manifest_dict("solver-b")
    solver_b_dict["cross_simulator_equivalence_map"] = [
        {
            "observable": "mean_observable",
            "cross_simulator_id": "solver-a",
            "tolerance": 1.0e-5,
            "tolerance_kind": "relative",
        }
    ]
    solver_b_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-b", solver_b_dict
    )
    catalog.onboard(solver_b_path)

    pairs = catalog.equivalence_pairs("mean_observable")
    assert len(pairs) == 2  # both directions a->b and b->a exist now

    report = catalog.reverify_all()
    assert report.entries_checked == 2
    assert len(report.entries_passed) == 2

    catalog.quarantine("solver-a", "manually triggered")
    with pytest.raises(EntryQuarantined):
        catalog.get("solver-a")
