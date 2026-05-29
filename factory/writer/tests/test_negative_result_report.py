"""Negative-Result Discussion is first-class for non-passed results (spec 011 §3.1, §5.5).

The anti-p-hacking invariant (`SPEC.md` §10 #4): a falsified/inconclusive
hypothesis STILL emits a RunReport, and that report carries a non-trivial,
non-hedging Negative-Result Discussion anchored at ``sec:negative_result``.
"""

from __future__ import annotations

import pytest

from factory.writer import Writer
from factory.writer.fixtures import WriterFixture

_HEDGE_WORDS = ("promising", "encouraging", "almost passed", "nearly")


@pytest.mark.parametrize("fixture_name", ["sample_falsified", "sample_inconclusive"])
def test_negative_result_section_present_and_unhedged(
    fixture_name: str,
    falsified_fixture: WriterFixture,
    inconclusive_fixture: WriterFixture,
) -> None:
    """A non-passed hypothesis emits a report with a named, unhedged negative section."""
    fixture = falsified_fixture if fixture_name == "sample_falsified" else inconclusive_fixture
    writer = Writer.mock_writer()

    report = writer.write_report(
        fixture.hypothesis,
        fixture.evidence,
        fixture.c3_verdict,
        fixture.c4_verdict,
        figure_paths=(),
        cycle_id="neg",
    )

    # The report STILL emits and self-verifies.
    report.verify_self()

    # The negative-result section is present in section_index with the stable anchor
    # the operator UI + C5 audit join on (spec §3.1).
    negative = [s for s in report.section_index if s.kind == "negative_result"]
    assert len(negative) == 1
    assert negative[0].anchor == "sec:negative_result"

    body = (negative[0].body_md or "").lower()
    assert body.strip(), "negative-result body must be non-trivial"
    # The prompt mandates an explicit, unhedged failure statement.
    assert "we did not find" in body
    for hedge in _HEDGE_WORDS:
        assert hedge not in body, f"negative-result section must not hedge ({hedge!r})"

    # The section is also reachable in the LaTeX via its anchor.
    assert "\\label{sec:negative_result}" in report.latex_source


def test_passed_report_omits_negative_result_by_default(passed_fixture: WriterFixture) -> None:
    """A clean pass omits the Negative-Result Discussion (config default)."""
    report = Writer.mock_writer().write_report(
        passed_fixture.hypothesis,
        passed_fixture.evidence,
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="pass",
    )
    assert all(s.kind != "negative_result" for s in report.section_index)
