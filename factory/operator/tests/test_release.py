"""Tests for the arXiv submission packager (spec 015 / spec 011 §2 — G6 handoff).

The packager (``factory.operator.release.package_arxiv_submission``) is the operator's
external-publication router: it stages an arXiv-ready ``.tar.gz`` from an APPROVED
RunReport and makes NO network call (the upload is the human's out-of-band step).

Every assertion is on observable behavior — the on-disk tarball + its real members, the
manifest contents, and the loud refusal/raise on an unapproved or incomplete report —
never on mock interactions. The approval gate is exercised through the REAL seam
(``live.record_g6_decision`` writes the same FactoryControlEvent the G6 dispatcher
reads), proving the packager honors the same human-approval SSOT as the state machine.
"""

from __future__ import annotations

import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.artifacts import HypothesisId, RunReport, write_artifact_atomic
from factory.operator import live
from factory.operator.release import (
    FigureMissing,
    PackagingNotApproved,
    ReportNotFound,
    UnsupportedFigureFormat,
    package_arxiv_submission,
)

_CYCLE_ID = "live-cycle-release-test"
_DEFAULT_LATEX = "\\documentclass{article}\\begin{document}Body.\\end{document}"


def _write_report(
    runs_root: Path,
    *,
    figure_paths: tuple[str, ...] = (),
    latex_source: str = _DEFAULT_LATEX,
) -> str:
    """Lay down a RunReport as the StateMachine does (content-addressed <hash>.json).

    Returns the report's provenance hash (its on-disk filename stem + addressable id).
    """
    art_dir = runs_root / _CYCLE_ID / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    report = RunReport(
        artifact_type="RunReport",
        created_at=datetime(2026, 5, 23, 17, 10, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("H-STELLA-RELEASE"),
        title="Stellarator Release Study",
        abstract="We study external publication packaging...",
        latex_source=latex_source,
        figure_paths=figure_paths,
        bibtex="@article{stella2026, title={Stellarator}, year={2026}}",
        embedded_council_verdict_hashes=(),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    return write_artifact_atomic(
        art_dir, report.model_copy(update={"provenance_hash": report.compute_hash()})
    )


def _approve(report_hash: str) -> None:
    """Record a REAL G6 approve decision for the report (the operator seam, live root).

    ``record_g6_decision`` resolves the report hash to its owning cycle and writes the
    approve event with ``target_id == cycle_id`` — exactly what ``_latest_g6_decision``
    (the packager's gate) matches on.
    """
    live.record_g6_decision(
        decision="approve",
        report_hash=report_hash,
        operator="dr-operator",
        reason="signed-off",
        mock_mode=False,
    )


def _reject(report_hash: str) -> None:
    """Record a REAL G6 reject decision for the report (keeps it internal-only)."""
    live.record_g6_decision(
        decision="reject",
        report_hash=report_hash,
        operator="dr-operator",
        reason="needs more validation seeds",
        mock_mode=False,
    )


def test_approved_report_yields_tarball_with_tex_bib_figures_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packaging an APPROVED report stages a tarball with tex+bib+figures+manifest."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))

    figure = tmp_path / "fig_iota.png"
    figure.write_bytes(b"\x89PNG\r\n\x1a\n fake-figure-bytes")
    report_hash = _write_report(runs_root, figure_paths=(str(figure),))
    _approve(report_hash)

    tarball = package_arxiv_submission(
        report_hash, runs_root=runs_root, staging_root=runs_root
    )

    # The tarball lands in the per-cycle staging tree.
    assert tarball.is_file()
    assert tarball.name == f"{report_hash}.tar.gz"
    assert tarball.parent == runs_root / _CYCLE_ID / "arxiv_staging"

    # The staged tree is a complete, self-contained bundle.
    staging = tarball.parent
    assert (staging / "report.tex").read_text(encoding="utf-8").startswith("\\documentclass")
    assert "stella2026" in (staging / "references.bib").read_text(encoding="utf-8")
    assert (staging / "figures" / "fig_iota.png").read_bytes() == figure.read_bytes()

    manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source_report_hash"] == report_hash
    assert manifest["cycle_id"] == _CYCLE_ID
    assert manifest["g6_approved_by"] == "dr-operator"
    assert manifest["figures"] == ["fig_iota.png"]
    assert manifest["contents"] == ["report.tex", "references.bib", "figures/fig_iota.png"]

    # The tarball MEMBERS are the real bundle contents under a stable top-level arc.
    with tarfile.open(tarball, "r:gz") as tar:
        names = sorted(tar.getnames())
    assert names == [
        f"{report_hash}/figures/fig_iota.png",
        f"{report_hash}/manifest.json",
        f"{report_hash}/references.bib",
        f"{report_hash}/report.tex",
    ]


def test_unapproved_report_raises_and_writes_no_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report with NO G6 decision is refused; no staging tree is produced."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root)
    # Deliberately record NO decision.

    with pytest.raises(PackagingNotApproved):
        package_arxiv_submission(report_hash, runs_root=runs_root, staging_root=runs_root)

    assert not (runs_root / _CYCLE_ID / "arxiv_staging").exists()


def test_rejected_report_raises_and_writes_no_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A REJECTED (internal-only) report is refused; no staging tree is produced."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root)
    _reject(report_hash)

    with pytest.raises(PackagingNotApproved):
        package_arxiv_submission(report_hash, runs_root=runs_root, staging_root=runs_root)

    assert not (runs_root / _CYCLE_ID / "arxiv_staging").exists()


def test_reject_then_approve_is_packageable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The LATEST decision wins: an approve overriding an earlier reject packages.

    Proves the gate reuses ``_latest_g6_decision`` (newest-by-invoked_at) rather than
    any first/any-match heuristic — the same override semantics the G6 dispatcher has.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root)
    _reject(report_hash)
    _approve(report_hash)

    tarball = package_arxiv_submission(
        report_hash, runs_root=runs_root, staging_root=runs_root
    )
    assert tarball.is_file()


def test_missing_figure_raises_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A referenced-but-absent figure is a hard failure (an external upload must be complete)."""
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root, figure_paths=(str(tmp_path / "nope.png"),))
    _approve(report_hash)

    with pytest.raises(FigureMissing):
        package_arxiv_submission(report_hash, runs_root=runs_root, staging_root=runs_root)


def test_unsupported_figure_format_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A figure in a NON-arXiv format (e.g. .svg) is rejected before staging (loud).

    arXiv accepts only PDF/PNG/JPG/JPEG/EPS; an SVG would upload a bundle arXiv rejects,
    so ``UnsupportedFigureFormat`` is raised at staging time even though the file EXISTS
    on disk — the format, not the presence, is the fault. No bundle is produced.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))

    svg = tmp_path / "fig_iota.svg"
    svg.write_text("<svg/>", encoding="utf-8")  # present on disk, but wrong format
    report_hash = _write_report(runs_root, figure_paths=(str(svg),))
    _approve(report_hash)

    with pytest.raises(UnsupportedFigureFormat):
        package_arxiv_submission(report_hash, runs_root=runs_root, staging_root=runs_root)


def test_absolute_includegraphics_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ABSOLUTE \\includegraphics path is rejected before the tarball is written.

    arXiv compiles in a sandbox where only bundle-relative paths resolve, so a
    hand-edited RunReport with ``\\includegraphics{/abs/fig.pdf}`` would silently produce
    a broken upload. The guard raises ``FigureMissing`` LOUDLY before any bundle write,
    so no staging tree is produced. (The writer's own output is relative, so the happy
    path stays unaffected — proven by the other passing tests in this module.)
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))

    latex = (
        "\\documentclass{article}\\begin{document}"
        "\\includegraphics[width=0.8\\linewidth]{/etc/passwd_fig.pdf}"
        "\\end{document}"
    )
    report_hash = _write_report(runs_root, latex_source=latex)
    _approve(report_hash)

    with pytest.raises(FigureMissing):
        package_arxiv_submission(report_hash, runs_root=runs_root, staging_root=runs_root)

    assert not (runs_root / _CYCLE_ID / "arxiv_staging").exists()


def test_relative_includegraphics_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle-RELATIVE \\includegraphics path packages cleanly (guard is not over-eager).

    Locks the writer's real output shape (``\\includegraphics{figures/<name>}``) as
    acceptable, so the absolute-path guard cannot regress into rejecting the happy path.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))

    figure = tmp_path / "fig_iota.png"
    figure.write_bytes(b"\x89PNG\r\n\x1a\n fake")
    latex = (
        "\\documentclass{article}\\begin{document}"
        "\\includegraphics[width=0.8\\linewidth]{figures/fig_iota.png}"
        "\\end{document}"
    )
    report_hash = _write_report(
        runs_root, figure_paths=(str(figure),), latex_source=latex
    )
    _approve(report_hash)

    tarball = package_arxiv_submission(
        report_hash, runs_root=runs_root, staging_root=runs_root
    )
    assert tarball.is_file()


def test_unknown_report_hash_raises_report_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hash no cycle holds raises ``ReportNotFound`` (never a silent empty bundle)."""
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))

    with pytest.raises(ReportNotFound):
        package_arxiv_submission("a" * 64, runs_root=runs_root, staging_root=runs_root)


