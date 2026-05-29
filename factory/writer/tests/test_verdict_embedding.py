"""C3/C4 verdict embedding + preserved-dissent rendering (spec 011 §5.8).

The C4 fixture carries a preserved dissent; this asserts the dissent text survives
into the LaTeX side-notes AND that both verdict hashes are embedded in the
artifact JSON (the UI sidebar joins on the hashes; the side-notes are for offline
reading). Also asserts a missing verdict raises ``NoCouncilVerdictsToEmbed``.
"""

from __future__ import annotations

import pytest

from factory.writer import NoCouncilVerdictsToEmbed, Writer
from factory.writer.fixtures import WriterFixture


def test_preserved_dissent_survives_into_latex_and_hashes_embedded(
    passed_fixture: WriterFixture,
) -> None:
    """The C4 dissent renders as a margin note and both verdict hashes are embedded."""
    # The sample_passed fixture's C4 verdict carries one preserved dissent.
    assert passed_fixture.c4_verdict.preserved_dissents

    report = Writer.mock_writer().write_report(
        passed_fixture.hypothesis,
        passed_fixture.evidence,
        passed_fixture.c3_verdict,
        passed_fixture.c4_verdict,
        figure_paths=(),
        cycle_id="verdict",
    )

    # Both verdict hashes embedded in the artifact (the UI join key).
    assert report.embedded_council_verdict_hashes == (
        passed_fixture.c3_verdict.provenance_hash,
        passed_fixture.c4_verdict.provenance_hash,
    )

    # The dissent text survives into the LaTeX as a margin note (offline reading).
    dissent = passed_fixture.c4_verdict.preserved_dissents[0]
    assert "\\marginpar" in report.latex_source
    # A distinctive token from the dissent view appears in the rendered source.
    assert "surrogate" in report.latex_source.lower()
    assert dissent.persona.value in report.latex_source


def test_missing_verdict_raises(passed_fixture: WriterFixture) -> None:
    """A missing C3/C4 verdict is a state-machine ordering bug, raised loudly (§6)."""
    writer = Writer.mock_writer()
    with pytest.raises(NoCouncilVerdictsToEmbed):
        writer.write_report(
            passed_fixture.hypothesis,
            passed_fixture.evidence,
            None,  # type: ignore[arg-type]  # deliberately violating the contract at runtime
            passed_fixture.c4_verdict,
            figure_paths=(),
            cycle_id="missing-verdict",
        )
