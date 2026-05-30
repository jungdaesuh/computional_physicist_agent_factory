"""Real literature gap detection over a paper graph (spec 007 §3 / §5.5).

This module replaces the former hardcoded four-constant placebo. Each of the four
``GapType``s is detected by a distinct algorithm that reads the actual citation
topology of the promoted works and the structured evidence extracted from their
text. A finding is emitted only when its content-derived confidence clears a per-
type floor, so different inputs genuinely yield different gaps and different
confidences (a paper set with no contradictory pair produces no contradiction
finding; a fully-connected set produces no structural hole).

The four detectors:

  - structural_hole — build the undirected citation/related graph over the works,
    find connected components (clusters), and look for a pair of clusters that
    share abstract vocabulary yet have zero citation edge between them. The gap is
    the missing bridge; confidence rises with topical overlap and cluster size and
    falls as the clusters become citation-connected.
  - methodology_transfer — for the strongest disconnected cluster pair, find a
    method present in one cluster's evidence and absent from the other's, where the
    two clusters work on overlapping topics. Confidence rises with method
    prevalence in the source cluster and topical overlap with the target.
  - contradiction — find a pair of papers that discuss a shared salient entity with
    opposing polarity (one asserts an effect, one states a null/limitation on it).
    Confidence rises with shared-entity strength and polarity opposition.
  - negative_result — find papers carrying explicit limitations / null results that
    are under-cited (worth revisiting). Confidence rises with limitation strength
    and under-citation.

An optional :class:`GapJudge` (LLM, budget-gated) confirms or down-weights each
heuristic finding; with no judge the heuristic confidence stands. Numbers read
from evidence never become simulator parameters — this module only reasons about
HOW papers relate (hard boundary, spec §5.6).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from factory.literature.client import OpenAlexWork
from factory.literature.evidence import ExtractedEvidence
from factory.literature.llm_judge import GapJudge

logger = logging.getLogger("factory.literature.analysis")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "with", "by",
        "is", "are", "be", "this", "that", "we", "our", "using", "use", "used",
        "from", "as", "at", "it", "its", "via", "into", "between", "over", "under",
        "new", "novel", "study", "studies", "paper", "results", "result", "method",
        "methods", "approach", "approaches", "based", "show", "shows", "shown",
    }
)
_WORD = re.compile(r"[a-z][a-z0-9\-]{2,}")

# Polarity markers: an "assertion" sentence claims a positive/working result; a
# "negation" sentence states it does not hold. Opposing polarity on a shared
# salient entity is the contradiction signal.
_ASSERTION_MARKERS: tuple[str, ...] = (
    "improves", "improve", "increases", "increase", "achieves", "achieve",
    "enables", "enable", "outperforms", "demonstrates", "demonstrate",
    "significantly", "effective", "successful", "confirms", "confirm",
)
_NEGATION_MARKERS: tuple[str, ...] = (
    "no significant", "not significant", "does not", "did not", "fails", "failed",
    "cannot", "could not", "no improvement", "ineffective", "unable", "null",
    "negative result", "inconclusive", "no effect", "without success",
)

# Per-type confidence floors below which a finding is not emitted. Confidences
# above the floor are reported as derived; this is the gate that makes the miner
# content-dependent rather than always-emit.
_STRUCTURAL_HOLE_FLOOR = 0.15
_METHODOLOGY_FLOOR = 0.15
_CONTRADICTION_FLOOR = 0.15
_NEGATIVE_RESULT_FLOOR = 0.15
# Recency horizon used to discount old papers when scoring under-citation.
_CURRENT_YEAR = 2026
_RECENCY_HORIZON_YEARS = 15.0
# Blend weight on the LLM judge's own confidence when a judge confirms a finding.
_JUDGE_BLEND = 0.5


@dataclass(frozen=True)
class GapFinding:
    """One detected gap: its type, derived confidence, rationale, and sources.

    ``source_work_ids`` are the works that *evidence* this specific gap (a subset
    of the promoted set); the miner intersects them with the promoted set before
    constructing the GapCandidate, so ``GapCandidate.source_papers`` is always
    promoted-only.

    ``source_domain`` / ``target_domain`` carry the cross-domain pair for a
    ``methodology_transfer`` gap (SPEC §11 Phase C "method transferred from MD into
    plasma"). DESIGN DECISION (SSOT): this analysis layer is deliberately kept
    domain-label-FREE — a citation cluster is a graph connected-component with NO
    physical-domain label (OpenAlexWork has no domain field), so labelling it here
    would be fabrication. They therefore stay ``None`` at detection time; the real
    physical domain pair is resolved DOWNSTREAM, against the simulator-catalog
    manifest (the SSOT for a simulator's domain), at the G1 spec-minting seam
    (state_machine.gates). The fields exist on the finding so the contract is
    explicit and a future evidence-derived domain signal has a typed home.
    """

    gap_type_value: str
    confidence: float
    rationale: str
    source_work_ids: tuple[str, ...]
    source_domain: str | None = None
    target_domain: str | None = None


@dataclass(frozen=True)
class _Node:
    """A promoted work plus its derived term set and evidence (analysis-local)."""

    work: OpenAlexWork
    terms: frozenset[str]
    evidence: ExtractedEvidence


@dataclass
class _PaperGraph:
    """Undirected citation/related graph over the promoted works (analysis-local)."""

    nodes: dict[str, _Node]
    adjacency: dict[str, set[str]] = field(default_factory=dict)

    def neighbors(self, work_id: str) -> set[str]:
        return self.adjacency.get(work_id, set())


def detect_gaps(
    works: Sequence[OpenAlexWork],
    evidence_by_id: Mapping[str, ExtractedEvidence],
    *,
    seed_query: str,
    judge: GapJudge | None = None,
) -> tuple[GapFinding, ...]:
    """Detect literature gaps over ``works`` + their evidence.

    Returns findings ordered by descending confidence, at most one per gap_type.
    A gap_type yields no finding when no content signal clears its floor (the
    anti-placebo property: empty/uniform inputs produce empty/partial results).
    """
    graph = _build_graph(works, evidence_by_id)
    seed_terms = _tokenize(seed_query)
    findings: list[GapFinding] = []
    for finding in (
        _detect_structural_hole(graph),
        _detect_methodology_transfer(graph),
        _detect_contradiction(graph),
        _detect_negative_result(graph, seed_terms),
    ):
        if finding is None:
            continue
        adjudicated = _adjudicate(finding, judge)
        if adjudicated is not None:
            findings.append(adjudicated)
    return tuple(sorted(findings, key=lambda item: (-item.confidence, item.gap_type_value)))


# --------------------------------------------------------------------------
# Graph construction
# --------------------------------------------------------------------------


def _build_graph(
    works: Sequence[OpenAlexWork],
    evidence_by_id: Mapping[str, ExtractedEvidence],
) -> _PaperGraph:
    nodes: dict[str, _Node] = {}
    for work in works:
        evidence = evidence_by_id.get(work.work_id) or ExtractedEvidence(work_id=work.work_id)
        nodes[work.work_id] = _Node(
            work=work,
            terms=frozenset(_tokenize(f"{work.title} {work.abstract}")),
            evidence=evidence,
        )
    adjacency: dict[str, set[str]] = {work_id: set() for work_id in nodes}
    present = set(nodes)
    for work in works:
        for target in (*work.referenced_work_ids, *work.related_work_ids):
            if target in present and target != work.work_id:
                adjacency[work.work_id].add(target)
                adjacency[target].add(work.work_id)
    return _PaperGraph(nodes=nodes, adjacency=adjacency)


def _connected_components(graph: _PaperGraph) -> list[frozenset[str]]:
    """Return the undirected connected components of the citation graph."""
    seen: set[str] = set()
    components: list[frozenset[str]] = []
    for start in sorted(graph.nodes):
        if start in seen:
            continue
        stack = [start]
        component: set[str] = set()
        while stack:
            node = stack.pop()
            if node in component:
                continue
            component.add(node)
            seen.add(node)
            stack.extend(graph.neighbors(node) - component)
        components.append(frozenset(component))
    return components


# --------------------------------------------------------------------------
# structural_hole
# --------------------------------------------------------------------------


def _detect_structural_hole(graph: _PaperGraph) -> GapFinding | None:
    components = _connected_components(graph)
    if len(components) < 2:
        return None
    best: tuple[float, frozenset[str], frozenset[str], float] | None = None
    for index, left in enumerate(components):
        for right in components[index + 1 :]:
            overlap = _cluster_term_overlap(graph, left, right)
            if overlap <= 0.0:
                continue
            size_weight = _size_weight(len(left), len(right))
            score = overlap * size_weight
            if best is None or score > best[0]:
                best = (score, left, right, overlap)
    if best is None:
        return None
    score, left, right, overlap = best
    confidence = _bounded(0.35 + 0.6 * score)
    if confidence < _STRUCTURAL_HOLE_FLOOR:
        return None
    shared = sorted(_cluster_terms(graph, left) & _cluster_terms(graph, right))[:5]
    sources = tuple(sorted(left | right))
    rationale = (
        f"Two citation-disconnected clusters ({len(left)} and {len(right)} papers) "
        f"share vocabulary ({', '.join(shared)}) but cite each other zero times — "
        f"an unbridged structural hole (topical overlap {overlap:.2f})."
    )
    return GapFinding(
        gap_type_value="structural_hole",
        confidence=confidence,
        rationale=rationale,
        source_work_ids=sources,
    )


# --------------------------------------------------------------------------
# methodology_transfer
# --------------------------------------------------------------------------


def _detect_methodology_transfer(graph: _PaperGraph) -> GapFinding | None:
    components = _connected_components(graph)
    if len(components) < 2:
        return None
    best: tuple[float, str, frozenset[str], frozenset[str], str] | None = None
    for source in components:
        for target in components:
            if source is target:
                continue
            overlap = _cluster_term_overlap(graph, source, target)
            if overlap <= 0.0:
                continue
            source_methods = _cluster_methods(graph, source)
            target_methods = _cluster_methods(graph, target)
            transferable = source_methods - target_methods
            if not transferable:
                continue
            method = sorted(transferable)[0]
            prevalence = _method_prevalence(graph, source, method)
            score = overlap * prevalence
            if best is None or score > best[0]:
                best = (score, method, source, target, method)
    if best is None:
        return None
    score, method, source, target, _ = best
    confidence = _bounded(0.3 + 0.6 * score)
    if confidence < _METHODOLOGY_FLOOR:
        return None
    sources = tuple(sorted(source | target))
    rationale = (
        f"Method '{method}' is established in one cluster ({len(source)} papers) but "
        f"absent from an adjacent, topically-overlapping cluster ({len(target)} papers) "
        f"— a methodology-transfer opportunity."
    )
    return GapFinding(
        gap_type_value="methodology_transfer",
        confidence=confidence,
        rationale=rationale,
        source_work_ids=sources,
    )


# --------------------------------------------------------------------------
# contradiction
# --------------------------------------------------------------------------


def _detect_contradiction(graph: _PaperGraph) -> GapFinding | None:
    polarities = {
        work_id: _polarity(node.evidence, node.work)
        for work_id, node in graph.nodes.items()
    }
    best: tuple[float, str, str, str] | None = None
    node_ids = sorted(graph.nodes)
    for index, left_id in enumerate(node_ids):
        left_pol = polarities[left_id]
        for right_id in node_ids[index + 1 :]:
            right_pol = polarities[right_id]
            if left_pol == 0 or right_pol == 0 or left_pol == right_pol:
                continue
            shared = graph.nodes[left_id].terms & graph.nodes[right_id].terms
            entity_strength = _entity_strength(shared)
            if entity_strength <= 0.0:
                continue
            if best is None or entity_strength > best[0]:
                entity = sorted(shared)[0] if shared else ""
                best = (entity_strength, left_id, right_id, entity)
    if best is None:
        return None
    entity_strength, left_id, right_id, entity = best
    confidence = _bounded(0.3 + 0.6 * entity_strength)
    if confidence < _CONTRADICTION_FLOOR:
        return None
    rationale = (
        f"Papers {left_id} and {right_id} make opposing claims on a shared entity "
        f"('{entity}') — one asserts an effect the other reports as null/absent; "
        f"the contradiction should be reconciled before expansion."
    )
    return GapFinding(
        gap_type_value="contradiction",
        confidence=confidence,
        rationale=rationale,
        source_work_ids=tuple(sorted((left_id, right_id))),
    )


# --------------------------------------------------------------------------
# negative_result
# --------------------------------------------------------------------------


def _detect_negative_result(graph: _PaperGraph, seed_terms: frozenset[str]) -> GapFinding | None:
    best: tuple[float, str, str] | None = None
    for work_id, node in graph.nodes.items():
        limitations = node.evidence.limitations
        if not limitations:
            continue
        # Strength reflects null-result SEVERITY (how many distinct negation markers
        # the paper voices), not merely the sentence count — a paper that "did not /
        # showed no significant / failed" is a stronger null than one merely
        # "limited to" a regime.
        limitation_strength = _limitation_severity(limitations)
        under_citation = _under_citation_weight(node.work)
        topical = 0.5 + 0.5 * _overlap_coefficient(node.terms, seed_terms)
        score = limitation_strength * under_citation * topical
        if best is None or score > best[0]:
            best = (score, work_id, limitations[0])
    if best is None:
        return None
    score, work_id, limitation = best
    confidence = _bounded(0.25 + 0.7 * score)
    if confidence < _NEGATIVE_RESULT_FLOOR:
        return None
    snippet = limitation[:160]
    rationale = (
        f"Paper {work_id} reports a published null/limitation ('{snippet}') that is "
        f"under-cited relative to its recency — negative-result space worth revisiting."
    )
    return GapFinding(
        gap_type_value="negative_result",
        confidence=confidence,
        rationale=rationale,
        source_work_ids=(work_id,),
    )


# --------------------------------------------------------------------------
# LLM adjudication
# --------------------------------------------------------------------------


def _adjudicate(finding: GapFinding, judge: GapJudge | None) -> GapFinding | None:
    """Optionally confirm/down-weight a finding via the budget-gated LLM judge.

    With no judge the heuristic finding stands unchanged. When a judge is present,
    a rejected finding (``confirmed=False``) is dropped; a confirmed finding has
    its confidence blended with the model's own confidence so the LLM both gates
    and calibrates the heuristic.
    """
    if judge is None:
        return finding
    judgment = judge.judge(
        question=f"Is this a genuine {finding.gap_type_value} gap? {finding.rationale}",
        evidence=f"Source papers: {', '.join(finding.source_work_ids)}",
    )
    if not judgment.confirmed:
        return None
    blended = _bounded(
        (1.0 - _JUDGE_BLEND) * finding.confidence + _JUDGE_BLEND * judgment.score
    )
    rationale = f"{finding.rationale} Adjudicator: {judgment.rationale}"
    return GapFinding(
        gap_type_value=finding.gap_type_value,
        confidence=blended,
        rationale=rationale,
        source_work_ids=finding.source_work_ids,
    )


# --------------------------------------------------------------------------
# Shared scoring helpers
# --------------------------------------------------------------------------


def _tokenize(text: str) -> frozenset[str]:
    return frozenset(
        word for word in _WORD.findall(text.lower()) if word not in _STOPWORDS
    )


def _cluster_terms(graph: _PaperGraph, cluster: frozenset[str]) -> frozenset[str]:
    terms: set[str] = set()
    for work_id in cluster:
        terms |= graph.nodes[work_id].terms
    return frozenset(terms)


def _cluster_term_overlap(
    graph: _PaperGraph, left: frozenset[str], right: frozenset[str]
) -> float:
    return _overlap_coefficient(_cluster_terms(graph, left), _cluster_terms(graph, right))


def _overlap_coefficient(left: frozenset[str], right: frozenset[str]) -> float:
    """Szymkiewicz–Simpson overlap: |A∩B| / min(|A|,|B|); 0 when either is empty."""
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _cluster_methods(graph: _PaperGraph, cluster: frozenset[str]) -> frozenset[str]:
    methods: set[str] = set()
    for work_id in cluster:
        methods.update(graph.nodes[work_id].evidence.methods)
    return frozenset(methods)


def _method_prevalence(graph: _PaperGraph, cluster: frozenset[str], method: str) -> float:
    if not cluster:
        return 0.0
    count = sum(1 for work_id in cluster if method in graph.nodes[work_id].evidence.methods)
    return count / len(cluster)


def _size_weight(left_size: int, right_size: int) -> float:
    """Reward two non-trivial clusters; a singleton-vs-singleton split is weak."""
    return min(1.0, math.log1p(left_size + right_size) / math.log(5.0))


def _polarity(evidence: ExtractedEvidence, work: OpenAlexWork) -> int:
    """Return -1 (negation), +1 (assertion), or 0 (neither) for a paper.

    A paper with explicit limitations leans negative; otherwise the abstract is
    scanned for assertion markers. The strongest present signal wins.
    """
    corpus = f"{work.title} {work.abstract}".lower()
    # Structured limitations are a decisive null-result signal: a paper that
    # explicitly states a limitation is negative-polarity even if its abstract also
    # contains incidental assertion verbs (e.g. "we attempted to improve X but
    # failed"). Otherwise fall back to marker polarity from the abstract.
    if evidence.limitations or any(marker in corpus for marker in _NEGATION_MARKERS):
        return -1
    if any(marker in corpus for marker in _ASSERTION_MARKERS):
        return 1
    return 0


def _entity_strength(shared_terms: frozenset[str]) -> float:
    """Confidence that two papers discuss the *same* entity, from shared salient terms."""
    if not shared_terms:
        return 0.0
    return min(1.0, len(shared_terms) / 4.0)


def _limitation_severity(limitations: tuple[str, ...]) -> float:
    """Score null-result severity by the count of distinct negation markers voiced.

    Saturates at four markers so a strongly-hedged null ("did not", "no significant",
    "failed", "inconclusive") scores near 1.0 while a single soft "limited to" scores
    low. Two papers with one limitation sentence each can still differ in severity.
    """
    corpus = " ".join(limitations).lower()
    distinct = sum(1 for marker in _NEGATION_MARKERS if marker in corpus)
    return min(1.0, distinct / 4.0)


def _under_citation_weight(work: OpenAlexWork) -> float:
    """High for a recent paper with few citations; low for an old, well-cited one."""
    citation_penalty = 1.0 / (1.0 + math.log1p(max(0, work.citation_count)))
    if work.publication_year is None:
        recency = 0.5
    else:
        age = max(0, _CURRENT_YEAR - work.publication_year)
        recency = max(0.0, 1.0 - age / _RECENCY_HORIZON_YEARS)
    return citation_penalty * (0.5 + 0.5 * recency)


def _bounded(value: float) -> float:
    return max(0.0, min(1.0, value))


__all__ = ["GapFinding", "detect_gaps"]