def test_packaging_is_deterministic_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-packaging the same approved report yields a byte-identical tarball.

    Determinism is an explicit contract (normalized member metadata + sorted, stable
    arc-names): the same inputs always produce the same archive bytes.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    figure = tmp_path / "fig.png"
    figure.write_bytes(b"figure-bytes")
    report_hash = _write_report(runs_root, figure_paths=(str(figure),))
    _approve(report_hash)

    first = package_arxiv_submission(
        report_hash, runs_root=runs_root, staging_root=runs_root
    ).read_bytes()
    second = package_arxiv_submission(
        report_hash, runs_root=runs_root, staging_root=runs_root
    ).read_bytes()
    assert first == second

    # Determinism must be wall-clock-INDEPENDENT, not merely "same second": the gzip
    # wrapper's MTIME header (bytes 4-7) is pinned to 0, so the archive bytes never
    # depend on when it was built. This is the non-flaky regression guard for the
    # gzip-mtime determinism bug (tarfile "w:gz" would stamp the current time here).
    assert first[:4] == b"\x1f\x8b\x08\x00"  # gzip magic + CM=deflate + FLG=0 (no FNAME)
    assert first[4:8] == b"\x00\x00\x00\x00"  # MTIME field pinned to 0


def test_projection_records_approver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report-detail projection surfaces approved_by/approved_at after a G6 approve.

    The stored RunReport is content-addressed and immutable — the writer always emits
    ``g6_approved=False`` and never an approver. The live G6 decision is an append-only
    FactoryControlEvent the operator writes out-of-band. This asserts the OPERATOR-FACING
    projection (``get_live_report``) joins the latest ``approve`` event so the view
    reflects approval, while the underlying report artifact stays untouched.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root)

    # Before any decision: the projection surfaces no approver/approved_at.
    before = live.get_live_report(report_hash)
    assert before.approved_by is None
    assert before.approved_at is None
    # The immutable artifact carries no self-granted approval.
    assert before.report.g6_approved is False
    assert before.report.g6_approver is None
    assert before.report.g6_approved_at is None

    _approve(report_hash)

    # After the approve event: the projection reflects the human decision.
    after = live.get_live_report(report_hash)
    assert after.approved_by == "dr-operator"
    assert after.approved_at is not None
    # The content-addressed report is NOT mutated by the projection — approval is a
    # pure join over the FactoryControlEvent, never a write to the report artifact.
    assert after.report.g6_approved is False
    assert after.report.g6_approver is None
    assert after.report.g6_approved_at is None
    assert after.report.provenance_hash == before.report.provenance_hash


def test_projection_drops_approver_when_latest_decision_is_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later reject overriding an approve re-clears the projected approver (latest wins).

    Locks the override semantics: the projection reads the SAME latest-by-invoked_at
    decision the G6 dispatcher does, so a reject after an approve un-surfaces the
    approver rather than leaving a stale approval on the operator view.
    """
    runs_root = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_root))
    report_hash = _write_report(runs_root)

    _approve(report_hash)
    assert live.get_live_report(report_hash).approved_by == "dr-operator"

    _reject(report_hash)
    rejected = live.get_live_report(report_hash)
    assert rejected.approved_by is None
    assert rejected.approved_at is None


def test_release_module_imports_no_network_libraries() -> None:
    """The packager makes no network call — its module imports no networking stack.

    A structural guard on the 'NO network/upload' invariant (SPEC.md §4 G6): the upload
    to arXiv is the human's out-of-band step, so the release module must not pull in any
    HTTP/socket client. Asserts on the module's real import set, not a mock.
    """
    import factory.operator.release as release_mod

    source = Path(release_mod.__file__).read_text(encoding="utf-8")
    for banned in ("import requests", "import httpx", "import socket", "import urllib", "uvicorn"):
        assert banned not in source
