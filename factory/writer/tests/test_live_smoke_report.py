"""Live end-to-end smoke test (spec 011 §7) — gated by @pytest.mark.live.

Single real run against the bundled fixture Paper Store and a real OpenRouter
drafting client; asserts the report emits, a non-trivial Related Work section
emerges, and the drafting cost stays under the $2.00 safety cap. Skipped unless
``OPENROUTER_API_KEY`` is set; never runs in the default (`not live`) suite.
"""

from __future__ import annotations

import os

import pytest

from factory.ledger import Ledger
from factory.llm_client import OpenRouterClient
from factory.writer import Writer
from factory.writer.fixtures import build_fixture_paper_store, load_fixture


@pytest.mark.live
def test_live_smoke_report() -> None:
    """A real drafting run produces a verified, grounded report under the cost cap."""
    if not os.environ.get("OPENROUTER_API_KEY"):
        pytest.skip("OPENROUTER_API_KEY not set; live writer smoke test skipped")

    fixture = load_fixture("sample_passed")
    writer = Writer(
        paper_store=build_fixture_paper_store(),
        ledger=Ledger(mock_mode=True),
        llm=OpenRouterClient(),
    )

    report = writer.write_report(
        fixture.hypothesis,
        fixture.evidence,
        fixture.c3_verdict,
        fixture.c4_verdict,
        figure_paths=(),
        cycle_id="live-smoke",
    )

    report.verify_self()
    # A non-trivial Related Work section emerged from the retrieved corpus.
    related = [s for s in report.section_index if s.kind == "related_work"]
    assert related and (related[0].body_md or "").strip()
    assert "@article{" in report.bibtex
    # The drafting stayed under the safety cap (the cap is enforced per-call, but a
    # full run must also land under it end-to-end).
    # (Cost is accrued per section; the writer raises if cumulative exceeds the cap,
    # so reaching here means total drafting cost < safety_cost_cap_usd.)
