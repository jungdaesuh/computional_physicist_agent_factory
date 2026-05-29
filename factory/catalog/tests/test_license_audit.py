"""License auditor: full dependency-graph traversal, carve-outs, fail-loud deny.

Proves the auditor walks every declared transitive node, admits CC-BY-4/Public-
Domain DATA files with a documented carve-out, and fails LOUD on a
non-redistributable transitive dependency (an integrity boundary).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.catalog.api import Catalog, SimulatorManifest
from factory.catalog.errors import CatalogLicenseViolation
from factory.catalog.license import LicensePolicy, audit_manifest_dependencies
from factory.catalog.tests._manifest_helpers import (
    finalize_manifest_hash,
    make_valid_manifest_dict,
    write_manifest_tree,
)
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory

SHIPPED_LICENSE_DB = Path("factory/catalog/data")


def _shipped_policy() -> LicensePolicy:
    osi = frozenset(
        json.loads((SHIPPED_LICENSE_DB / "licenses-osi.json").read_text())["licenses"]
    )
    carveouts = tuple(
        json.loads((SHIPPED_LICENSE_DB / "redistributable-carveouts.json").read_text())[
            "carve_outs"
        ]
    )
    return LicensePolicy(osi_licenses=osi, carveouts=carveouts, snapshot_hash="snap")


def _manifest_with_nodes(
    simulator_id: str, nodes: list[dict[str, object]]
) -> SimulatorManifest:
    manifest_dict = make_valid_manifest_dict(simulator_id)
    manifest_dict["dependency_graph"]["nodes"] = nodes
    return SimulatorManifest(**finalize_manifest_hash(manifest_dict))


def test_auditor_traverses_full_graph_and_allows_carveout_data_file() -> None:
    """A BSD-3 code dep + a CC-BY-4 data dep with a carve-out audits as allow."""
    manifest = _manifest_with_nodes(
        "carveout-sim",
        [
            {
                "name": "numpy",
                "version": "2.4.6",
                "license": "BSD-3-Clause",
                "license_text": "BSD 3-Clause License ...",
                "source_url": "https://github.com/numpy/numpy",
                "is_data_file": False,
                "redistributable_in_container": True,
                "notes": None,
            },
            {
                "name": "codata-fundamental-constants",
                "version": "2022",
                "license": "CC-BY-4.0",
                "license_text": "Creative Commons Attribution 4.0 ...",
                "source_url": "https://physics.nist.gov/cuu/Constants/",
                "is_data_file": True,
                "redistributable_in_container": True,
                "notes": "CODATA constants data table.",
            },
        ],
    )
    report = audit_manifest_dependencies(manifest, _shipped_policy())
    assert report.overall_verdict == "allow"
    assert report.nodes_checked == 2


def test_auditor_denies_carveout_license_on_code_dependency() -> None:
    """A CC-BY-4 license on a CODE dep (is_data_file=False) is an automatic deny."""
    manifest = _manifest_with_nodes(
        "code-carveout-sim",
        [
            {
                "name": "some-code-lib",
                "version": "1.0",
                "license": "CC-BY-4.0",
                "license_text": "Creative Commons Attribution 4.0 ...",
                "source_url": "https://example.com",
                "is_data_file": False,
                "redistributable_in_container": True,
                "notes": None,
            }
        ],
    )
    report = audit_manifest_dependencies(manifest, _shipped_policy())
    assert report.overall_verdict == "deny"
    assert report.findings[0].verdict == "deny"


def test_onboarding_fails_loud_on_nonredistributable_transitive_dep(tmp_path: Path) -> None:
    """A non-redistributable transitive dep raises CatalogLicenseViolation pre-build."""
    license_db = tmp_path / "data"
    license_db.mkdir()
    (license_db / "licenses-osi.json").write_text(
        '{"licenses": ["MIT", "BSD-3-Clause"], "snapshot_hash": "s"}', encoding="utf-8"
    )
    (license_db / "redistributable-carveouts.json").write_text(
        '{"carve_outs": []}', encoding="utf-8"
    )
    catalog = Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    manifest_dict = make_valid_manifest_dict("nonredist-sim")
    manifest_dict["dependency_graph"]["nodes"] = [
        {
            "name": "numpy",
            "version": "2.4.6",
            "license": "BSD-3-Clause",
            "license_text": "BSD 3-Clause License ...",
            "source_url": "https://github.com/numpy/numpy",
            "is_data_file": False,
            "redistributable_in_container": True,
            "notes": None,
        },
        {
            "name": "gated-pseudopotentials",
            "version": "1.0",
            "license": "CC-BY-4.0",
            "license_text": "Creative Commons Attribution 4.0 ...",
            "source_url": "https://example.com/gated",
            "is_data_file": True,
            "redistributable_in_container": False,
            "notes": None,
        },
    ]
    manifest_path = write_manifest_tree(tmp_path / "nonredist-sim", manifest_dict)

    with pytest.raises(CatalogLicenseViolation) as exc:
        catalog.onboard(manifest_path)
    assert "gated-pseudopotentials" in str(exc.value)
