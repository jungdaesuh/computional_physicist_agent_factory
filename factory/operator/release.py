# release.py — arXiv submission packager (G6 external-publication handoff)
#
# The operator's external-publication ROUTER (spec 011 §2: "external publication
# routing — G6 / arXiv handoff — lives in the operator interface, spec 015"). When a
# human approves a RunReport at the G6 gate, this packages that report's on-disk
# bundle into a self-contained, arXiv-ready ``.tar.gz`` plus a manifest. It performs
# NO network call: the actual upload to arXiv is the human's out-of-band step (SPEC.md
# §1 #6 / §4 G6 — arXiv emission requires a human gate). The packager only stages the
# bytes the human will hand to arXiv.
#
# Approval gate (SSOT, GD.2): packaging is REFUSED unless the report's owning cycle
# carries a recorded ``approve`` G6 FactoryControlEvent — exactly the decision the
# state machine's G6 dispatcher reads (factory.state_machine.gates._run_g6). The gate
# is enforced by REUSING the same lookup atoms the dispatcher composes, never a forked
# copy: the report->cycle resolution mirrors live.resolve_cycle_for_report by composing
# its primitives (_iter_cycle_dirs / _artifact_type_of / load_artifact_verified) over
# the caller-supplied runs root, and the approve/reject decision read is the SSOT
# function gates._latest_g6_decision itself. A pure, deterministic function: every
# input (the report hash + the two roots) is an explicit argument, so it reads no env
# and the same inputs always yield the same bundle.

from __future__ import annotations

import gzip
import logging
import shutil
import tarfile
from pathlib import Path

from factory.artifacts import RunReport, load_artifact_verified, write_json_atomic
from factory.operator.errors import OperatorError
from factory.operator.live import _artifact_type_of, _iter_cycle_dirs
from factory.state_machine.gates import _latest_g6_decision

logger = logging.getLogger("factory.operator.release")

# Filenames inside the arXiv bundle. They mirror the writer's on-disk RunReport layout
# (spec 011 §4 / factory.writer.persist) so a human reading either the report dir or the
# staged bundle sees the same names: report.tex + references.bib + figures/.
_TEX_FILENAME: str = "report.tex"
_BIB_FILENAME: str = "references.bib"
_FIGURES_DIRNAME: str = "figures"
_MANIFEST_FILENAME: str = "manifest.json"

# The per-cycle staging subtree the bundle is built under (runs/<cycle>/arxiv_staging/).
# Distinct from the writer's artifacts/runreport_<hash>/ bundle: this is the EXTERNAL
# handoff staging area the operator owns, produced only after a human G6 approval.
_STAGING_DIRNAME: str = "arxiv_staging"

# The tarball is gzip-compressed and named by the source report hash so the staged
# artifact is content-traceable to the exact preprint the human approved.
_TARBALL_SUFFIX: str = ".tar.gz"


class ReleaseError(OperatorError):
    """Base error for the external-publication packager."""


class ReportNotFound(ReleaseError):
    """No cycle under the runs root holds a RunReport with the requested hash."""


class PackagingNotApproved(ReleaseError):
    """The report's cycle has no recorded G6 ``approve`` decision (gate refused).

    The packager NEVER stages an external submission without a human approval: a
    rejected, parked (internal-only), or never-decided report raises this so an
    unapproved preprint can never be packaged for arXiv (SPEC.md §1 #6 / §4 G6).
    """


class FigureMissing(ReleaseError):
    """A figure the RunReport references is absent on disk (loud integrity failure).

    Unlike the writer's report-dir persistence (which tolerates a missing figure
    because the orchestrator's PDF compile surfaces it), an EXTERNAL submission must be
    complete: a referenced-but-missing figure would yield a broken arXiv upload, so it
    is a hard, loud failure here.
    """


