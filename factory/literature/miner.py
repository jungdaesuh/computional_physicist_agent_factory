from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from factory.artifacts.api import ArtifactHash, GapCandidate, GapType
from factory.literature.analysis import GapFinding, detect_gaps
from factory.literature.client import OpenAlexClientProtocol, OpenAlexWork
from factory.literature.errors import (
    GapMinerProducedNoCandidates,
    OpenAlexAPIError,
    OpenAlexPermanentError,
    TraversalBudgetExhausted,
)
from factory.literature.evidence import ExtractedEvidence, extract_evidence
from factory.literature.graph_store import OpenAlexGraphStore
from factory.literature.llm_judge import GapJudge
from factory.literature.ranking import ScoringWeights, order_works

logger = logging.getLogger("factory.literature.miner")

_ZERO_HASH: ArtifactHash = "0" * 64


@dataclass(frozen=True, slots=True)
class TraversalPolicy:
    """Traversal bounds for OpenAlex graph expansion."""

    max_depth: int
    branch_factor: int
    require_open_access: bool
    max_nodes: int = 500
    max_pages: int = 5
    wall_clock_seconds: float = 120.0
    include_forward_citations: bool = True
    backward_branch_factor: int | None = None
    forward_branch_factor: int | None = None
    promote_top_k_to_paper_store: int = 3

    def to_json_object(self) -> dict[str, object]:
        return {
            "max_depth": self.max_depth,
            "branch_factor": self.branch_factor,
            "require_open_access": self.require_open_access,
            "max_nodes": self.max_nodes,
            "max_pages": self.max_pages,
            "wall_clock_seconds": self.wall_clock_seconds,
            "include_forward_citations": self.include_forward_citations,
            "backward_branch_factor": self.backward_branch_factor,
            "forward_branch_factor": self.forward_branch_factor,
            "promote_top_k_to_paper_store": self.promote_top_k_to_paper_store,
        }


async def traverse_openalex(
    seed_work_ids: tuple[str, ...],
    client: OpenAlexClientProtocol,
    policy: TraversalPolicy,
    graph_store: OpenAlexGraphStore | None = None,
) -> tuple[OpenAlexWork, ...]:
    """Traverse backward/forward OpenAlex citation edges under explicit bounds."""

    if policy.max_nodes < 1:
        raise TraversalBudgetExhausted("max_nodes must be >= 1")
    started_at = time.monotonic()
    visited: set[str] = set()
    accepted: list[OpenAlexWork] = []
    skipped: list[str] = []
    frontier: deque[tuple[str, int]] = deque((work_id, 0) for work_id in seed_work_ids)
    run_id = graph_store.start_run(seed_work_ids, policy.to_json_object()) if graph_store else None

    while frontier:
        if len(visited) >= policy.max_nodes:
            break
        if time.monotonic() - started_at > policy.wall_clock_seconds:
            raise TraversalBudgetExhausted("OpenAlex traversal exceeded wall-clock budget")
        work_id, depth = frontier.popleft()
        if work_id in visited or depth > policy.max_depth:
            continue
        visited.add(work_id)
        try:
            work, loaded_from_cache = _load_work(work_id, client, graph_store)
        except OpenAlexPermanentError:
            # Auth/permission/config faults are systematic, not per-node: every
            # other node would fail the same way, so surface it loudly instead
            # of degrading into a quietly empty graph. (integrity boundary)
            raise
        except OpenAlexAPIError as exc:
            # A transient miss on one node (not-found, exhausted retries, network
            # blip) is recorded with context and counted rather than vanishing,
            # so a partial result is traceable to the nodes it dropped.
            skipped.append(work_id)
            logger.warning(
                "Skipping OpenAlex node %s at depth %d after transient failure: %s",
                work_id,
                depth,
                exc,
            )
            continue
        if graph_store is not None:
            graph_store.upsert_work(work)

        if policy.require_open_access and not work.is_open_access:
            continue
        accepted.append(work)

        if depth == policy.max_depth:
            continue
        next_edges = _next_work_edges(work, client, policy, graph_store, loaded_from_cache)
        for next_id, edge_kind in next_edges:
            if graph_store is not None:
                graph_store.add_edge(work.work_id, next_id, edge_kind, run_id)
            if next_id not in visited:
                frontier.append((next_id, depth + 1))

    if skipped:
        logger.warning(
            "OpenAlex traversal completed with %d skipped node(s): %s",
            len(skipped),
            ", ".join(skipped),
        )
    # Traversal returns works in deterministic BFS-visitation order; ranking policy
    # (multi-factor + MMR + graph-role) is a separate concern owned by `rank_works`,
    # so a richer ranker never silently perturbs the traversal contract. The graph
    # store still records the *ranked* order for postmortem inspection.
    accepted_works = tuple(accepted)
    if graph_store is not None and run_id is not None:
        graph_store.store_ranking(run_id, rank_works(accepted_works))
        graph_store.finish_run(run_id, visited_count=len(visited), accepted_count=len(accepted))
    return accepted_works


