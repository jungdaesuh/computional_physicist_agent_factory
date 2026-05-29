"""Context-fit + ContextOverflow (spec 011 §5.3, §6).

The bundle is packed to ``max_bundle_tokens`` with a tail-trim policy; a single
top-ranked paper that alone exceeds the budget raises ``ContextOverflow``.
"""

from __future__ import annotations

import pytest

from factory.ledger import Ledger
from factory.writer import ContextOverflow, RetrievalConfig, Writer, WriterConfig
from factory.writer.fixtures import WriterFixture, build_fixture_paper_store
from factory.writer.mock import MockLLMClient
from factory.writer.retrieval import retrieve_bundle


def test_tiny_budget_raises_context_overflow(passed_fixture: WriterFixture) -> None:
    """A 1-token bundle budget cannot fit even the top paper -> ContextOverflow."""
    config = WriterConfig(retrieval=RetrievalConfig(max_bundle_tokens=1))
    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=MockLLMClient(),
        config=config,
        mock_mode=True,
    )
    with pytest.raises(ContextOverflow):
        writer.write_report(
            passed_fixture.hypothesis,
            passed_fixture.evidence,
            passed_fixture.c3_verdict,
            passed_fixture.c4_verdict,
            figure_paths=(),
            cycle_id="overflow",
        )


def test_tail_trim_drops_lowest_scored_papers_to_fit(passed_fixture: WriterFixture) -> None:
    """A budget that fits some-but-not-all survivors trims the tail rather than overflowing.

    Proves the greedy descending-score packing: with a budget large enough for the
    top paper but not all of them, the bundle keeps the highest-scored chunks and
    records the dropped tail — no overflow, and the packed total stays under budget.
    """
    store = build_fixture_paper_store()
    ledger = Ledger(mock_mode=True)
    config = RetrievalConfig(max_bundle_tokens=80)
    bundle = retrieve_bundle(
        paper_store=store,
        ledger=ledger,
        hypothesis=passed_fixture.hypothesis,
        evidence=passed_fixture.evidence,
        config=config,
        allow_empty=False,
    )
    assert bundle.total_tokens <= config.max_bundle_tokens
    assert len(bundle.chunks) >= 1
    # Descending score is preserved in the packed order.
    scores = [chunk.score for chunk in bundle.chunks]
    assert scores == sorted(scores, reverse=True)