def _resolve_approved_report(report_hash: str, runs_root: Path) -> tuple[str, Path, RunReport]:
    """Resolve a report hash to its (cycle_id, artifact_path, verified RunReport).

    Mirrors ``live.resolve_cycle_for_report`` by composing the SAME atoms it uses
    (``_iter_cycle_dirs`` + ``_artifact_type_of`` + verified load) — but over the
    caller-supplied ``runs_root`` so the packager stays pure (no env read). A RunReport
    is content-addressed at ``<cycle>/artifacts/<report_hash>.json``; the owning cycle
    is the directory that holds it. The report is verified on read so a tampered
    preprint can never be packaged. Raises ``ReportNotFound`` when no cycle holds it.
    """
    for cycle_dir in _iter_cycle_dirs(runs_root):
        candidate = cycle_dir / "artifacts" / f"{report_hash}.json"
        if not candidate.is_file() or _artifact_type_of(candidate) != "RunReport":
            continue
        report = load_artifact_verified(candidate, RunReport)
        return cycle_dir.name, candidate, report
    raise ReportNotFound(
        f"No RunReport with hash {report_hash!r} found under runs root {runs_root}."
    )


def _require_g6_approval(runs_root: Path, cycle_id: str) -> str:
    """Enforce the G6 approval gate; return the approving operator (else raise).

    Reuses ``gates._latest_g6_decision`` (the SSOT the G6 dispatcher itself reads) to
    find the cycle's most recent approve/reject decision. The packager refuses unless
    that decision is an ``approve`` — so the external handoff requires exactly the same
    human approval the state machine requires to reach ``terminate_published_external``.
    ``_latest_g6_decision`` derives the events dir as ``run_dir.parent/_control/events``,
    so the cycle dir is passed as ``run_dir``.
    """
    cycle_dir = runs_root / cycle_id
    decision = _latest_g6_decision(cycle_dir, cycle_id)
    if decision is None:
        raise PackagingNotApproved(
            f"Cycle {cycle_id!r} has no recorded G6 decision: external packaging is "
            "refused (the report is internal-only pending a human approval)."
        )
    if decision.event_type != "approve":
        raise PackagingNotApproved(
            f"Cycle {cycle_id!r} G6 decision is {decision.event_type!r}, not 'approve': "
            "external packaging is refused."
        )
    return decision.operator


def _stage_figures(report: RunReport, figures_dir: Path) -> tuple[str, ...]:
    """Copy every figure the report references into ``figures_dir`` (loud on a miss).

    Returns the in-bundle basenames in the report's declared order. A referenced
    figure that is absent on disk raises ``FigureMissing`` — an external submission
    must be complete, so a missing figure is a hard failure, not a silent skip.
    """
    figures_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for raw in report.figure_paths:
        source = Path(raw)
        if not source.is_file():
            raise FigureMissing(
                f"RunReport figure {raw!r} is missing on disk; cannot package a "
                "complete arXiv submission."
            )
        shutil.copy2(source, figures_dir / source.name)
        copied.append(source.name)
    return tuple(copied)


def _submission_manifest(
    *, report_hash: str, cycle_id: str, approver: str, copied_figures: tuple[str, ...]
) -> dict[str, object]:
    """Build the bundle manifest: source provenance + the exact contents listing.

    Records the source ``report_hash`` (content-traceable to the approved preprint),
    the owning cycle, the approving operator, and the file list inside the tarball so
    the human (and any auditor) can confirm what was handed to arXiv without unpacking.
    """
    contents = [_TEX_FILENAME, _BIB_FILENAME] + [
        f"{_FIGURES_DIRNAME}/{name}" for name in copied_figures
    ]
    return {
        "source_report_hash": report_hash,
        "cycle_id": cycle_id,
        "g6_approved_by": approver,
        "tex": _TEX_FILENAME,
        "bibtex": _BIB_FILENAME,
        "figures": list(copied_figures),
        "contents": contents,
    }


def _build_tarball(staging_dir: Path, tarball_path: Path, *, report_hash: str) -> None:
    """Write a deterministic ``.tar.gz`` of the staged bundle's contents.

    Members are added in a fixed sorted order under a stable top-level
    ``<report_hash>/`` arc-name with their metadata normalized (mtime/uid/gid/owner
    zeroed), AND the gzip wrapper's own header is pinned (mtime 0, no embedded
    filename) — so identical inputs always produce byte-identical archive bytes
    regardless of wall-clock time. (``tarfile.open(..., "w:gz")`` would otherwise stamp
    the current time into the gzip MTIME header, breaking determinism across a
    one-second boundary even though the inner tar is normalized.) The tarball is written
    INTO the staging dir but excluded from its own contents (added after the dir scan).
    """
    members = sorted(p for p in staging_dir.rglob("*") if p.is_file())

    def _normalize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.mtime = 0
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        return info

    with (
        open(tarball_path, "wb") as raw_out,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out,
        tarfile.open(fileobj=gz_out, mode="w") as tar,
    ):
        for member in members:
            arcname = f"{report_hash}/{member.relative_to(staging_dir).as_posix()}"
            tar.add(member, arcname=arcname, filter=_normalize)


