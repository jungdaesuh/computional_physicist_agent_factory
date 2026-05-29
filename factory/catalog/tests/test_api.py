# test_api.py — Unit tests for the public API of catalog

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from factory.catalog.api import Catalog
from factory.catalog.errors import (
    CatalogLicenseViolation,
    CatalogLookupError,
    ContainerBuildFailed,
    EntryQuarantined,
    ManifestValidationError,
    SmokeTestFailed,
)
from factory.catalog.tests._manifest_helpers import make_valid_manifest_dict, write_manifest_tree
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory


@pytest.fixture
def setup_catalog(tmp_path: Path) -> tuple[Catalog, Path, Path]:
    """Prepares a test Catalog (real reference smoke runtime) and paths."""
    registry_path = tmp_path / "registry.sqlite"
    manifest_root = tmp_path / "manifests"
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True)

    with open(license_db / "licenses-osi.json", "w") as f:
        json.dump({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}, f)
    with open(license_db / "redistributable-carveouts.json", "w") as f:
        json.dump({"carve_outs": []}, f)

    catalog = Catalog(
        registry_path=registry_path,
        manifest_root=manifest_root,
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    return catalog, tmp_path, manifest_root


def test_manifest_validation_error(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """Verifies schema validation failure on malformed manifest dicts."""
    catalog, tmp_path, _ = setup_catalog
    manifest_dict = make_valid_manifest_dict("solver-invalid")
    del manifest_dict["display_name"]
    # write_manifest_tree finalizes the hash via the model, so a malformed dict
    # is rejected at write time; assert the same ManifestValidationError surface.
    manifest_dir = tmp_path / "solver-invalid"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_dict), encoding="utf-8")

    with pytest.raises(ManifestValidationError):
        catalog.onboard(manifest_dir / "manifest.yaml")


def test_missing_manifest_hash_is_rejected(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """A headerless manifest is rejected LOUD — no placeholder-hash bypass (G-05)."""
    catalog, tmp_path, _ = setup_catalog
    manifest_dir = tmp_path / "solver-headerless"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "Dockerfile").write_text("", encoding="utf-8")
    # Valid content but NO manifest_hash field -> must fail, not mint a hash.
    manifest_dict = make_valid_manifest_dict("solver-headerless")
    (manifest_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_dict), encoding="utf-8")

    with pytest.raises(ManifestValidationError) as exc:
        catalog.onboard(manifest_dir / "manifest.yaml")
    assert "missing manifest_hash" in str(exc.value)


def test_manifest_hash_drift_is_rejected(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """A tampered manifest (correct-looking hash, mutated content) fails LOUD."""
    catalog, tmp_path, _ = setup_catalog
    manifest_path = write_manifest_tree(
        tmp_path / "solver-drift", make_valid_manifest_dict("solver-drift")
    )
    # Mutate content AFTER the hash was computed -> recompute mismatch.
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    raw["display_name"] = "tampered display name"
    manifest_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ManifestValidationError) as exc:
        catalog.onboard(manifest_path)
    assert "drift" in str(exc.value)


def test_license_auditor_spdx_deny(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """A dependency with a non-OSI license fails onboarding before build/smoke."""
    catalog, tmp_path, _ = setup_catalog
    manifest_dict = make_valid_manifest_dict("solver-bad-license")
    manifest_dict["dependency_graph"]["nodes"][0]["license"] = "Proprietary-Commercial"
    manifest_path = write_manifest_tree(tmp_path / "solver-bad-license", manifest_dict)

    with pytest.raises(CatalogLicenseViolation) as exc_info:
        catalog.onboard(manifest_path)
    assert "Proprietary-Commercial" in str(exc_info.value)


def test_license_auditor_phrase_deny(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """A dependency carrying a non-redistributable phrase rider fails onboarding."""
    catalog, tmp_path, _ = setup_catalog
    manifest_dict = make_valid_manifest_dict("solver-phrase-deny")
    manifest_dict["dependency_graph"]["nodes"][0]["license_text"] = (
        "This software is MIT but academic use only."
    )
    manifest_path = write_manifest_tree(tmp_path / "solver-phrase-deny", manifest_dict)

    with pytest.raises(CatalogLicenseViolation) as exc_info:
        catalog.onboard(manifest_path)
    assert "academic use only" in str(exc_info.value)


def test_container_build_integrity_fail(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """Dockerfile RUN steps that disagree with install_steps_hash fail the build."""
    catalog, tmp_path, _ = setup_catalog
    # The manifest's install_steps_hash is for the default Dockerfile; write a
    # tree but overwrite the Dockerfile with a mismatching RUN line afterwards.
    manifest_path = write_manifest_tree(
        tmp_path / "solver-build-fail", make_valid_manifest_dict("solver-build-fail")
    )
    (manifest_path.parent / "Dockerfile").write_text(
        "RUN pip install something-new", encoding="utf-8"
    )

    with pytest.raises(ContainerBuildFailed):
        catalog.onboard(manifest_path)


def test_smoke_test_failure(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """A reference that disagrees with the solver output fails smoke LOUD (no canned verdict)."""
    catalog, tmp_path, _ = setup_catalog
    # Solver echoes observable_value=1.0; reference is 9.0 -> absolute residual 8.0
    # >> tolerance. Only the reference differs; the verdict is computed, not canned.
    manifest_path = write_manifest_tree(
        tmp_path / "solver-fail-smoke",
        make_valid_manifest_dict("solver-fail-smoke"),
        observable_value=1.0,
        reference_value=9.0,
    )

    with pytest.raises(SmokeTestFailed):
        catalog.onboard(manifest_path)


def test_lookup_and_quarantine_error(setup_catalog: tuple[Catalog, Path, Path]) -> None:
    """Verifies CatalogLookupError and EntryQuarantined exceptions."""
    catalog, tmp_path, _ = setup_catalog
    manifest_path = write_manifest_tree(
        tmp_path / "solver-quarantine", make_valid_manifest_dict("solver-quarantine")
    )
    catalog.onboard(manifest_path)

    with pytest.raises(CatalogLookupError):
        catalog.get("non-existent-solver")

    catalog.quarantine("solver-quarantine", "testing quarantine raise")

    with pytest.raises(EntryQuarantined):
        catalog.get("solver-quarantine")
