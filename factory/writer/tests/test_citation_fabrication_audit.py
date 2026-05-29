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
from factory.writer import CitationFabrication, Writer, WriterError
from factory.writer.citations import assert_no_fabrication, extract_cited_keys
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


def test_extract_cited_keys_robust_to_truncated_cite_before_command() -> None:
    """A truncated `\\cite{` before an appended LaTeX command yields NO bogus key.

    The drafting model can stop mid-citation at the token cap; the document assembler
    then appends a `\\marginpar{...}` C4-dissent annotation on the next line. With a key
    group that stopped only at `}`, the dangling `\\cite{` greedily captured the marginpar
    (across the newline) up to the next `}`, manufacturing a bogus 'fabricated' key from
    a LEGITIMATELY-grounded report. The key group now also stops at a backslash, so a
    torn citation matches nothing while well-formed cites extract cleanly (SCI-P1-1).
    """
    latex = (
        "Related work \\citep{smith2024real}.\n"
        # truncated mid-cite (no close brace), then an appended marginpar on the next line
        "The method scales, see \\cite{32023wfixstel\n"
        "\\marginpar{\\footnotesize\\textbf{C4 dissent (pessimist)}}\n"
    )

    keys = extract_cited_keys(latex)

    # The well-formed grounded cite still extracts...
    assert "smith2024real" in keys
    # ...and the torn cite manufactures NO bogus key (nothing swallowed a backslash,
    # newline, or the following command).
    assert all("\\" not in key and "\n" not in key and "marginpar" not in key for key in keys)


def test_section_truncation_raises_writer_error(passed_fixture: WriterFixture) -> None:
    """A token-truncated section draft (finish_reason='length') is rejected, not shipped.

    A truncated section produces malformed LaTeX (e.g. a torn `\\cite`); the writer must
    fail LOUD rather than silently publish it (SCI-P2-2). A stub LLM that reports
    ``finish_reason="length"`` drives the guard in ``SectionDrafter.draft``.
    """
    from collections.abc import Sequence

    from factory.llm_client import OpenRouterMessage, OpenRouterResponse, OpenRouterResponseFormat

    class _Truncates:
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
                text="An abstract that was cut off mid-",
                model_id_actual=model,
                input_tokens=10,
                output_tokens=5,
                cost_usd=0.0001,
                finish_reason="length",
            )

    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=_Truncates(),
        mock_mode=True,
    )
    with pytest.raises(WriterError, match="truncated"):
        writer.write_report(
            passed_fixture.hypothesis,
            passed_fixture.evidence,
            passed_fixture.c3_verdict,
            passed_fixture.c4_verdict,
            figure_paths=(),
            cycle_id="trunc",
        )
