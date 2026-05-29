"""On-disk RunReport artifact layout (spec 011 §4).

A finalized report is persisted under
``runs/<cycle-id>/artifacts/runreport_<hash>/`` as:
  - ``report.tex``      the LaTeX source
  - ``references.bib``  the BibTeX bibliography
  - ``figures/``        copies of the upstream figure paths
  - ``bundle.json``     the retrieval bundle audit-trail (what was drafted over)
  - ``metadata.json``   the RunReport artifact JSON

The directory is named by the report's provenance hash so it is content-addressed
and collision-free. Figures are COPIED (not symlinked) so the report directory is
a self-contained, portable bundle for the orchestrator's PDF compile.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from factory.artifacts import RunReport, write_json_atomic
from factory.writer.types import ContextBundle


@dataclass(frozen=True, slots=True)
class PersistedReport:
    """The on-disk locations a finalized report was written to (spec 011 §4)."""

    report_dir: Path
    tex_path: Path
    bib_path: Path
    figures_dir: Path
    bundle_path: Path
    metadata_path: Path
    copied_figures: tuple[str, ...]


def _bundle_audit_trail(bundle: ContextBundle) -> dict[str, object]:
    """The serializable retrieval audit-trail written to ``bundle.json`` (§4).

    Records exactly which papers (work id, cite key, rerank score, token cost) made
    it into the drafting context, the internal cross-references, the packed token
    total, and the tail-trimmed papers — the SSOT a debugger inspects via
    ``writer show-bundle`` (runbook §2).
    """
    return {
        "query_terms": list(bundle.query_terms),
        "total_tokens": bundle.total_tokens,
        "chunks": [
            {
                "work_id": chunk.work_id,
                "citation_key": chunk.citation_key,
                "title": chunk.title,
                "score": chunk.score,
                "token_estimate": chunk.token_estimate,
            }
            for chunk in bundle.chunks
        ],
        "internal_references": [
            {
                "citation_key": ref.citation_key,
                "hypothesis_id": ref.hypothesis_id,
                "cycle_index": ref.cycle_index,
            }
            for ref in bundle.internal_references
        ],
        "dropped_work_ids": list(bundle.dropped_work_ids),
    }


def _copy_figures(figure_paths: tuple[str, ...], figures_dir: Path) -> tuple[str, ...]:
    """Copy each existing upstream figure into ``figures_dir``; return the basenames.

    A figure path that does not exist on disk is skipped (the LaTeX still references
    it; the orchestrator's compile surfaces a genuinely missing figure). Returns the
    in-bundle basenames so callers can confirm what was captured.
    """
    figures_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for raw in figure_paths:
        source = Path(raw)
        if not source.is_file():
            continue
        shutil.copy2(source, figures_dir / source.name)
        copied.append(source.name)
    return tuple(copied)


def persist_report(
    *,
    artifacts_root: Path,
    report: RunReport,
    bibtex: str,
    bundle: ContextBundle,
) -> PersistedReport:
    """Write the full on-disk RunReport bundle and return its locations (spec §4).

    ``artifacts_root`` is the cycle's ``artifacts/`` directory; the report bundle is
    created at ``runreport_<provenance_hash>/`` beneath it. The LaTeX, BibTeX,
    figures, retrieval audit-trail, and artifact JSON are all written so the
    directory is a self-contained, reproducible report package.
    """
    report_dir = artifacts_root / f"runreport_{report.provenance_hash}"
    figures_dir = report_dir / "figures"
    report_dir.mkdir(parents=True, exist_ok=True)

    tex_path = report_dir / "report.tex"
    bib_path = report_dir / "references.bib"
    bundle_path = report_dir / "bundle.json"
    metadata_path = report_dir / "metadata.json"

    tex_path.write_text(report.latex_source, encoding="utf-8")
    bib_path.write_text(bibtex, encoding="utf-8")
    copied = _copy_figures(report.figure_paths, figures_dir)
    write_json_atomic(bundle_path, _bundle_audit_trail(bundle))
    write_json_atomic(metadata_path, report.model_dump(mode="json"))

    return PersistedReport(
        report_dir=report_dir,
        tex_path=tex_path,
        bib_path=bib_path,
        figures_dir=figures_dir,
        bundle_path=bundle_path,
        metadata_path=metadata_path,
        copied_figures=copied,
    )
