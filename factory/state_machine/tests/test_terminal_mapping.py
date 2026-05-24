"""Terminal-state -> EvidenceResult mapping (spec 003 §5.4, §7 #10).

The granular ``TerminalState`` (nine values) is collapsed to the closed,
four-valued ``EvidenceResult`` by ``terminal_to_evidence_result``. This is a
correctness boundary: the Evidence Ledger's downstream consumers reason over the
four results, while the granular terminal is preserved verbatim on the entry. A
single drifted row would silently mislabel a finding (e.g. a falsified result
recorded as passed), so this test pins every row of the §5.4 table EXACTLY and
proves the enum it maps onto is closed at four values.

One assertion per row (DAMP) so a regression names the exact terminal that drifted.
"""

from __future__ import annotations

from factory.artifacts import EvidenceResult
from factory.state_machine.api import TerminalState, terminal_to_evidence_result


def test_published_external_maps_to_passed() -> None:
    assert terminal_to_evidence_result(TerminalState.PUBLISHED_EXTERNAL) is EvidenceResult.PASSED


def test_published_internal_only_maps_to_passed() -> None:
    assert (
        terminal_to_evidence_result(TerminalState.PUBLISHED_INTERNAL_ONLY)
        is EvidenceResult.PASSED
    )


def test_falsified_maps_to_falsified() -> None:
    assert terminal_to_evidence_result(TerminalState.FALSIFIED) is EvidenceResult.FALSIFIED


def test_intractable_maps_to_intractable() -> None:
    assert terminal_to_evidence_result(TerminalState.INTRACTABLE) is EvidenceResult.INTRACTABLE


def test_inconclusive_maps_to_inconclusive() -> None:
    assert terminal_to_evidence_result(TerminalState.INCONCLUSIVE) is EvidenceResult.INCONCLUSIVE


def test_discarded_maps_to_inconclusive() -> None:
    assert terminal_to_evidence_result(TerminalState.DISCARDED) is EvidenceResult.INCONCLUSIVE


def test_parked_for_scope_expansion_maps_to_inconclusive() -> None:
    assert (
        terminal_to_evidence_result(TerminalState.PARKED_FOR_SCOPE_EXPANSION)
        is EvidenceResult.INCONCLUSIVE
    )


def test_parked_for_lack_of_tooling_maps_to_inconclusive() -> None:
    assert (
        terminal_to_evidence_result(TerminalState.PARKED_FOR_LACK_OF_TOOLING)
        is EvidenceResult.INCONCLUSIVE
    )


def test_dedup_skip_maps_to_inconclusive() -> None:
    assert terminal_to_evidence_result(TerminalState.DEDUP_SKIP) is EvidenceResult.INCONCLUSIVE


def test_every_terminal_state_has_a_mapping() -> None:
    """The mapping is total over TerminalState (no terminal can be unmapped).

    A new TerminalState added without a §5.4 row would raise here rather than at
    cycle terminal in production — the function is deliberately undefended so the
    gap surfaces loudly.
    """
    for terminal in TerminalState:
        assert isinstance(terminal_to_evidence_result(terminal), EvidenceResult)


def test_evidence_result_is_closed_at_four_values() -> None:
    """EvidenceResult stays closed at four values (spec §5.4); granular terminal
    detail lives on EvidenceLedgerEntry.terminal_state, never by extending this enum."""
    assert {result.value for result in EvidenceResult} == {
        "passed",
        "falsified",
        "intractable",
        "inconclusive",
    }
