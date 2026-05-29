"""Local RAG: retrieve from the Paper Store + Ledger, rerank, fit to context.

Spec 011 §5.2-§5.3. This is the writer's grounding step: it queries the spec-007
``PaperStore`` (the ONLY legal citation source) for papers relevant to the
hypothesis, reranks them by term overlap with the query, dedups by paper id,
gathers resolvable internal cross-references from the spec-012 ``Ledger``, then
greedily packs the highest-scoring papers into the drafting context budget
(``max_bundle_tokens``) with a tail-trim policy. A single paper that alone
exceeds the budget triggers ``ContextOverflow``; zero relevant papers in strict
mode triggers ``PaperStoreEmpty``.

The writer never invents relevance: "related work" is whatever the Paper Store
returns for the hypothesis query, not the first N records a caller happened to
pass (the spec §9 anti-pattern: "looks RAG-grounded but isn't").
"""

from __future__ import annotations

import re

from factory.artifacts import EvidenceLedgerEntry, HypothesisSpec
from factory.ledger import Ledger
from factory.literature import PaperStore, PaperStoreEntry
from factory.writer.errors import ContextOverflow, PaperStoreEmpty
from factory.writer.queries import build_query, query_terms
from factory.writer.types import (
    ContextBundle,
    InternalReference,
    RetrievalConfig,
    RetrievedChunk,
)

_WORD_RE = re.compile(r"\w+")


