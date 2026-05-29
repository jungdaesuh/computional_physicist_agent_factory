"""End-to-end literature discovery hook + GapCandidate persistence (spec 007 §3).

This is the canonical state-machine entry point spec §3 assigns to the literature
module (``factory/literature/api.py`` re-exports it). It runs the full Phase-0
pipeline as one bounded step:

    seed search -> bounded traversal -> rank -> promote top-k -> extract evidence
                -> mine gaps over the PROMOTED set -> persist GapCandidate artifacts

and returns a serialisable result whose ``gap_candidate_hashes`` point at the
persisted, content-addressed artifacts so the G0 gate can forward a real
GapCandidate (not just a count) to G1/C1.

Two contract fixes land here versus the previous state-machine-owned copy:

  - source_papers = promoted-only. Gap mining receives the promoted top-k works
    (and their PaperStore-extracted evidence), so ``GapCandidate.source_papers``
    are promoted Work IDs (spec §4.4) — the former "full ranked set" leak is gone.
  - GapCandidates are PERSISTED. Each mined candidate is written via the artifacts
    persistence boundary (``write_artifact_atomic``: verify-then-atomic-write) into
    ``<run>/artifacts``; its real ``provenance_hash`` is the SHA-256 of canonical
    content, so a consumer can ``load_artifact_verified`` and ``verify_self``.

The miner is given a budget-gated ``GapJudge`` only when a ``DecisionClient`` is
supplied; mock/offline runs pass none and use the deterministic heuristic path.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path

from factory.artifacts.api import GapCandidate, write_artifact_atomic
from factory.literature.client import (
    InMemoryOpenAlexClient,
    OpenAlexClient,
    OpenAlexClientProtocol,
    OpenAlexWork,
)
from factory.literature.fixture_data import load_fixture_works
from factory.literature.graph_store import OpenAlexGraphStore
from factory.literature.llm_judge import GapJudge
from factory.literature.miner import (
    TraversalPolicy,
    mine_gap_candidates,
    rank_works,
    traverse_openalex,
)
from factory.literature.paper_store import PaperStore
from factory.llm_client import DecisionClient

logger = logging.getLogger("factory.literature.discovery")


@dataclass(frozen=True, slots=True)
class LiteratureDiscoveryRequest:
    """Inputs the state machine needs to run spec-007 discovery as one bounded step."""

    seed_query: str
    graph_db_path: Path
    paper_store_root: Path
    max_depth: int = 2
    branch_factor: int = 10
    max_nodes: int = 500
    max_pages: int = 5
    wall_clock_seconds: float = 120.0
    promote_top_k: int = 3
    mock_mode: bool = False
    rebuild_graph_store: bool = False
    gap_judge_cost_ceiling_usd: float | None = None


@dataclass(frozen=True, slots=True)
class LiteratureDiscoveryResult:
    """Summary handed from literature discovery into G0/G1 scheduling.

    ``gap_candidate_hashes`` are the provenance hashes of the persisted
    GapCandidate artifacts under ``artifacts_dir`` (highest-confidence first), so
    the G0 gate forwards a real artifact rather than a count.
    """

    source_work_ids: tuple[str, ...]
    promoted_work_ids: tuple[str, ...]
    gap_types: tuple[str, ...]
    gap_candidate_hashes: tuple[str, ...]
    artifacts_dir: Path
    graph_summary: dict[str, int | str]
    gap_judge_cost_usd: float = field(default=0.0)


def run_literature_discovery(
    request: LiteratureDiscoveryRequest,
    client: OpenAlexClientProtocol | None = None,
    *,
    decision_client: DecisionClient | None = None,
) -> LiteratureDiscoveryResult:
    """Run seed search, traversal, promotion, gap mining, and GapCandidate persistence.

    Args:
        request: Bounded-discovery inputs (seed query, budget, store paths).
        client: OpenAlex client; defaults to a fixture client in mock mode or a
            live ``OpenAlexClient`` otherwise.
        decision_client: Optional shared LLM client. When supplied, gap findings
            are adjudicated by a budget-gated ``GapJudge`` (model
            ``google/gemini-3.5-flash``); when ``None`` the deterministic heuristic
            path is used (no LLM call). Tests pass a ``FileClient`` here.
    """
    graph_store = OpenAlexGraphStore(request.graph_db_path, rebuild=request.rebuild_graph_store)
    resolved_client = client or _default_client(request.mock_mode)
    seed_works = resolved_client.search_works(
        request.seed_query, {"open_access.is_oa": True}, limit=request.branch_factor
    )
    policy = TraversalPolicy(
        max_depth=request.max_depth,
        branch_factor=request.branch_factor,
        require_open_access=True,
        max_nodes=request.max_nodes,
        max_pages=request.max_pages,
        wall_clock_seconds=request.wall_clock_seconds,
        promote_top_k_to_paper_store=request.promote_top_k,
    )
    accepted_works = asyncio.run(
        traverse_openalex(
            tuple(work.work_id for work in seed_works), resolved_client, policy, graph_store
        )
    )
    ranked = rank_works(accepted_works, seed_query=request.seed_query)
    promoted_works = ranked[: request.promote_top_k]
    paper_store = PaperStore(
        request.paper_store_root, graph_store=graph_store, client=resolved_client
    )
    promoted = paper_store.promote(tuple(work.work_id for work in promoted_works))
    promoted_ids = tuple(entry.work_id for entry in promoted)
    judge = _build_judge(decision_client, request.gap_judge_cost_ceiling_usd)
    candidates = _mine(promoted_works, paper_store, promoted_ids, request.seed_query, judge)
    artifacts_dir = request.paper_store_root.parent / "artifacts"
    hashes = tuple(write_artifact_atomic(artifacts_dir, candidate) for candidate in candidates)
    return LiteratureDiscoveryResult(
        source_work_ids=tuple(work.work_id for work in ranked),
        promoted_work_ids=promoted_ids,
        gap_types=tuple(candidate.gap_type.value for candidate in candidates),
        gap_candidate_hashes=hashes,
        artifacts_dir=artifacts_dir,
        graph_summary=graph_store.summary(),
        gap_judge_cost_usd=judge.spent_usd if judge is not None else 0.0,
    )


def _mine(
    promoted_works: tuple[OpenAlexWork, ...],
    paper_store: PaperStore,
    promoted_ids: tuple[str, ...],
    seed_query: str,
    judge: GapJudge | None,
) -> tuple[GapCandidate, ...]:
    """Mine GapCandidates over the promoted set + its PaperStore-extracted evidence.

    Returns an empty tuple on a null mining run (no promoted paper, or no gap
    cleared the detection threshold) — a non-fatal outcome the gate treats as
    scope-expansion via ``len(gap_types) == 0``.
    """
    if not promoted_works:
        return ()
    evidence = paper_store.evidence_map(promoted_ids)
    candidates = mine_gap_candidates(
        promoted_works, seed_query=seed_query, evidence_by_id=evidence, judge=judge
    )
    if not candidates:
        logger.info("literature discovery: no gap cleared the detection threshold")
    return candidates


def _build_judge(
    decision_client: DecisionClient | None, ceiling_usd: float | None
) -> GapJudge | None:
    if decision_client is None:
        return None
    return GapJudge(decision_client, cost_ceiling_usd=ceiling_usd)


def _default_client(mock_mode: bool) -> OpenAlexClientProtocol:
    if mock_mode:
        return InMemoryOpenAlexClient(load_fixture_works())
    return OpenAlexClient()


__all__ = [
    "LiteratureDiscoveryRequest",
    "LiteratureDiscoveryResult",
    "run_literature_discovery",
]
