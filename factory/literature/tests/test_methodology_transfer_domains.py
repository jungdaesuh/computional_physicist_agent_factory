# test_methodology_transfer_domains.py — cross-domain pair on methodology_transfer (Phase C)
#
# Two observable contracts:
#   1. SSOT boundary: real fixture-driven detection is domain-label-FREE. A
#      methodology_transfer GapCandidate mined from the fixture graph carries
#      source_domain/target_domain == None (citation clusters have no physical-domain
#      label; the real domain pair is resolved downstream at the G1 spec-minting seam).
#   2. Threading wire: when a GapFinding DOES carry a distinct (source, target) domain
#      pair, mine_gap_candidates propagates it into the emitted GapCandidate verbatim,
#      with source_domain != target_domain (the cross-domain methodology-transfer case).

from __future__ import annotations

import pytest

from factory.artifacts.api import GapType
from factory.literature import miner
from factory.literature.analysis import GapFinding
from factory.literature.api import load_fixture_works, mine_gap_candidates
from factory.literature.client import OpenAlexAuthor, OpenAlexWork


def _work(work_id: str) -> OpenAlexWork:
    return OpenAlexWork(
        work_id=work_id,
        title=f"paper {work_id}",
        abstract="molecular dynamics relaxation scheme for transport",
        referenced_work_ids=(),
        related_work_ids=(),
        is_open_access=True,
        doi=None,
        citation_count=3,
        publication_year=2024,
        authors=(OpenAlexAuthor(name="A"),),
        pdf_url=None,
    )


def test_fixture_methodology_transfer_gap_has_no_domain_labels() -> None:
    """The SSOT boundary: analysis emits NO physical domains on a methodology_transfer
    gap, so the mined GapCandidate's domain pair is (None, None) until the gate resolves it."""
    works = tuple(load_fixture_works().values())

    gaps = mine_gap_candidates(works, seed_query="stellarator coil simplicity")

    transfer = [g for g in gaps if g.gap_type is GapType.METHODOLOGY_TRANSFER]
    assert transfer, "fixture graph is expected to surface a methodology_transfer gap"
    for gap in transfer:
        assert gap.source_domain is None
        assert gap.target_domain is None
        gap.verify_self()


def test_distinct_domain_pair_threads_into_gap_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A methodology_transfer finding carrying source != target domains yields a
    GapCandidate with that exact distinct pair (the cross-domain transfer wire).

    detect_gaps is the producer; the analysis layer keeps domains None by design, so a
    distinct pair is injected at that seam to prove mine_gap_candidates THREADS whatever
    the finding carries into the artifact (and that source_domain != target_domain
    survives — the 'methodology transferred from MD into plasma' case)."""
    finding = GapFinding(
        gap_type_value="methodology_transfer",
        confidence=0.62,
        rationale="Method 'replica_exchange' is established in MD but absent from plasma.",
        source_work_ids=("W-1",),
        source_domain="molecular_dynamics",
        target_domain="plasma",
    )
    def _fake_detect_gaps(
        *args: object, **kwargs: object
    ) -> tuple[GapFinding, ...]:
        del args, kwargs
        return (finding,)

    monkeypatch.setattr(miner, "detect_gaps", _fake_detect_gaps)

    gaps = mine_gap_candidates((_work("W-1"),), seed_query="md to plasma transport")

    assert len(gaps) == 1
    gap = gaps[0]
    assert gap.gap_type is GapType.METHODOLOGY_TRANSFER
    assert gap.source_domain == "molecular_dynamics"
    assert gap.target_domain == "plasma"
    assert gap.source_domain != gap.target_domain
    # The populated pair is content: it re-enters the provenance hash and self-verifies.
    gap.verify_self()
