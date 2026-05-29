"""The PaperRanker is multi-factor, graph-role-aware, MMR-diversified, deterministic."""

from __future__ import annotations

from factory.literature.api import OpenAlexAuthor, OpenAlexWork, rank_papers
from factory.literature.ranking import GraphRole, ScoringWeights, order_works


def _work(
    work_id: str,
    *,
    title: str = "stellarator coil",
    abstract: str = "stellarator coil optimization",
    refs: tuple[str, ...] = (),
    related: tuple[str, ...] = (),
    citations: int = 10,
    year: int = 2024,
    oa: bool = True,
    pdf: str | None = "https://example.test/p.pdf",
) -> OpenAlexWork:
    return OpenAlexWork(
        work_id=work_id,
        title=title,
        abstract=abstract,
        referenced_work_ids=refs,
        related_work_ids=related,
        is_open_access=oa,
        doi=None,
        citation_count=citations,
        publication_year=year,
        authors=(OpenAlexAuthor(name="A"),),
        pdf_url=pdf,
    )


def test_ranking_is_deterministic() -> None:
    works = (_work("W1", citations=5), _work("W2", citations=50), _work("W3", citations=20))

    first = order_works(works, seed_query="stellarator coil")
    second = order_works(works, seed_query="stellarator coil")

    assert tuple(w.work_id for w in first) == tuple(w.work_id for w in second)
    assert {w.work_id for w in first} == {"W1", "W2", "W3"}


def test_ranking_is_not_the_degenerate_citation_sort() -> None:
    # A low-citation but highly seed-relevant bridge should be able to outrank a
    # high-citation off-topic leaf — impossible under the old (-citation) sort.
    bridge = _work(
        "BR",
        title="stellarator coil optimization survey",
        abstract="stellarator coil optimization survey bridging two areas",
        refs=("X1",),
        related=("X2",),
        citations=5,
    )
    leaf_a = _work(
        "X1", title="tokamak divertor", abstract="tokamak divertor heat exhaust", citations=400
    )
    leaf_b = _work(
        "X2", title="magnet cryostat", abstract="magnet cryostat cooling design", citations=400
    )

    ranked = rank_papers((bridge, leaf_a, leaf_b), seed_query="stellarator coil optimization")
    order = [paper.work_id for paper in ranked]

    by_id = {paper.work_id: paper for paper in ranked}
    assert by_id["BR"].role == GraphRole.BRIDGE
    # A low-citation, on-topic bridge outranks high-citation off-topic papers —
    # impossible under the old (is_oa, -citation, year, id) sort.
    assert order[0] == "BR"


def test_graph_roles_cover_bridge_seminal_extension_leaf() -> None:
    seminal = _work("SEM", citations=500)
    ext_a = _work("EA", refs=("SEM",))
    ext_b = _work("EB", refs=("SEM",))
    leaf = _work("LEAF", refs=(), related=())

    ranked = rank_papers((seminal, ext_a, ext_b, leaf), seed_query="stellarator coil")
    roles = {paper.work_id: paper.role for paper in ranked}

    assert roles["SEM"] == GraphRole.SEMINAL  # referenced by 2 in-set works
    assert roles["EA"] == GraphRole.EXTENSION  # references an in-set work
    assert roles["LEAF"] == GraphRole.LEAF
    for paper in ranked:
        assert paper.rationale  # every ranked paper carries a rationale


def test_mmr_promotes_diversity_over_near_duplicates() -> None:
    # Two near-identical top papers + one distinct: MMR should not place both
    # duplicates before the distinct paper.
    dup1 = _work("D1", title="stellarator coil bayesian optimization", citations=100)
    dup2 = _work("D2", title="stellarator coil bayesian optimization", citations=95)
    distinct = _work("DX", title="stellarator coil finite element stress", citations=90)

    weights = ScoringWeights(diversity_lambda=0.3)
    ranked = order_works((dup1, dup2, distinct), seed_query="stellarator coil", weights=weights)
    order = [w.work_id for w in ranked]

    # The distinct paper is pulled ahead of the second near-duplicate.
    assert order.index("DX") < order.index("D2")
