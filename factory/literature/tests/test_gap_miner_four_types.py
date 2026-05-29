"""Spec 007 §7: the Gap Miner emits at least one example of each underscored gap_type.

These are content-derived (no constant rationales/confidences): the fixture graph
(``fixtures/graph.json``) is constructed so that real topology/text analysis surfaces
every gap type, and the test asserts the artifacts verify and carry promoted-only
sources.
"""

from __future__ import annotations

from factory.artifacts.api import GapType
from factory.literature.api import load_fixture_works, mine_gap_candidates

_ALL_TYPES = {gap_type.value for gap_type in GapType}


def test_all_four_gap_types_detected_from_fixture_graph() -> None:
    works = tuple(load_fixture_works().values())

    gaps = mine_gap_candidates(works, seed_query="stellarator coil simplicity")

    promoted_ids = {work.work_id for work in works}
    assert {gap.gap_type.value for gap in gaps} == _ALL_TYPES
    for gap in gaps:
        gap.verify_self()  # real provenance hash over canonical content
        assert 0.0 <= gap.confidence <= 1.0
        assert gap.rationale  # non-empty, gap-specific rationale
        assert set(gap.source_papers) <= promoted_ids


def test_gap_candidate_confidences_are_distinct_not_constant() -> None:
    works = tuple(load_fixture_works().values())

    gaps = mine_gap_candidates(works, seed_query="stellarator coil simplicity")

    confidences = [gap.confidence for gap in gaps]
    # The former placebo emitted the constants 0.72/0.68/0.61/0.55 for every input;
    # derived confidences differ across types AND are not those literals.
    assert len(set(confidences)) == len(confidences)
    assert confidences != [0.72, 0.68, 0.61, 0.55]