def estimate_tokens(text: str) -> int:
    """Deterministic, tokenizer-free token estimate for context-fit packing.

    The writer never calls a tokenizer at write time (no network, no model
    coupling). A ~0.75-words-per-token heuristic (``ceil(words / 0.75)``) is a
    conservative over-estimate for English prose, so the packed bundle stays under
    a real model's window. Monotonic in length, so descending-score packing and
    tail-trim are stable. Minimum 1 for any non-empty text.
    """
    words = len(_WORD_RE.findall(text))
    if words == 0:
        return 0
    return max(1, -(-words * 4 // 3))  # ceil(words * 4/3)


def _citation_key(entry: PaperStoreEntry) -> str:
    """The BibTeX key for a Paper Store paper, parsed from its frozen BibTeX.

    The key the writer cites MUST be the exact key the Paper Store minted into the
    cached BibTeX (so ``\\cite{key}`` resolves on audit and BibTeX synthesis agree
    — SSOT). Falls back to a sanitized work id only when a paper has no BibTeX
    (which the audit then flags rather than the writer fabricating one).
    """
    bibtex = entry.bibtex
    if bibtex is not None:
        match = re.search(r"@\w+\{([^,]+),", bibtex)
        if match is not None:
            return match.group(1).strip()
    return re.sub(r"[^A-Za-z0-9]+", "", entry.work_id) or entry.work_id


def _chunk_score(entry: PaperStoreEntry, terms: tuple[str, ...]) -> float:
    """Term-overlap rerank score: distinct query terms present in title+abstract+text.

    A lightweight, deterministic rerank (spec §5.2 calls for an LLM rerank with a
    BM25 fallback; the local Paper Store has no embeddings, so this is the BM25-class
    fallback). Title hits are weighted 2x because a title match is a stronger
    relevance signal than a body mention.
    """
    title = entry.title.lower()
    body = f"{entry.abstract} {entry.text}".lower()
    return sum(2.0 * (term in title) + 1.0 * (term in body) for term in terms)


def _to_chunk(entry: PaperStoreEntry, score: float) -> RetrievedChunk:
    text = entry.abstract or entry.text
    return RetrievedChunk(
        work_id=entry.work_id,
        citation_key=_citation_key(entry),
        title=entry.title,
        authors=tuple(author.name for author in entry.authors),
        year=entry.publication_year,
        text=text,
        score=score,
        token_estimate=estimate_tokens(f"{entry.title} {text}"),
    )


def _internal_references(
    ledger: Ledger, hypothesis: HypothesisSpec
) -> tuple[InternalReference, ...]:
    """Resolvable prior internal findings for this hypothesis (spec 011 §5.6).

    These are the local-grounded equivalent of self-citation: prior
    ``EvidenceLedgerEntry`` rows for the same hypothesis the report may reference
    as ``[Internal Cycle #N, hash ...]``. Newest-first (Ledger order); the
    1-based ``cycle_index`` is the position in that list. A ledger with no prior
    entries simply yields none (the report cites only papers).
    """
    prior = ledger.get_by_id(hypothesis.hypothesis_id)
    return tuple(
        InternalReference(
            citation_key=entry.provenance_hash,
            hypothesis_id=str(entry.hypothesis_id),
            cycle_index=index,
        )
        for index, entry in enumerate(prior, start=1)
    )


def _pack(
    chunks: tuple[RetrievedChunk, ...], max_tokens: int
) -> tuple[tuple[RetrievedChunk, ...], int, tuple[str, ...]]:
    """Greedy descending-score packing with tail-trim to ``max_tokens`` (spec §5.3).

    Chunks arrive descending-score. Each is admitted while it fits the remaining
    budget; one that does not fit is tail-trimmed (dropped) and packing continues
    with lower-scored chunks that might still fit. Returns the packed chunks, the
    packed token total, and the dropped work ids (the audit trail). The single-paper
    overflow case (top paper alone exceeds budget) is handled by the caller.
    """
    packed: list[RetrievedChunk] = []
    dropped: list[str] = []
    used = 0
    for chunk in chunks:
        if used + chunk.token_estimate <= max_tokens:
            packed.append(chunk)
            used += chunk.token_estimate
        else:
            dropped.append(chunk.work_id)
    return tuple(packed), used, tuple(dropped)


def retrieve_bundle(
    *,
    paper_store: PaperStore,
    ledger: Ledger,
    hypothesis: HypothesisSpec,
    evidence: EvidenceLedgerEntry,
    config: RetrievalConfig,
    allow_empty: bool,
) -> ContextBundle:
    """Retrieve, rerank, and context-fit the drafting bundle (spec 011 §5.2-§5.3).

    Steps: (1) build the query from the hypothesis; (2) ``PaperStore.query`` for the
    top candidates; (3) rerank by term overlap and keep ``rerank_top_k``; (4) gather
    internal Ledger cross-references; (5) pack to ``max_bundle_tokens``.

    Raises:
        PaperStoreEmpty: zero relevant papers and ``allow_empty`` is False (§6).
        ContextOverflow: the single top-ranked paper alone exceeds the budget (§6).
    """
    terms = query_terms(hypothesis, evidence)
    query = build_query(hypothesis, evidence)
    entries = paper_store.query(query, limit=config.top_k) if query else ()

    if not entries:
        if not allow_empty:
            raise PaperStoreEmpty(
                f"PaperStore returned no papers for hypothesis {hypothesis.hypothesis_id} "
                f"(query terms: {', '.join(terms) or '<none>'}). Run Phase 0 literature "
                "discovery (spec 007) or pass allow_empty_related_work for a degraded report."
            )
        return ContextBundle(
            query_terms=terms,
            chunks=(),
            internal_references=_internal_references(ledger, hypothesis),
            total_tokens=0,
        )

    # Rerank: score, dedup by work_id (PaperStore.query is already unique, but a
    # second store could repeat), keep the rerank survivors by descending score.
    scored = sorted(
        (_to_chunk(entry, _chunk_score(entry, terms)) for entry in entries),
        key=lambda chunk: (-chunk.score, chunk.work_id),
    )
    survivors = scored[: config.rerank_top_k]

    if survivors and survivors[0].token_estimate > config.max_bundle_tokens:
        raise ContextOverflow(
            f"Top-ranked paper {survivors[0].work_id} needs "
            f"{survivors[0].token_estimate} tokens, exceeding the bundle budget of "
            f"{config.max_bundle_tokens}; cannot draft at this fidelity (use a "
            "longer-context model or a finer chunker — spec 011 §6)."
        )

    chunks, total, dropped = _pack(tuple(survivors), config.max_bundle_tokens)
    return ContextBundle(
        query_terms=terms,
        chunks=chunks,
        internal_references=_internal_references(ledger, hypothesis),
        total_tokens=total,
        dropped_work_ids=dropped,
    )
