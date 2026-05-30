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


def _write_package_report(
    runs_root: Path, *, figure_paths: tuple[str, ...] = ()
) -> str:
    """Lay down a RunReport under the package cycle as the StateMachine does.

    Returns the report's content hash (its on-disk filename stem + addressable id).
    """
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
        figure_paths=figure_paths,
        bibtex="@article{cli2026, title={CLI}, year={2026}}",
        embedded_council_verdict_hashes=(),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    return write_artifact_atomic(
        art_dir, report.model_copy(update={"provenance_hash": report.compute_hash()})
    )


def test_package_cli_stages_tarball_after_human_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory package <hash>` stages the arXiv tarball once a G6 approve is recorded."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    report_hash = _write_package_report(runs_root)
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


def test_package_cli_refuses_unapproved_report_with_approval_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory package <hash>` on an UNAPPROVED report exits 5 (PackagingNotApproved).

    PackagingNotApproved subclasses ApprovalDenied, so the operator maps it to the
    approval-denied exit code (5) — NOT the generic catch-all (1). Proves the human
    G6 approval is a hard gate on the external arXiv handoff with a scriptable code.
    This fails against the old behavior (PackagingNotApproved → OTHER 1).
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    report_hash = _write_package_report(runs_root)
    # Deliberately record NO G6 decision.

    assert main(("package", report_hash)) == 5
    # The refusal staged no bundle (loud refusal, no side effect).
    assert not (runs_root / _PACKAGE_CYCLE_ID / "arxiv_staging").exists()


def test_package_cli_missing_figure_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory package <hash>` with a referenced-but-absent figure exits 4 (validation).

    A missing on-disk asset is a validation failure (FigureMissing), not a generic
    crash, so the CLI maps it to the validation exit code (4). This fails against the
    old behavior (FigureMissing → OTHER 1).
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    # Reference a .png that is never created on disk (arXiv-accepted format, but absent).
    report_hash = _write_package_report(
        runs_root, figure_paths=(str(tmp_path / "absent_fig.png"),)
    )
    live.record_g6_decision(
        decision="approve",
        report_hash=report_hash,
        operator="dr-operator",
        reason="signed-off",
        mock_mode=False,
    )

    assert main(("package", report_hash)) == 4


def test_budget_set_per_hypothesis_above_aggregate_exits_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`budget set --per-hypothesis-usd <above aggregate>` exits 2 (config), not 1.

    ``set_cap`` refuses a per-hypothesis cap above the aggregate (spec 013 §4.1) with
    ``BudgetConfigError`` — a CONFIG fault. The operator maps it to the config exit code
    (2) via ``_exit_code_for``, never crashing to the generic catch-all (1). Driven in
    mock mode so it is side-effect-isolated (the mock tracker still enforces the guard).
    This fails against the old behavior (BudgetConfigError → factory-state 3 or OTHER 1).
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))

    # Default aggregate is $500; a $1500 per-hypothesis cap is incoherent (the aggregate
    # tier would trip first), so set_cap rejects it.
    code = main(
        ("--mock-mode", "budget", "set", "--per-hypothesis-usd", "1500")
    )
    assert code == 2


def test_budget_set_raises_aggregate_first_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raising the aggregate AND per-hypothesis in one call is coherent → exit 0.

    Control for the config-exit test: the guard is not a blanket refusal — a
    high per-hypothesis cap is fine when the aggregate is raised to cover it in the same
    call, so a coherent ">$1k per-hyp" run still succeeds.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))

    code = main(
        (
            "--mock-mode",
            "budget",
            "set",
            "--aggregate-usd",
            "2000",
            "--per-hypothesis-usd",
            "1500",
        )
    )
    assert code == 0