def rank_works(
    works: tuple[OpenAlexWork, ...],
    *,
    seed_query: str = "",
    weights: ScoringWeights | None = None,
) -> tuple[OpenAlexWork, ...]:
    """Rank works for promotion via the multi-factor + MMR + graph-role ranker.

    Thin adapter over ``ranking.order_works`` so callers that only need the ordered
    works (CLI ``rank`` subcommand, promotion selection) get the real spec §5.3
    ordering. For per-paper scores/roles/rationale use ``ranking.rank_papers``.
    """

    return order_works(works, seed_query=seed_query, weights=weights)


def mine_gap_candidates(
    works: tuple[OpenAlexWork, ...],
    *,
    seed_query: str,
    evidence_by_id: Mapping[str, ExtractedEvidence] | None = None,
    judge: GapJudge | None = None,
) -> tuple[GapCandidate, ...]:
    """Mine GapCandidate artifacts from the PROMOTED ranked papers (spec §4.4).

    ``works`` is the promoted-only subset (the contract: ``GapCandidate.source_
    papers`` are promoted Work IDs). Gap detection is real (``analysis.detect_gaps``)
    over the citation topology and per-paper evidence — when ``evidence_by_id`` is
    omitted, evidence is extracted deterministically from each work's title/abstract
    so the miner still reasons over real content. An optional budget-gated
    ``judge`` confirms/calibrates each finding via the shared LLM client.

    Returns one GapCandidate per *detected* gap (0–4), ordered by descending
    confidence. Raises ``GapMinerProducedNoCandidates`` only when there are no
    promoted papers at all (a precondition violation). A non-empty promoted set
    that yields no gap above the detection floor returns an EMPTY tuple — a
    non-fatal null run the gate routes on via ``len(...) == 0`` (it must not crash
    the orchestrator). This keeps "no input" an error and "no gap found" data.
    """

    if not works:
        raise GapMinerProducedNoCandidates("Gap mining requires at least one promoted paper")
    promoted_ids = tuple(work.work_id for work in works)
    promoted_set = set(promoted_ids)
    evidence = dict(evidence_by_id) if evidence_by_id is not None else _abstract_evidence(works)
    findings = detect_gaps(works, evidence, seed_query=seed_query, judge=judge)
    return tuple(
        _gap_candidate(
            _GAP_TYPE_BY_VALUE[finding.gap_type_value],
            finding.rationale,
            _promoted_sources(finding, promoted_ids, promoted_set),
            finding.confidence,
            seed_query,
            finding.source_domain,
            finding.target_domain,
        )
        for finding in findings
    )


_GAP_TYPE_BY_VALUE: Mapping[str, GapType] = {gap_type.value: gap_type for gap_type in GapType}


