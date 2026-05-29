"""Citation-fabrication audit + re-draft loop (spec 011 §5.6) — the integrity boundary.

Three guarantees: (1) the standalone audit flags a `\\cite` that resolves to
neither the Paper Store nor the Ledger; (2) ``assert_no_fabrication`` raises
``CitationFabrication`` on a failed audit; (3) the end-to-end re-draft path runs
when the drafting LLM emits a fabricated citation and recovers a clean report.
"""

from __future__ import annotations

import pytest

from factory.ledger import Ledger
from factory.literature import PaperStore
from factory.writer import CitationFabrication, Writer
from factory.writer.citations import assert_no_fabrication
from factory.writer.fixtures import WriterFixture, build_fixture_paper_store
from factory.writer.mock import FABRICATED_KEY, MockLLMClient
from factory.writer.retrieval import retrieve_bundle
from factory.writer.types import ContextBundle


def _bundle(store: PaperStore, ledger: Ledger, fixture: WriterFixture) -> ContextBundle:
    return retrieve_bundle(
        paper_store=store,
        ledger=ledger,
        hypothesis=fixture.hypothesis,
        evidence=fixture.evidence,
        config=Writer.mock_writer().config.retrieval,
        allow_empty=False,
    )


def test_standalone_audit_flags_a_fabricated_citation(passed_fixture: WriterFixture) -> None:
    """A \\cite key absent from the Paper Store and Ledger is reported as fabricated."""
    store = build_fixture_paper_store()
    ledger = Ledger(mock_mode=True)
    writer = Writer(paper_store=store, ledger=ledger, llm=MockLLMClient(), mock_mode=True)
    bundle = _bundle(store, ledger, passed_fixture)

    report = writer.audit_citations(
        latex_source=f"Body \\cite{{{FABRICATED_KEY}}}.",
        bibtex="",
        hypothesis=passed_fixture.hypothesis,
        bundle=bundle,
    )

    assert report.passed is False
    assert FABRICATED_KEY in report.fabricated_keys
    with pytest.raises(CitationFabrication, match=FABRICATED_KEY):
        assert_no_fabrication(report)


def test_write_report_redrafts_and_recovers_from_fabrication(
    passed_fixture: WriterFixture,
) -> None:
    """A fabricated citation from the LLM is caught; the one re-draft yields a clean report.

    The mock injects a ghost \\cite into the FIRST Related Work draft; the audit
    catches it and the writer re-drafts that section under the strip directive,
    after which the audit passes and the report emits without the ghost key.
    """
    store = build_fixture_paper_store()
    ledger = Ledger(mock_mode=True)
    writer = Writer(
        paper_store=store,
        ledger=ledger,
        llm=MockLLMClient(inject_fabricated_citation=True),
        mock_mode=True,
    )

    report = writer.write_report(
        passed_fixture.hypothesis,
        passed_fixture.evidence,
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="redraft",
    )

    report.verify_self()
    assert FABRICATED_KEY not in report.latex_source
    final_audit = writer.audit_citations(
        report.latex_source,
        report.bibtex,
        hypothesis=passed_fixture.hypothesis,
        bundle=_bundle(store, ledger, passed_fixture),
    )
    assert final_audit.passed


def test_persistent_fabrication_escalates() -> None:
    """A fabrication that survives the single re-draft escalates as CitationFabrication.

    A stub client that ALWAYS cites the ghost key models an LLM hallucinating a
    paper not in the corpus; the writer re-drafts once, the audit still fails, and
    the writer raises rather than publishing a fabricated citation.
    """
    from collections.abc import Sequence

    from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat
    from factory.writer.fixtures import load_fixture

    class AlwaysFabricates:
        def invoke(
            self,
            messages: Sequence[OpenRouterMessage],
            *,
            model: str,
            max_tokens: int = 4096,
            response_format: OpenRouterResponseFormat | None = None,
        ) -> OpenRouterResponse:
            del messages, max_tokens, response_format
            return OpenRouterResponse(
                text=f"Prior work \\cite{{{FABRICATED_KEY}}}.",
                model_id_actual=model,
                input_tokens=10,
                output_tokens=5,
                cost_usd=0.0001,
            )

    fixture = load_fixture("sample_passed")
    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=AlwaysFabricates(),
        mock_mode=True,
    )
    with pytest.raises(CitationFabrication):
        writer.write_report(
            fixture.hypothesis,
            fixture.evidence,
            fixture.c3_verdict,
            fixture.c4_verdict,
            figure_paths=(),
            cycle_id="escalate",
        )
