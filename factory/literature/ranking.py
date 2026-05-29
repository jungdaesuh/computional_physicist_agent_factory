"""Multi-factor, graph-role-aware paper ranking with MMR diversity (spec 007 §5.3).

Replaces the former degenerate 4-key sort. A paper's base relevance score is a
weighted blend of:

  - relevance   — overlap of the paper's title/abstract terms with the seed query,
  - citation    — log-scaled citation count (impact),
  - recency     — linear decay from a recency horizon,
  - oa_pdf      — open-access PDF availability (downstream extractability),
  - graph_role  — its structural role in the local citation graph
                   (bridge > seminal > extension > leaf),

each contributed by a typed :class:`ScoringWeights`. The final ordering is built
by Maximal Marginal Relevance (MMR): greedily pick the highest-scoring paper, then
penalise candidates by their term-similarity to the already-picked set, trading
off relevance against diversity by ``diversity_lambda``. Every ranked paper
carries a human-readable rationale naming the factors that placed it.

Graph roles are derived from the local subgraph topology only — no external metric
source (spec §5.3):

  - bridge    — connects two otherwise weakly-connected neighbourhoods,
  - seminal   — highly cited and referenced by many in-set works (a hub sink),
  - extension — cites in-set works but is not itself widely cited (builds on them),
  - leaf      — peripheral: few in-set edges either way.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from factory.literature.client import OpenAlexWork

logger = logging.getLogger("factory.literature.ranking")

_WORD = re.compile(r"[a-z][a-z0-9\-]{2,}")
_STOPWORDS: frozenset[str] = frozenset(
    {"the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "with", "by", "is", "are"}
)
_CURRENT_YEAR = 2026
_RECENCY_HORIZON_YEARS = 15.0
# Citation count mapped through log1p then normalised by this saturation point so a
# 10k-citation classic and a 30k-citation classic both score near 1.0.
_CITATION_SATURATION = math.log1p(5000.0)


class GraphRole(StrEnum):
    """Structural role of a paper in the local citation subgraph (spec §5.3)."""

    BRIDGE = "bridge"
    SEMINAL = "seminal"
    EXTENSION = "extension"
    LEAF = "leaf"


# Role multiplier applied to the graph-role factor; a bridge is the most valuable
# (it links disconnected literature), a leaf the least.
_ROLE_WEIGHT: Mapping[GraphRole, float] = {
    GraphRole.BRIDGE: 1.0,
    GraphRole.SEMINAL: 0.85,
    GraphRole.EXTENSION: 0.6,
    GraphRole.LEAF: 0.3,
}


@dataclass(frozen=True)
class ScoringWeights:
    """Relative weights for the multi-factor ranker (loaded from policy YAML)."""

    relevance_weight: float = 0.45
    citation_weight: float = 0.20
    recency_weight: float = 0.15
    oa_pdf_weight: float = 0.10
    bridge_weight: float = 0.10
    diversity_lambda: float = 0.5


@dataclass(frozen=True)
class RankedPaper:
    """A ranked work with its blended score, graph role, and rationale (spec §3)."""

    work_id: str
    score: float
    role: GraphRole
    rationale: str


def rank_papers(
    works: Sequence[OpenAlexWork],
    *,
    seed_query: str = "",
    weights: ScoringWeights | None = None,
) -> tuple[RankedPaper, ...]:
    """Rank ``works`` by multi-factor score with MMR diversity re-ordering."""
    resolved = weights or ScoringWeights()
    if not works:
        return ()
    roles = _graph_roles(works)
    seed_terms = _tokenize(seed_query)
    terms_by_id = {work.work_id: _tokenize(f"{work.title} {work.abstract}") for work in works}
    base = {
        work.work_id: _base_score(
            work, seed_terms, terms_by_id[work.work_id], roles[work.work_id], resolved
        )
        for work in works
    }
    ordered = _mmr_order(works, base, terms_by_id, resolved.diversity_lambda)
    return tuple(
        RankedPaper(
            work_id=work.work_id,
            score=base[work.work_id],
            role=roles[work.work_id],
            rationale=_rationale(work, seed_terms, terms_by_id[work.work_id], roles[work.work_id]),
        )
        for work in ordered
    )


def order_works(
    works: Sequence[OpenAlexWork],
    *,
    seed_query: str = "",
    weights: ScoringWeights | None = None,
) -> tuple[OpenAlexWork, ...]:
    """Return ``works`` reordered by :func:`rank_papers` (works in, works out)."""
    by_id = {work.work_id: work for work in works}
    ordered = rank_papers(works, seed_query=seed_query, weights=weights)
    return tuple(by_id[ranked.work_id] for ranked in ordered)


# --------------------------------------------------------------------------
# Scoring factors
# --------------------------------------------------------------------------


def _base_score(
    work: OpenAlexWork,
    seed_terms: frozenset[str],
    work_terms: frozenset[str],
    role: GraphRole,
    weights: ScoringWeights,
) -> float:
    relevance = _overlap_coefficient(work_terms, seed_terms) if seed_terms else 0.5
    citation = min(1.0, math.log1p(max(0, work.citation_count)) / _CITATION_SATURATION)
    recency = _recency(work)
    oa_pdf = 1.0 if (work.is_open_access and work.pdf_url is not None) else (
        0.5 if work.is_open_access else 0.0
    )
    role_factor = _ROLE_WEIGHT[role]
    return (
        weights.relevance_weight * relevance
        + weights.citation_weight * citation
        + weights.recency_weight * recency
        + weights.oa_pdf_weight * oa_pdf
        + weights.bridge_weight * role_factor
    )


def _recency(work: OpenAlexWork) -> float:
    if work.publication_year is None:
        return 0.5
    age = max(0, _CURRENT_YEAR - work.publication_year)
    return max(0.0, 1.0 - age / _RECENCY_HORIZON_YEARS)


# --------------------------------------------------------------------------
# Graph-role tagging (local subgraph topology only)
# --------------------------------------------------------------------------


def _graph_roles(works: Sequence[OpenAlexWork]) -> dict[str, GraphRole]:
    present = {work.work_id for work in works}
    out_targets: dict[str, set[str]] = {}
    in_degree: dict[str, int] = {work.work_id: 0 for work in works}
    adjacency: dict[str, set[str]] = {work.work_id: set() for work in works}
    for work in works:
        targets = {
            target
            for target in (*work.referenced_work_ids, *work.related_work_ids)
            if target in present and target != work.work_id
        }
        out_targets[work.work_id] = targets
        for target in targets:
            in_degree[target] += 1
            adjacency[work.work_id].add(target)
            adjacency[target].add(work.work_id)
    return {
        work.work_id: _classify_role(
            work,
            in_degree[work.work_id],
            out_targets[work.work_id],
            adjacency,
        )
        for work in works
    }


def _classify_role(
    work: OpenAlexWork,
    in_degree: int,
    out_targets: set[str],
    adjacency: Mapping[str, set[str]],
) -> GraphRole:
    """Assign a structural role from in/out degree and outgoing-neighbour connectivity.

    Precedence (most-specific first):

      - bridge    — actively links two areas by referencing ≥2 in-set works that are
                    themselves unconnected (it is their only common citer).
      - seminal   — referenced by ≥2 in-set works (a hub others build on), or a
                    highly-cited single-referenced ancestor.
      - extension — references an in-set work but is not itself a hub/bridge.
      - leaf      — peripheral: no in-set edges.
    """
    if _bridges_outgoing(out_targets, adjacency):
        return GraphRole.BRIDGE
    if in_degree >= 2 or (in_degree >= 1 and work.citation_count >= 100):
        return GraphRole.SEMINAL
    if out_targets:
        return GraphRole.EXTENSION
    return GraphRole.LEAF


def _bridges_outgoing(out_targets: set[str], adjacency: Mapping[str, set[str]]) -> bool:
    """True iff this work references ≥2 in-set works that are mutually unconnected.

    Such a work is the common link between two otherwise-disconnected areas — a
    genuine cross-area bridge — as opposed to a hub merely *referenced by* many
    works (that is seminal, decided after this check returns False).
    """
    if len(out_targets) < 2:
        return False
    members = sorted(out_targets)
    for index, left in enumerate(members):
        for right in members[index + 1 :]:
            if right not in adjacency.get(left, set()):
                return True
    return False


# --------------------------------------------------------------------------
# MMR diversity ordering
# --------------------------------------------------------------------------


def _mmr_order(
    works: Sequence[OpenAlexWork],
    base: Mapping[str, float],
    terms_by_id: Mapping[str, frozenset[str]],
    diversity_lambda: float,
) -> list[OpenAlexWork]:
    """Greedy Maximal Marginal Relevance ordering (Carbonell & Goldstein 1998).

    Each step picks the candidate maximising
    ``λ·base − (1−λ)·max_sim_to_selected``; ties break on score then work_id for
    determinism.
    """
    remaining = list(works)
    selected: list[OpenAlexWork] = []
    selected_terms: list[frozenset[str]] = []
    lam = max(0.0, min(1.0, diversity_lambda))
    while remaining:
        best_index = 0
        best_value = -math.inf
        for index, candidate in enumerate(remaining):
            similarity = max(
                (
                    _overlap_coefficient(terms_by_id[candidate.work_id], picked)
                    for picked in selected_terms
                ),
                default=0.0,
            )
            mmr = lam * base[candidate.work_id] - (1.0 - lam) * similarity
            key = (mmr, base[candidate.work_id], _neg_id(candidate.work_id))
            incumbent = remaining[best_index]
            best_key = (best_value, base[incumbent.work_id], _neg_id(incumbent.work_id))
            if key > best_key:
                best_value = mmr
                best_index = index
        chosen = remaining.pop(best_index)
        selected.append(chosen)
        selected_terms.append(terms_by_id[chosen.work_id])
    return selected


def _neg_id(work_id: str) -> tuple[int, ...]:
    """Negated codepoint key so lexicographically-smaller IDs win MMR ties."""
    return tuple(-ord(char) for char in work_id)


# --------------------------------------------------------------------------
# Rationale + shared helpers
# --------------------------------------------------------------------------


def _rationale(
    work: OpenAlexWork,
    seed_terms: frozenset[str],
    work_terms: frozenset[str],
    role: GraphRole,
) -> str:
    shared = sorted(work_terms & seed_terms)[:4] if seed_terms else []
    relevance_note = (
        f"matches seed terms ({', '.join(shared)})" if shared else "no direct seed-term overlap"
    )
    oa_note = "OA PDF available" if (work.is_open_access and work.pdf_url) else (
        "open access" if work.is_open_access else "closed access"
    )
    year = work.publication_year if work.publication_year is not None else "n/a"
    return (
        f"role={role.value}; {relevance_note}; {work.citation_count} citations; "
        f"year={year}; {oa_note}"
    )


def _tokenize(text: str) -> frozenset[str]:
    return frozenset(word for word in _WORD.findall(text.lower()) if word not in _STOPWORDS)


def _overlap_coefficient(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


__all__ = ["GraphRole", "RankedPaper", "ScoringWeights", "order_works", "rank_papers"]
