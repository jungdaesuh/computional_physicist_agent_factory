"""Agent-facing literature tools (SPEC.md §6.4 / spec 007 §10).

The five tools an agent (or the operator) drives the literature pipeline with. Each
is a thin, typed function over the module's collaborators (an ``OpenAlexClientProtocol``,
an ``OpenAlexGraphStore``, a ``PaperStore``) so the surface is unit-testable with the
in-memory client and never originates a live call on its own:

  - openalex_seed_search(client, query, filters)        — find seed works.
  - openalex_expand(client, work_id, direction, limit)  — one backward/forward hop.
  - openalex_traverse(client, graph_store, seed_ids, policy) — bounded traversal -> run id.
  - openalex_graph_summary(works, run_id)               — bridge/seminal/extension roles + counts.
  - promote_papers_to_paper_store(paper_store, work_ids)— promote into PDF/OCR + evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Literal

from factory.literature.client import OpenAlexClientProtocol, OpenAlexWork
from factory.literature.graph_store import OpenAlexGraphStore
from factory.literature.miner import TraversalPolicy, traverse_openalex
from factory.literature.paper_store import PaperStore, PaperStoreEntry
from factory.literature.ranking import GraphRole, rank_papers

Direction = Literal["backward", "forward"]


def openalex_seed_search(
    client: OpenAlexClientProtocol,
    query: str,
    filters: Mapping[str, str | int | bool] | None = None,
    *,
    limit: int = 5,
) -> tuple[str, ...]:
    """Find seed OpenAlex works for a research question (SPEC §6.4)."""
    works = client.search_works(query, dict(filters or {}), limit=limit)
    return tuple(work.work_id for work in works)


def openalex_expand(
    client: OpenAlexClientProtocol,
    work_id: str,
    direction: Direction,
    limit: int,
) -> tuple[str, ...]:
    """Inspect one hop of backward or forward citation edges (SPEC §6.4)."""
    if direction == "backward":
        return client.get_backward_references(work_id)[:limit]
    return client.get_forward_citations(work_id, limit=limit, max_pages=1)


def openalex_traverse(
    client: OpenAlexClientProtocol,
    graph_store: OpenAlexGraphStore,
    seed_ids: Sequence[str],
    policy: TraversalPolicy,
) -> str:
    """Run a bounded traversal with a stored policy; return a compact run ID (SPEC §6.4).

    The traversal cache-writes works and edges and opens exactly one traversal run
    in the graph store; the most recent run ID is returned for ``openalex_graph_
    summary``.
    """
    asyncio.run(traverse_openalex(tuple(seed_ids), client, policy, graph_store))
    run_id = graph_store.latest_run_id()
    if run_id is None:
        raise ValueError("traversal did not record a run in the graph store")
    return run_id


def openalex_graph_summary(
    works: Sequence[OpenAlexWork],
    run_id: str | None = None,
) -> dict[str, object]:
    """Summarize bridge papers, seminal ancestors, and recent extensions (SPEC §6.4).

    Derives each work's structural role from the local citation subgraph (the same
    tagging the ranker uses) and buckets the work IDs by role so an agent can see
    which papers bridge clusters, which are seminal hubs, and which are extensions.
    """
    ranked = rank_papers(works)
    buckets: dict[str, list[str]] = {role.value: [] for role in GraphRole}
    for paper in ranked:
        buckets[paper.role.value].append(paper.work_id)
    summary: dict[str, object] = {
        "work_count": len(ranked),
        "bridges": tuple(buckets[GraphRole.BRIDGE.value]),
        "seminal": tuple(buckets[GraphRole.SEMINAL.value]),
        "extensions": tuple(buckets[GraphRole.EXTENSION.value]),
        "leaves": tuple(buckets[GraphRole.LEAF.value]),
        "top_ranked": tuple(paper.work_id for paper in ranked[:5]),
    }
    if run_id is not None:
        summary["run_id"] = run_id
    return summary


def promote_papers_to_paper_store(
    paper_store: PaperStore,
    work_ids: Sequence[str],
    *,
    fetch_pdf: bool = False,
) -> tuple[PaperStoreEntry, ...]:
    """Move selected works into the Paper Store with text + evidence (SPEC §6.4)."""
    return paper_store.promote(work_ids, fetch_pdf=fetch_pdf)


__all__ = [
    "Direction",
    "openalex_expand",
    "openalex_graph_summary",
    "openalex_seed_search",
    "openalex_traverse",
    "promote_papers_to_paper_store",
]
