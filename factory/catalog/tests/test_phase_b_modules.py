from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from factory.catalog.api import Catalog, SimulatorManifest
from factory.catalog.build import BuildManager, MockContainerRuntime
from factory.catalog.errors import ManifestValidationError
from factory.catalog.license import LicensePolicy, audit_manifest_path
from factory.catalog.onboard import (
    DRAFT_SENTINEL,
    draft_manifest_yaml_from_proposal,
    propose_manifest_from_documentation,
    propose_manifest_from_repo,
)
from factory.catalog.smoke import SmokeBaseline, StaticSmokeRuntime, run_smoke_against_baseline
from factory.catalog.tests._manifest_helpers import make_valid_manifest_dict, write_manifest_tree
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory


def test_manifest_proposal_extraction_from_repo_files(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (tmp_path / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("numpy==2.0.0\npyyaml>=6\n", encoding="utf-8")

    proposal = propose_manifest_from_repo(
        tmp_path,
        simulator_id="stellarator-solver",
        domain="stellarator-mhd",
        computed_observables=("iota", "volume"),
    )

    assert proposal.dockerfile_path == "Dockerfile"
    assert proposal.license_path == "LICENSE"
    assert proposal.dependency_files == ("requirements.txt",)
    assert tuple(dep.name for dep in proposal.dependencies) == ("numpy", "pyyaml")
    assert len(proposal.proposal_hash) == 64


# ----------------------------------------------------------- G5 (autonomous draft)


def _mock_catalog_for_draft(tmp_path: Path) -> Catalog:
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True, exist_ok=True)
    (license_db / "licenses-osi.json").write_text(
        json.dumps({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "snap"}),
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        json.dumps({"carve_outs": []}), encoding="utf-8"
    )
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def test_draft_manifest_yaml_is_schema_shaped_with_human_sentinels(tmp_path: Path) -> None:
    """The draft carries the schema shape, extracted fields, and human sentinels (G5)."""
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (tmp_path / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")
    proposal = propose_manifest_from_repo(
        tmp_path, simulator_id="draft-sim", domain="quantum-1d", computed_observables=("iota",)
    )

    draft_yaml = draft_manifest_yaml_from_proposal(proposal)
    parsed = yaml.safe_load(draft_yaml)

    # Repo-extracted facts are carried through.
    assert parsed["simulator_id"] == "draft-sim"
    assert parsed["domain"] == "quantum-1d"
    assert parsed["capabilities"]["computed_observables"] == ["iota"]
    assert parsed["container_recipe"]["dockerfile_path"] == "Dockerfile"
    assert parsed["dependency_graph"]["nodes"][0]["name"] == "numpy"
    # Human-only fields are sentinels, NOT fabricated values.
    assert parsed["dependency_graph"]["nodes"][0]["license_text"] == DRAFT_SENTINEL
    assert parsed["container_recipe"]["base_image_sha"] == DRAFT_SENTINEL
    # manifest_hash is intentionally absent (the draft is not finalized).
    assert "manifest_hash" not in parsed


def test_draft_manifest_cannot_be_onboarded_until_a_human_finalizes_it(
    tmp_path: Path,
) -> None:
    """The drafted YAML is rejected by onboard() — autonomy drafts, the gate still blocks (G5)."""
    (tmp_path / "repo" / "schemas").mkdir(parents=True)
    (tmp_path / "repo" / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (tmp_path / "repo" / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")
    proposal = propose_manifest_from_repo(
        tmp_path / "repo",
        simulator_id="draft-sim",
        domain="quantum-1d",
        computed_observables=("iota",),
    )
    draft_yaml = draft_manifest_yaml_from_proposal(proposal)
    manifest_dir = tmp_path / "candidate" / "draft-sim"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.yaml").write_text(draft_yaml, encoding="utf-8")

    catalog = _mock_catalog_for_draft(tmp_path / "cat")
    # The header-less, sentinel-filled draft fails load/verify; nothing is onboarded.
    with pytest.raises(ManifestValidationError):
        catalog.onboard(manifest_dir / "manifest.yaml")
    assert catalog.list_entries() == []


def test_documentation_extraction_is_a_documented_open_research_stub() -> None:
    """The NL-from-documentation path is a loud NotImplementedError stub, not a fake (G5)."""
    with pytest.raises(NotImplementedError) as exc:
        propose_manifest_from_documentation("some upstream docs", "sim-x", "quantum-1d")
    assert "Phase C" in str(exc.value)


def test_cli_propose_writes_draft_and_does_not_onboard(tmp_path: Path) -> None:
    """`catalog propose` writes a draft file and never touches the registry (G5)."""
    from factory.catalog.cli import main

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")
    out_path = tmp_path / "draft.yaml"
    registry_path = tmp_path / "registry.sqlite"

    main(
        [
            "--registry-path",
            str(registry_path),
            "propose",
            "--repo-root",
            str(repo),
            "--simulator-id",
            "draft-sim",
            "--domain",
            "quantum-1d",
            "--observable",
            "iota",
            "--out",
            str(out_path),
        ]
    )

    parsed = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert parsed["simulator_id"] == "draft-sim"
    assert parsed["capabilities"]["computed_observables"] == ["iota"]
    # propose is draft-only: it must not have created a registry DB.
    assert not registry_path.exists()


def test_build_manager_uses_mock_runtime_without_docker(tmp_path: Path) -> None:
    manifest_path = write_manifest_tree(
        tmp_path / "solver-build", make_valid_manifest_dict("solver-build")
    )

    result = BuildManager(MockContainerRuntime()).build(manifest_path, attempt_id="attempt-1")

    assert result.image_sha.startswith("sha256:")


def test_license_auditor_allow_and_deny(tmp_path: Path) -> None:
    allow_manifest = make_valid_manifest_dict("solver-license-allow")
    deny_manifest = make_valid_manifest_dict("solver-license-deny")
    deny_manifest["dependency_graph"]["nodes"][0]["license"] = "LicenseRef-Proprietary"

    allow_path = tmp_path / "allow.yaml"
    deny_path = tmp_path / "deny.yaml"
    allow_path.write_text(yaml.dump(allow_manifest), encoding="utf-8")
    deny_path.write_text(yaml.dump(deny_manifest), encoding="utf-8")
    policy = LicensePolicy(
        osi_licenses=frozenset({"MIT", "Apache-2.0"}),
        carveouts=(),
        snapshot_hash="test-snapshot",
    )

    assert audit_manifest_path(allow_path, policy).overall_verdict == "allow"
    deny_report = audit_manifest_path(deny_path, policy)
    assert deny_report.overall_verdict == "deny"
    assert deny_report.findings[0].declared_license == "LicenseRef-Proprietary"


def test_smoke_runner_passes_and_fails_from_baseline_diff(tmp_path: Path) -> None:
    reference_path = tmp_path / "reference.json"
    reference_path.write_text(json.dumps({"residual": 1.0, "status": "ok"}), encoding="utf-8")
    baseline = SmokeBaseline(reference_path=reference_path, residual_tolerance=0.05)

    passed = run_smoke_against_baseline(
        StaticSmokeRuntime({"residual": 1.02, "status": "ok"}),
        image_sha="sha256:test",
        smoke_test_target="/smoke.sh",
        baseline=baseline,
        actual_output_path=tmp_path / "pass" / "actual.json",
        diff_path=tmp_path / "pass" / "diff.json",
    )
    failed = run_smoke_against_baseline(
        StaticSmokeRuntime({"residual": 1.20, "status": "ok"}),
        image_sha="sha256:test",
        smoke_test_target="/smoke.sh",
        baseline=baseline,
        actual_output_path=tmp_path / "fail" / "actual.json",
        diff_path=tmp_path / "fail" / "diff.json",
    )

    assert passed.passed is True
    assert passed.diff_path is None
    assert failed.passed is False
    assert failed.diff_path is not None


# ------------------------------------------------- G(B2-G1) cross-sim coverage SSOT


def _coverage_catalog(tmp_path: Path) -> Catalog:
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True, exist_ok=True)
    (license_db / "licenses-osi.json").write_text(
        json.dumps({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "snap"}),
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        json.dumps({"carve_outs": []}), encoding="utf-8"
    )
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def _onboard_solver(
    catalog: Catalog,
    tmp_path: Path,
    *,
    simulator_id: str,
    domain: str,
    observable: str,
    cross_simulator_id: str | None,
) -> None:
    manifest = make_valid_manifest_dict(simulator_id)
    manifest["domain"] = domain
    manifest["capabilities"]["computed_observables"] = [observable]
    manifest["cross_simulator_equivalence_map"] = (
        []
        if cross_simulator_id is None
        else [
            {
                "observable": observable,
                "cross_simulator_id": cross_simulator_id,
                "tolerance": 1.0e-5,
                "tolerance_kind": "relative",
            }
        ]
    )
    manifest_path = write_manifest_tree(tmp_path / "src" / simulator_id, manifest)
    catalog.onboard(manifest_path)


def test_cross_simulator_coverage_lists_only_bidirectionally_paired_domains(
    tmp_path: Path,
) -> None:
    """cross_simulator_coverage maps a domain only when ≥2 entries are paired (G B2-G1).

    Domain alpha has two entries bound by a bidirectional EquivalencePair on alpha-obs —
    cross-validatable. Domain beta has a single, unpaired entry — NOT cross-validatable,
    so beta is omitted entirely. This is the SPEC §11 acceptance predicate ("cross-sim
    enabled for ≥1 observable in each active domain"), asserted on output, not wiring.
    """
    catalog = _coverage_catalog(tmp_path)
    # alpha-0 first so alpha-1's pair to it persists bidirectionally at onboard.
    _onboard_solver(
        catalog, tmp_path, simulator_id="alpha-0", domain="alpha",
        observable="alpha-obs", cross_simulator_id=None,
    )
    _onboard_solver(
        catalog, tmp_path, simulator_id="alpha-1", domain="alpha",
        observable="alpha-obs", cross_simulator_id="alpha-0",
    )
    _onboard_solver(
        catalog, tmp_path, simulator_id="beta-0", domain="beta",
        observable="beta-obs", cross_simulator_id=None,
    )

    coverage = catalog.cross_simulator_coverage()

    assert coverage == {"alpha": ("alpha-obs",)}
    assert "beta" not in coverage


def test_cross_simulator_coverage_drops_quarantined_endpoint(tmp_path: Path) -> None:
    """Quarantining one paired endpoint removes the domain from coverage (G B2-G1).

    A pair needs two ACTIVE entries; once alpha-1 is quarantined, alpha can no longer
    cross-validate, so it drops out of the coverage map — proving the accessor reflects
    live ACTIVE state, not just persisted equivalence rows.
    """
    catalog = _coverage_catalog(tmp_path)
    _onboard_solver(
        catalog, tmp_path, simulator_id="alpha-0", domain="alpha",
        observable="alpha-obs", cross_simulator_id=None,
    )
    _onboard_solver(
        catalog, tmp_path, simulator_id="alpha-1", domain="alpha",
        observable="alpha-obs", cross_simulator_id="alpha-0",
    )
    assert "alpha" in catalog.cross_simulator_coverage()

    catalog.quarantine("alpha-1", "manual")

    assert "alpha" not in catalog.cross_simulator_coverage()


def test_phase_b_mock_catalog_scales_to_thirty_entries_across_six_domains(
    tmp_path: Path,
) -> None:
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True)
    (license_db / "licenses-osi.json").write_text(
        json.dumps({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot"}),
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        json.dumps({"carve_outs": []}),
        encoding="utf-8",
    )
    catalog = Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    domains = (
        "stellarator-mhd",
        "molecular-dynamics",
        "plasma-kinetics",
        "climate-fluid",
        "quantum-materials",
        "accelerator-beam",
    )

    for domain_index, domain in enumerate(domains):
        observable = f"{domain}-phase-b-observable"
        ids = tuple(f"{domain}-solver-{entry_index}" for entry_index in range(5))
        for entry_index, simulator_id in enumerate(ids):
            manifest = make_valid_manifest_dict(simulator_id)
            manifest["domain"] = domain
            manifest["display_name"] = f"Phase B {domain} Solver {entry_index}"
            manifest["capabilities"]["computed_observables"] = [observable]
            manifest["capabilities"]["supported_regimes"] = [f"domain-{domain_index}"]
            manifest["cross_simulator_equivalence_map"] = (
                []
                if entry_index == 0
                else [
                    {
                        "observable": observable,
                        "cross_simulator_id": ids[0],
                        "tolerance": 1.0e-5,
                        "tolerance_kind": "relative",
                    }
                ]
            )
            manifest_path = write_manifest_tree(
                tmp_path / "source_manifests" / simulator_id, manifest
            )
            catalog.onboard(manifest_path)

    active_entries = catalog.list_entries()
    onboarded_domains = set()
    for entry in active_entries:
        raw_manifest: object = yaml.safe_load(Path(entry.manifest_path).read_text(encoding="utf-8"))
        onboarded_domains.add(SimulatorManifest.model_validate(raw_manifest).domain)

    assert len(active_entries) == 30
    assert onboarded_domains == set(domains)
    for domain in domains:
        observable = f"{domain}-phase-b-observable"
        assert len(catalog.list_for_observable(observable)) == 5
        assert len(catalog.equivalence_pairs(observable)) >= 4
