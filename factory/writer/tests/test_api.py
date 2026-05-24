"""Unit tests for Phase B writer surfaces."""

from __future__ import annotations

import pytest

from factory.artifacts.api import HypothesisId
from factory.writer.api import (
    PaperRecord,
    RunReportDraftRequest,
    compile_run_report_draft,
    extract_bibtex,
    generate_related_work_segment,
)
from factory.writer.errors import WriterError


def _paper(
    paper_id: str,
    *,
    doi: str | None = "10.1000/example",
    citation_key: str | None = "smith2026",
    local_path: str | None = "/papers/smith2026.pdf",
) -> PaperRecord:
    return PaperRecord(
        paper_id=paper_id,
        title="Local Method Study",
        abstract="A local archived paper.",
        authors=("Smith", "Ng"),
        year=2026,
        doi=doi,
        citation_key=citation_key,
        local_path=local_path,
    )


def test_related_work_uses_only_local_paper_records() -> None:
    segment = generate_related_work_segment(
        (_paper("local"), _paper("remote", local_path=None)),
        "surrogate validation",
    )

    assert segment.source_paper_ids == ("local",)
    assert "\\cite{smith2026}" in segment.text


def test_bibtex_rejects_missing_doi_or_citation_key() -> None:
    with pytest.raises(WriterError, match="missing DOI"):
        extract_bibtex((_paper("missing-doi", doi=None),))

    with pytest.raises(WriterError, match="missing citation key"):
        extract_bibtex((_paper("missing-key", citation_key=None),))


def test_rag_compiler_produces_unapproved_run_report_draft() -> None:
    report = compile_run_report_draft(
        RunReportDraftRequest(
            hypothesis_id=HypothesisId("hyp-1"),
            title="Draft",
            abstract="Draft abstract.",
            topic="surrogate validation",
            paper_records=(_paper("local"),),
        )
    )

    assert report.g6_approved is False
    assert report.g6_approver is None
    assert report.g6_approved_at is None
    assert "\\section{Related Work}" in report.latex_source
    report.verify_self()


def test_bibtex_entry_is_grounded_in_the_real_doi_and_metadata() -> None:
    """BibTeX is rendered from the record's own DOI/authors/year — no fabrication."""
    record = PaperRecord(
        paper_id="W2014",
        title="Quasi-symmetry in Stellarators",
        abstract="A grounded archived paper.",
        authors=("Boozer, A.", "Helander, P."),
        year=2014,
        doi="10.1063/1.4870077",
        citation_key="boozer2014",
        local_path="/papers/boozer2014.pdf",
    )

    bibtex = extract_bibtex((record,))

    assert "@article{boozer2014," in bibtex
    assert "doi = {10.1063/1.4870077}" in bibtex
    assert "author = {Boozer, A. and Helander, P.}" in bibtex
    assert "year = {2014}" in bibtex
    assert "title = {Quasi-symmetry in Stellarators}" in bibtex


def test_compile_run_report_draft_grounds_bibliography_and_citation() -> None:
    """The compiled draft embeds the record's DOI in BibTeX and its key in the prose."""
    report = compile_run_report_draft(
        RunReportDraftRequest(
            hypothesis_id=HypothesisId("hyp-1"),
            title="Grounded Draft",
            abstract="A grounded abstract.",
            topic="quasi-symmetry",
            paper_records=(_paper("local", doi="10.1063/1.4870077", citation_key="boozer2014"),),
            embedded_council_verdict_hashes=("c" * 64,),
        )
    )

    assert "10.1063/1.4870077" in report.bibtex
    assert "\\cite{boozer2014}" in report.latex_source
    # Council verdicts passed in are preserved verbatim on the draft.
    assert report.embedded_council_verdict_hashes == ("c" * 64,)
    report.verify_self()


def test_compile_run_report_draft_rejects_ungrounded_input() -> None:
    """A request whose records are all non-local (ungrounded) raises WriterError.

    The writer must never fabricate citations from records it cannot point at on disk.
    """
    with pytest.raises(WriterError, match="at least one local paper record"):
        compile_run_report_draft(
            RunReportDraftRequest(
                hypothesis_id=HypothesisId("hyp-1"),
                title="Ungrounded",
                abstract="No local sources.",
                topic="surrogate validation",
                paper_records=(_paper("remote", local_path=None),),
            )
        )


def test_compile_run_report_draft_cannot_set_g6_approval_fields() -> None:
    """G6 approval is owned by the human gate, never the writer; drafts are always unapproved.

    RunReportDraftRequest exposes no approval inputs, so a fresh draft is structurally
    incapable of carrying approval — the last safety stop stays with the operator.
    """
    request = RunReportDraftRequest(
        hypothesis_id=HypothesisId("hyp-1"),
        title="Draft",
        abstract="Draft abstract.",
        topic="surrogate validation",
        paper_records=(_paper("local"),),
    )

    # The request dataclass has no approval-bearing fields to begin with.
    assert not hasattr(request, "g6_approved")
    assert not hasattr(request, "g6_approver")

    report = compile_run_report_draft(request)
    assert report.g6_approved is False
    assert report.g6_approver is None
    assert report.g6_approved_at is None
