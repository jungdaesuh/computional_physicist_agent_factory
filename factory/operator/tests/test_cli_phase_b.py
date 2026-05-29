"""CLI wiring tests for the Phase B operator surfaces (orchestrator integration).

These exercise the *thin CLI glue* that wires already-tested core logic into the
operator command line, asserting observable behavior end-to-end through ``main(argv)``:

- ``factory catalog onboard <manifest> [--approver ID]`` persists an auditable,
  content-addressed human-approval record bound to the manifest hash and onboards
  (spec 004 §5.4/§5.9 — the approval is an audit record, never an in-code branch).
- ``factory package <run-report-hash>`` (the G6 arXiv handoff) refuses an unknown /
  unapproved report and stages a tarball only after a human approve decision.

The packager + the onboarding ledger are unit-tested directly in ``test_release.py`` /
``factory/catalog/tests/test_onboarding_gate.py``; here we prove the CLI resolves the
runs root, parses the flags, and maps the exit codes correctly.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from factory.artifacts import HypothesisId, RunReport, write_artifact_atomic
from factory.catalog import (
    SHIPPED_MANIFEST_ROOT,
    SimulatorManifest,
    compute_manifest_hash,
    onboarding_decision,
)
from factory.operator import live
from factory.operator.cli import main

_REAL_MANIFEST = SHIPPED_MANIFEST_ROOT / "classical-orbit-rk" / "manifest.yaml"
_PACKAGE_CYCLE_ID = "cli-package-cycle"


def _expected_manifest_hash(manifest_path: Path) -> str:
    """The content hash the CLI binds the approval to (same path the CLI computes)."""
    manifest = SimulatorManifest.model_validate(
        yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    )
    return compute_manifest_hash(manifest)


def test_catalog_onboard_cli_persists_human_approval_bound_to_manifest_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`catalog onboard --approver X` activates the entry AND records X's approval.

    The decision is read back through the public ``onboarding_decision`` reader (not by
    parsing files), keyed on the exact manifest content hash the operator approved.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))

    code = main(
        ("--mock-mode", "catalog", "onboard", str(_REAL_MANIFEST), "--approver", "dr-curator")
    )

    assert code == 0
    record = onboarding_decision(
        _expected_manifest_hash(_REAL_MANIFEST), control_root=tmp_path / "_mock" / "catalog"
    )
    assert record is not None
    assert record.reviewer_id == "dr-curator"
    assert record.decision == "approve"
    assert record.simulator_id == "classical-orbit-rk"


def test_catalog_onboard_cli_approver_defaults_to_operator_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no --approver, the acting operator identity is recorded as the approver."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))
    monkeypatch.setenv("FACTORY_OPERATOR", "dr-default")

    code = main(("--mock-mode", "catalog", "onboard", str(_REAL_MANIFEST)))

    assert code == 0
    record = onboarding_decision(
        _expected_manifest_hash(_REAL_MANIFEST), control_root=tmp_path / "_mock" / "catalog"
    )
    assert record is not None
    assert record.reviewer_id == "dr-default"


def test_package_cli_refuses_unknown_report_with_validation_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory package <unknown-hash>` exits 4 (ReportNotFound → validation), no upload."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))

    assert main(("--mock-mode", "package", "deadbeef")) == 4


def test_package_cli_stages_tarball_after_human_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory package <hash>` stages the arXiv tarball once a G6 approve is recorded."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    art_dir = runs_root / _PACKAGE_CYCLE_ID / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    report = RunReport(
        artifact_type="RunReport",
        created_at=datetime(2026, 5, 23, 17, 10, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("H-CLI-PACKAGE"),
        title="CLI Packaging Study",
        abstract="External publication packaging via the CLI handoff...",
        latex_source="\\documentclass{article}\\begin{document}Body.\\end{document}",
        figure_paths=(),
        bibtex="@article{cli2026, title={CLI}, year={2026}}",
        embedded_council_verdict_hashes=(),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    report_hash = write_artifact_atomic(
        art_dir, report.model_copy(update={"provenance_hash": report.compute_hash()})
    )
    live.record_g6_decision(
        decision="approve",
        report_hash=report_hash,
        operator="dr-operator",
        reason="signed-off",
        mock_mode=False,
    )

    assert main(("package", report_hash)) == 0
    tarball = runs_root / _PACKAGE_CYCLE_ID / "arxiv_staging" / f"{report_hash}.tar.gz"
    assert tarball.is_file()