def _abstract_evidence(works: Sequence[OpenAlexWork]) -> dict[str, ExtractedEvidence]:
    """Deterministically extract evidence from each work's title/abstract.

    Used when the caller did not supply PaperStore-extracted evidence, so gap
    mining still operates over real per-paper content rather than nothing.
    """
    return {
        work.work_id: extract_evidence(
            work.work_id, title=work.title, abstract=work.abstract, text=work.abstract
        )
        for work in works
    }


def _promoted_sources(
    finding: GapFinding,
    promoted_ids: tuple[str, ...],
    promoted_set: set[str],
) -> tuple[str, ...]:
    """Intersect a finding's evidencing works with the promoted set (spec §4.4).

    A finding always evidences promoted works (the graph is built from them), but
    the intersection makes the promoted-only invariant explicit and robust; if a
    finding somehow referenced no promoted work, fall back to the full promoted set
    so the GapCandidate is never sourceless.
    """
    sources = tuple(work_id for work_id in finding.source_work_ids if work_id in promoted_set)
    return sources or promoted_ids


def _load_work(
    work_id: str,
    client: OpenAlexClientProtocol,
    graph_store: OpenAlexGraphStore | None,
) -> tuple[OpenAlexWork, bool]:
    if graph_store is not None:
        cached = graph_store.get_work(work_id)
        if cached is not None:
            return cached, True
    return client.get_work(work_id), False


def _next_work_edges(
    work: OpenAlexWork,
    client: OpenAlexClientProtocol,
    policy: TraversalPolicy,
    graph_store: OpenAlexGraphStore | None,
    loaded_from_cache: bool,
) -> tuple[tuple[str, str], ...]:
    backward_limit = policy.backward_branch_factor or policy.branch_factor
    forward_limit = policy.forward_branch_factor or policy.branch_factor
    backward = work.referenced_work_ids[:backward_limit]
    forward = (
        _forward_citations(work, client, policy, graph_store, loaded_from_cache, forward_limit)
        if policy.include_forward_citations
        else ()
    )
    related = work.related_work_ids[: policy.branch_factor]
    combined = (
        *((work_id, "backward") for work_id in backward),
        *((work_id, "forward") for work_id in forward),
        *((work_id, "related") for work_id in related),
    )
    deduped: dict[str, str] = {}
    for target_work_id, edge_kind in combined:
        deduped.setdefault(target_work_id, edge_kind)
    return tuple(deduped.items())[: policy.branch_factor]


def _forward_citations(
    work: OpenAlexWork,
    client: OpenAlexClientProtocol,
    policy: TraversalPolicy,
    graph_store: OpenAlexGraphStore | None,
    loaded_from_cache: bool,
    limit: int,
) -> tuple[str, ...]:
    cached_forward = (
        graph_store.edge_targets(work.work_id, "forward") if graph_store is not None else ()
    )
    if cached_forward:
        return cached_forward[:limit]
    if loaded_from_cache:
        return ()
    return client.get_forward_citations(
        work.work_id,
        limit=limit,
        max_pages=policy.max_pages,
    )


def _gap_candidate(
    gap_type: GapType,
    rationale: str,
    source_papers: tuple[str, ...],
    confidence: float,
    seed_query: str,
    source_domain: str | None,
    target_domain: str | None,
) -> GapCandidate:
    # source_domain/target_domain pass through from the finding; the analysis layer
    # keeps them None (it owns no domain labels), so the cross-domain pair is resolved
    # later at the G1 spec-minting seam. At None they are hash-transparent additive
    # defaults — a same-domain gap hashes exactly as it did before these fields existed.
    candidate = GapCandidate(
        artifact_type="GapCandidate",
        created_at=datetime.now(),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(),
        gap_type=gap_type,
        rationale=rationale,
        source_papers=source_papers,
        confidence=confidence,
        seed_query=seed_query,
        source_domain=source_domain,
        target_domain=target_domain,
    )
    return candidate.model_copy(update={"provenance_hash": candidate.compute_hash()})
