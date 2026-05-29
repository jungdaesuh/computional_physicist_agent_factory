"""Anti-placebo proof: DIFFERENT inputs yield DIFFERENT gaps and confidences.

The old miner returned four constant rationales + constant confidences for ANY
non-empty input. These tests build several distinct paper graphs and assert the
detected gap_types and confidences genuinely depend on the input content/topology —
the property a placebo cannot have. They also assert GapCandidate persistence with a
real provenance hash and the promoted-only source_papers contract (spec §4.4).
"""

from __future__ import annotations

from pathlib import Path

from factory.artifacts.api import GapCandidate, load_artifact_verified, write_artifact_atomic
from factory.literature.api import OpenAlexAuthor, OpenAlexWork, mine_gap_candidates


def _work(
    work_id: str,
    *,
    title: str,
    abstract: str,
    refs: tuple[str, ...] = (),
    related: tuple[str, ...] = (),
    citations: int = 10,
    year: int = 2024,
) -> OpenAlexWork:
    return OpenAlexWork(
        work_id=work_id,
        title=title,
        abstract=abstract,
        referenced_work_ids=refs,
        related_work_ids=related,
        is_open_access=True,
        doi=f"10/{work_id}",
        citation_count=citations,
        publication_year=year,
        authors=(OpenAlexAuthor(name="Test Author"),),
    )


def _two_disconnected_clusters() -> tuple[OpenAlexWork, ...]:
    # Cluster A uses bayesian optimization; cluster B uses finite element. They
    # share "stellarator coil" vocabulary but no citation edge -> structural hole +
    # methodology transfer, but NO contradiction/negative-result signal.
    return (
        _work(
            "A1",
            title="Stellarator coil bayesian optimization",
            abstract="bayesian optimization improves stellarator coil simplicity",
            refs=("A2",),
        ),
        _work(
            "A2",
            title="Stellarator coil filament bayesian optimization",
            abstract="bayesian optimization of stellarator coil filaments improves tolerance",
            related=("A1",),
        ),
        _work(
            "B1",
            title="Stellarator coil finite element analysis",
            abstract="finite element analysis of stellarator coil stress improves design",
            refs=("B2",),
        ),
        _work(
            "B2",
            title="Stellarator coil supports finite element",
            abstract="finite element study of stellarator coil supports improves margins",
            related=("B1",),
        ),
    )


def _contradiction_pair() -> tuple[OpenAlexWork, ...]:
    # One paper asserts improved confinement, the other reports a null on the same
    # entity -> contradiction; both cite a common ancestor so they are one cluster
    # (no structural hole).
    return (
        _work(
            "P0",
            title="Confinement baseline",
            abstract="confinement baseline plasma study",
            citations=200,
        ),
        _work(
            "P1",
            title="Improved plasma confinement",
            abstract="we significantly improve plasma confinement effective across scenarios",
            refs=("P0",),
        ),
        _work(
            "P2",
            title="Confinement attempt",
            abstract="did not improve plasma confinement; no significant effect; attempt failed",
            refs=("P0",),
        ),
    )


def _single_cluster_no_signal() -> tuple[OpenAlexWork, ...]:
    # One tightly-connected cluster, uniform positive polarity, no limitations ->
    # no gap clears any floor.
    return (
        _work(
            "S1",
            title="Coil topic alpha",
            abstract="coil topic alpha improves results",
            refs=("S2",),
            related=("S3",),
        ),
        _work(
            "S2",
            title="Coil topic alpha two",
            abstract="coil topic alpha improves results further",
            related=("S1", "S3"),
        ),
        _work(
            "S3",
            title="Coil topic alpha three",
            abstract="coil topic alpha improves results again",
            refs=("S2",),
            related=("S1",),
        ),
    )


def _types(works: tuple[OpenAlexWork, ...]) -> set[str]:
    return {
        gap.gap_type.value
        for gap in mine_gap_candidates(works, seed_query="stellarator coil confinement")
    }


def test_different_inputs_produce_different_gap_type_sets() -> None:
    clusters_types = _types(_two_disconnected_clusters())
    contradiction_types = _types(_contradiction_pair())
    none_types = _types(_single_cluster_no_signal())

    # Disconnected clusters surface structural/methodology gaps but not contradiction.
    assert "structural_hole" in clusters_types
    assert "methodology_transfer" in clusters_types
    assert "contradiction" not in clusters_types
    # The contradiction pair surfaces contradiction but not a structural hole.
    assert "contradiction" in contradiction_types
    assert "structural_hole" not in contradiction_types
    # A uniform single cluster surfaces nothing (the placebo would emit four).
    assert none_types == set()
    # The three inputs genuinely disagree.
    assert clusters_types != contradiction_types != none_types


def test_same_gap_type_gets_different_confidence_for_different_evidence() -> None:
    # A blatant null ("failed", "no significant", "did not") vs a milder single
    # limitation should yield different negative_result confidences.
    strong = (
        _work(
            "N0", title="Confinement base", abstract="confinement plasma baseline", citations=300
        ),
        _work(
            "Nstrong",
            title="Confinement null",
            abstract="did not improve confinement; no significant effect; the attempt failed",
            refs=("N0",),
            citations=1,
            year=2025,
        ),
    )
    mild = (
        _work(
            "N0", title="Confinement base", abstract="confinement plasma baseline", citations=300
        ),
        _work(
            "Nmild",
            title="Confinement limited",
            abstract="confinement improved but the approach is limited to small aspect ratio",
            refs=("N0",),
            citations=1,
            year=2025,
        ),
    )

    strong_conf = _negative_confidence(strong)
    mild_conf = _negative_confidence(mild)

    assert strong_conf is not None and mild_conf is not None
    assert strong_conf != mild_conf


def test_gap_candidate_persists_with_real_provenance_hash_and_roundtrips(tmp_path: Path) -> None:
    gaps = mine_gap_candidates(_contradiction_pair(), seed_query="plasma confinement")
    assert gaps
    artifacts_dir = tmp_path / "artifacts"

    digest = write_artifact_atomic(artifacts_dir, gaps[0])

    # The persisted hash is the real content hash, not a zero placeholder.
    assert digest == gaps[0].provenance_hash
    assert digest != "0" * 64
    reloaded = load_artifact_verified(artifacts_dir / f"{digest}.json", GapCandidate)
    reloaded.verify_self()
    assert reloaded.gap_type == gaps[0].gap_type


def test_source_papers_are_promoted_only() -> None:
    # The promoted set is a strict subset (drop B2); a finding's sources must never
    # include a non-promoted work even though the dropped work is topically related.
    works = _two_disconnected_clusters()
    promoted = tuple(work for work in works if work.work_id != "B2")
    promoted_ids = {work.work_id for work in promoted}

    gaps = mine_gap_candidates(promoted, seed_query="stellarator coil")

    assert gaps
    for gap in gaps:
        assert set(gap.source_papers) <= promoted_ids
        assert "B2" not in gap.source_papers


def _negative_confidence(works: tuple[OpenAlexWork, ...]) -> float | None:
    for gap in mine_gap_candidates(works, seed_query="plasma confinement"):
        if gap.gap_type.value == "negative_result":
            return gap.confidence
    return None
