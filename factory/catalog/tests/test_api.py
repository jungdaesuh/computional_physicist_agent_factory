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


# --------------------------------------------------------------------------- G3


def test_empty_license_text_rejected_at_load(
    setup_catalog: tuple[Catalog, Path, Path],
) -> None:
    """A dependency with empty license_text is rejected at manifest LOAD (G3).

    Against the old schema (no min-length) an empty license_text passed the §5.2 phrase
    scan vacuously and onboarded; the validator now rejects it loudly. The manifest YAML
    is hand-written with a placeholder hash so onboard() reaches the load-time validator.
    """
    catalog, tmp_path, _ = setup_catalog
    manifest_dict = make_valid_manifest_dict("solver-empty-license")
    manifest_dict["dependency_graph"]["nodes"][0]["license_text"] = "   "  # whitespace only
    manifest_dir = tmp_path / "solver-empty-license"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.yaml").write_text(
        yaml.safe_dump({**manifest_dict, "manifest_hash": "0" * 64}), encoding="utf-8"
    )

    with pytest.raises(ManifestValidationError) as exc:
        catalog.onboard(manifest_dir / "manifest.yaml")
    assert "license_text" in str(exc.value)


# --------------------------------------------------------------------------- G4


def _file_catalog(registry_root: Path, license_db: Path) -> Catalog:
    """A file-backed (mock_mode=False) catalog sharing one registry/manifest tree.

    A deterministic MockContainerRuntime is injected so onboarding can build an image and
    reverify's base-image probe (step 1) can run: the mock registry echoes the pinned
    digest, so a non-tampered entry passes that step. The reference smoke runtime is
    injected so reverify's smoke step (step 2) runs without physics.
    """
    from factory.catalog.build import MockContainerRuntime

    return Catalog(
        registry_path=registry_root / "registry.sqlite",
        manifest_root=registry_root / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def _write_license_db(path: Path, *, licenses: list[str], snapshot_hash: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "licenses-osi.json").write_text(
        json.dumps({"licenses": licenses, "snapshot_hash": snapshot_hash}), encoding="utf-8"
    )
    (path / "redistributable-carveouts.json").write_text(
        json.dumps({"carve_outs": []}), encoding="utf-8"
    )
    return path


def test_reverify_quarantines_on_license_drift(tmp_path: Path) -> None:
    """A moved OSI snapshot that newly DENIES a dependency quarantines on reverify (G4).

    Onboard under an OSI list that approves MIT (snapshot snap-1). Re-open the same
    registry under a DIFFERENT snapshot (snap-2) whose OSI list no longer contains MIT.
    reverify_all sees the stored audit's snapshot (snap-1) != current (snap-2), re-runs
    the license audit, finds the now-unapproved MIT dependency, and quarantines — none of
    which the old smoke-only reverify did.
    """
    registry_root = tmp_path / "registry_root"
    onboard_db = _write_license_db(
        tmp_path / "osi_v1", licenses=["MIT", "Apache-2.0"], snapshot_hash="snap-1"
    )
    catalog = _file_catalog(registry_root, onboard_db)
    manifest_path = write_manifest_tree(
        tmp_path / "src" / "solver-drift", make_valid_manifest_dict("solver-drift")
    )
    catalog.onboard(manifest_path)
    assert {e.simulator_id for e in catalog.list_entries()} == {"solver-drift"}

    # The OSI list moved under the entry: MIT is no longer approved, new snapshot hash.
    drifted_db = _write_license_db(
        tmp_path / "osi_v2", licenses=["Apache-2.0"], snapshot_hash="snap-2"
    )
    drifted_catalog = _file_catalog(registry_root, drifted_db)

    report = drifted_catalog.reverify_all()

    assert "solver-drift" in report.entries_quarantined
    assert "solver-drift" not in report.entries_passed
    with pytest.raises(EntryQuarantined):
        drifted_catalog.get("solver-drift")


def test_reverify_no_quarantine_when_snapshot_unchanged(tmp_path: Path) -> None:
    """An unchanged OSI snapshot does NOT trigger a re-audit; the entry passes (G4).

    Guards the drift gate: reverify must re-audit ONLY when the snapshot moved, so an
    entry whose smoke + snapshot are stable stays active across reverify.
    """
    registry_root = tmp_path / "registry_root"
    license_db = _write_license_db(
        tmp_path / "osi", licenses=["MIT", "Apache-2.0"], snapshot_hash="snap-stable"
    )
    catalog = _file_catalog(registry_root, license_db)
    manifest_path = write_manifest_tree(
        tmp_path / "src" / "solver-stable", make_valid_manifest_dict("solver-stable")
    )
    catalog.onboard(manifest_path)

    report = catalog.reverify_all()

    assert "solver-stable" in report.entries_passed
    assert "solver-stable" not in report.entries_quarantined


def test_reverify_quarantines_on_base_image_sha_drift(tmp_path: Path) -> None:
    """A live runtime that resolves the base image to a DIFFERENT digest quarantines (G4).

    Simulates an upstream tag rewrite: onboarding records the pinned digest; at reverify a
    live runtime resolves that pin to a different served digest (§5.8 step 1), so the
    entry is quarantined before smoke even runs. The runtime builds normally (mock digest)
    but its resolve_base_image returns a deliberately-wrong SHA.
    """
    from factory.catalog.build import (
        BuildRequest,
        BuildResult,
        MockContainerRuntime,
        RuntimeKind,
    )

    class _DriftingRuntime:
        """Builds like the mock runtime but reports a rewritten base-image digest."""

        kind: RuntimeKind = "mock"

        def __init__(self) -> None:
            self._mock = MockContainerRuntime()

        def build_image(self, request: BuildRequest) -> BuildResult:
            return self._mock.build_image(request)

        def resolve_base_image(self, base_image_sha: str) -> str:
            del base_image_sha  # upstream tag was rewritten: serve a different digest
            return "sha256:" + "9" * 64

    registry_root = tmp_path / "registry_root"
    license_db = _write_license_db(
        tmp_path / "osi", licenses=["MIT", "Apache-2.0"], snapshot_hash="snap-1"
    )
    catalog = Catalog(
        registry_path=registry_root / "registry.sqlite",
        manifest_root=registry_root / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=_DriftingRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    manifest_path = write_manifest_tree(
        tmp_path / "src" / "solver-img-drift", make_valid_manifest_dict("solver-img-drift")
    )
    catalog.onboard(manifest_path)

    report = catalog.reverify_all()

    assert "solver-img-drift" in report.entries_quarantined
    assert any("base-image SHA drift" in note for note in report.notes)


def test_reverify_updates_last_reverified_at(tmp_path: Path) -> None:
    """reverify_all stamps last_reverified_at on a passing entry (was NULL before) (G4)."""
    registry_root = tmp_path / "registry_root"
    license_db = _write_license_db(
        tmp_path / "osi", licenses=["MIT", "Apache-2.0"], snapshot_hash="snap-1"
    )
    catalog = _file_catalog(registry_root, license_db)
    manifest_path = write_manifest_tree(
        tmp_path / "src" / "solver-ts", make_valid_manifest_dict("solver-ts")
    )
    entry = catalog.onboard(manifest_path)
    assert entry.last_reverified_at is None  # §5.8 step 4 had never run

    report = catalog.reverify_all()
    assert "solver-ts" in report.entries_passed

    refreshed = catalog.get("solver-ts")
    assert refreshed.last_reverified_at is not None
    assert refreshed.last_reverified_at == report.ran_at
