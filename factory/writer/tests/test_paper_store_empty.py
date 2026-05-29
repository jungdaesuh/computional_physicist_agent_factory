"""PaperStoreEmpty strict vs. permissive degraded mode (spec 011 §6).

Strict mode raises ``PaperStoreEmpty`` when no paper matches; permissive mode
(``allow_empty_related_work``) emits a degraded report with an empty bibliography
and no fabricated Related Work.
"""

from __future__ import annotations

import pytest

from factory.artifacts import EvidenceLedgerEntry, HypothesisId, HypothesisSpec
from factory.ledger import Ledger
from factory.writer import PaperStoreEmpty, Writer, WriterConfig
from factory.writer.fixtures import WriterFixture, build_fixture_paper_store
from factory.writer.mock import MockLLMClient


def _off_corpus_hypothesis(fixture: WriterFixture) -> HypothesisSpec:
    """A hypothesis whose terms hit nothing in the 20-paper fixture corpus."""
    hypothesis = fixture.hypothesis.model_copy(
        update={
            "hypothesis_id": HypothesisId("hyp-empty"),
            "if_then": "If zzzznonexistent xxxyytopic then qqqwwwmetric changes",
            "measurable_metric": "qqqwwwmetric",
            "pre_registered_metric": "qqqwwwmetric",
        }
    )
    return hypothesis.model_copy(update={"provenance_hash": hypothesis.compute_hash()})


def _off_corpus_evidence(fixture: WriterFixture) -> EvidenceLedgerEntry:
    """Evidence with no relitigation triggers so the query stays off-corpus.

    ``build_query`` also draws terms from ``relitigate_if`` conditions; the fixture's
    trigger mentions ``iota``/``residual`` (which match the stellarator papers), so a
    truly empty-corpus query must drop the triggers too.
    """
    evidence = fixture.evidence.model_copy(
        update={"hypothesis_id": HypothesisId("hyp-empty"), "relitigate_if": ()}
    )
    return evidence.model_copy(update={"provenance_hash": evidence.compute_hash()})


def test_strict_mode_raises_paper_store_empty(passed_fixture: WriterFixture) -> None:
    """No corpus match + strict mode -> PaperStoreEmpty."""
    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=MockLLMClient(),
        mock_mode=True,
    )
    with pytest.raises(PaperStoreEmpty):
        writer.write_report(
            _off_corpus_hypothesis(passed_fixture),
            _off_corpus_evidence(passed_fixture),
            passed_fixture.c3_verdict,
            passed_fixture.c4_verdict,
            figure_paths=(),
            cycle_id="empty-strict",
        )


def test_permissive_mode_emits_degraded_report(passed_fixture: WriterFixture) -> None:
    """No corpus match + allow_empty -> a degraded report with empty BibTeX, no fab."""
    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=MockLLMClient(),
        config=WriterConfig(allow_empty_related_work=True),
        mock_mode=True,
    )
    report = writer.write_report(
        _off_corpus_hypothesis(passed_fixture),
        _off_corpus_evidence(passed_fixture),
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="empty-permissive",
    )
    report.verify_self()
    assert report.bibtex == ""  # nothing to cite -> empty bibliography, never fabricated
    assert "\\cite{" not in report.latex_source