def package_arxiv_submission(
    report_hash: str, *, runs_root: Path, staging_root: Path
) -> Path:
    """Package an APPROVED RunReport into an arXiv-ready ``.tar.gz`` (G6 handoff).

    The operator's external-publication router (spec 011 §2 / spec 015): given the
    content hash of a RunReport whose owning cycle carries a human G6 ``approve``
    decision, it stages an arXiv-ready bundle and tars it up. NO network call is made —
    the upload to arXiv is the human's out-of-band step (SPEC.md §4 G6).

    Steps (pure / deterministic — every root is an explicit argument):
      1. Resolve ``report_hash`` to its owning cycle + verified RunReport under
         ``runs_root`` (raises ``ReportNotFound`` if absent).
      2. Enforce the G6 approval gate via ``gates._latest_g6_decision`` — refuse with
         ``PackagingNotApproved`` unless the cycle's latest decision is ``approve``.
      3. Stage ``report.tex`` (latex_source), ``references.bib`` (bibtex), and
         ``figures/`` (every figure_paths entry COPIED; ``FigureMissing`` if any is
         absent) under ``staging_root/<cycle>/arxiv_staging/``.
      4. Write ``manifest.json`` (source hash + approver + contents listing).
      5. Build a deterministic ``<report_hash>.tar.gz`` of the staged contents.

    Args:
        report_hash: The RunReport's content (provenance) hash.
        runs_root: The runs/ workspace root the cycle's artifacts + ``_control/events``
            live under (the gate is read relative to this root).
        staging_root: The root the per-cycle ``arxiv_staging/`` tree is written under
            (the caller passes the same runs root in production; kept separate so the
            staging side effect is redirectable in tests).

    Returns:
        The path to the staged ``.tar.gz`` — the single artifact the human uploads.

    Raises:
        ReportNotFound: no cycle under ``runs_root`` holds that report hash.
        PackagingNotApproved: the cycle has no recorded G6 ``approve`` decision.
        FigureMissing: a figure the report references is absent on disk.
    """
    logger.info(
        "package_arxiv_submission(report_hash=%s, runs_root=%s, staging_root=%s)",
        report_hash,
        runs_root,
        staging_root,
    )
    cycle_id, _artifact_path, report = _resolve_approved_report(report_hash, runs_root)
    approver = _require_g6_approval(runs_root, cycle_id)

    staging_dir = staging_root / cycle_id / _STAGING_DIRNAME
    # A re-package must be reproducible: clear any prior staging tree so a removed
    # figure or a superseded report never leaves a stale file in the new bundle.
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    figures_dir = staging_dir / _FIGURES_DIRNAME
    staging_dir.mkdir(parents=True, exist_ok=True)

    tex_path = staging_dir / _TEX_FILENAME
    bib_path = staging_dir / _BIB_FILENAME
    manifest_path = staging_dir / _MANIFEST_FILENAME
    tarball_path = staging_dir / f"{report_hash}{_TARBALL_SUFFIX}"

    tex_path.write_text(report.latex_source, encoding="utf-8")
    bib_path.write_text(report.bibtex, encoding="utf-8")
    copied_figures = _stage_figures(report, figures_dir)
    write_json_atomic(
        manifest_path,
        _submission_manifest(
            report_hash=report_hash,
            cycle_id=cycle_id,
            approver=approver,
            copied_figures=copied_figures,
        ),
    )

    _build_tarball(staging_dir, tarball_path, report_hash=report_hash)
    logger.info("Staged arXiv submission for cycle %s at %s", cycle_id, tarball_path)
    return tarball_path
