"""Typical-usage test for the writer (spec 011 §7 — REQUIRED).

Mock Paper Store + mock LLM + a passed-hypothesis fixture; asserts the RunReport
shape, that the citation audit passes, that BibTeX is non-empty and grounded in
the Paper Store, and that the C3/C4 verdict hashes are embedded.
"""

from __future__ import annotations

from factory.artifacts import RunReport
from factory.writer import Writer, describe_contract
from factory.writer.fixtures import WriterFixture, build_fixture_paper_store


def test_writer_typical_usage(passed_fixture: WriterFixture) -> None:
    """A passed hypothesis yields a verified, grounded RunReport."""
    writer = Writer.mock_writer()

    report = writer.write_report(
        passed_fixture.hypothesis,
        passed_fixture.evidence,
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="typical",
    )

    # RunReport shape + immutability/self-verification.
    assert isinstance(report, RunReport)
    report.verify_self()
    assert report.g6_approved is False  # the writer never self-grants G6 approval
    assert report.hypothesis_id == passed_fixture.hypothesis.hypothesis_id

    # C3 + C4 verdict hashes embedded (the UI sidebar joins on these).
    assert report.embedded_council_verdict_hashes == (
        passed_fixture.c3_verdict.provenance_hash,
        passed_fixture.c4_verdict.provenance_hash,
    )

    # BibTeX is non-empty and grounded; the prose cites at least one grounded key.
    assert "@article{" in report.bibtex
    assert "\\cite{" in report.latex_source

    # Section index carries the document order; a passed hypothesis omits the
    # negative-result section by default.
    kinds = [section.kind for section in report.section_index]
    assert kinds[0] == "abstract"
    assert "negative_result" not in kinds


def test_writer_report_grounds_citations_in_paper_store(passed_fixture: WriterFixture) -> None:
    """Every \\cite key in the report resolves to the bundled Paper Store corpus.

    Proves the audit is real: the standalone audit over the emitted source passes,
    and the cited keys are exactly the BibTeX keys synthesized from the store.
    """
    from factory.ledger import Ledger
    from factory.writer.mock import MockLLMClient
    from factory.writer.retrieval import retrieve_bundle

    store = build_fixture_paper_store()
    ledger = Ledger(mock_mode=True)
    writer = Writer(paper_store=store, ledger=ledger, llm=MockLLMClient(), mock_mode=True)

    report = writer.write_report(
        passed_fixture.hypothesis,
        passed_fixture.evidence,
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="grounded",
    )
    bundle = retrieve_bundle(
        paper_store=store,
        ledger=ledger,
        hypothesis=passed_fixture.hypothesis,
        evidence=passed_fixture.evidence,
        config=writer.config.retrieval,
        allow_empty=False,
    )
    # Retrieval actually pulled papers from the store (not first-N caller records).
    assert len(bundle.chunks) >= writer.config.retrieval.min_papers_for_related_work

    audit = writer.audit_citations(
        report.latex_source, report.bibtex, hypothesis=passed_fixture.hypothesis, bundle=bundle
    )
    assert audit.passed
    assert audit.fabricated_keys == ()
    assert set(audit.cited_keys) <= set(audit.bibtex_keys)


def test_module_contract_declares_inputs_and_output() -> None:
    """The public module contract documents the consumed inputs and the RunReport output."""
    contract = describe_contract()
    assert contract.module_name == "writer"
    assert contract.spec_id == "011"
    assert contract.requires("EvidenceLedgerEntry")
    assert contract.produces("RunReport")
