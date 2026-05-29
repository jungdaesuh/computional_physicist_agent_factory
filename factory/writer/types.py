"""Module-local types for the writer (spec 011 §3, §4).

These are the writer's own knobs and transient working set — *not* shared
artifacts (the one persistent artifact, ``RunReport``, lives in
``factory.artifacts``). ``RetrievalConfig`` / ``WriterConfig`` are the typed,
documented behaviour surface; ``RetrievedChunk`` / ``ContextBundle`` are the
transient RAG working set assembled during a single ``write_report`` call and
never persisted (the audit-trail subset is serialized to ``bundle.json`` by the
persistence layer, not these objects directly).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

# The canonical 10-section ordering (spec 011 §3 WriterConfig.sections). Drafting
# walks a dependency order (method/experiment first, abstract late); this tuple is
# the *document* order the LaTeX is assembled in and the contract for which sections
# a RunReport carries. ``negative_result_discussion`` maps to the ReportSection kind
# ``negative_result`` (anchor ``sec:negative_result``) per §3.1.
DEFAULT_SECTIONS: tuple[str, ...] = (
    "abstract",
    "introduction",
    "related_work",
    "method",
    "experiment",
    "results",
    "limitations",
    "negative_result_discussion",
    "conclusion",
    "provenance_appendix",
)


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    """RAG retrieval knobs (spec 011 §3).

    The module author owns these defaults (they are not caller policy): the
    drafting context budget and the relevance cut-offs are properties of *this*
    pipeline. ``min_papers_for_related_work`` is the floor below which Related Work
    is degraded rather than fabricated.
    """

    top_k: int = 12  # retrieved candidate papers per query, pre-rerank
    rerank_top_k: int = 8  # survivors after the rerank pass
    max_bundle_tokens: int = 60_000  # drafting-LLM context budget for the bundle
    min_papers_for_related_work: int = 3  # below this -> degraded Related Work


@dataclass(frozen=True, slots=True)
class WriterConfig:
    """Writer behaviour surface (spec 011 §3).

    ``drafting_model_id`` is the cheap agentic OpenRouter default; ``safety_cost_
    cap_usd`` bounds a single report's drafting spend even when no budget context
    is supplied. ``omit_negative_result_section_if_passed`` lets a clean pass skip
    the Negative-Result Discussion; a non-pass result forces it ON regardless.
    """

    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    drafting_model_id: str = "google/gemini-3.5-flash"
    safety_cost_cap_usd: float = 2.00
    max_section_tokens: int = 4096  # output cap per section LLM call (fits a full
    # paper section incl. a multi-citation Related Work; a draft that still hits this
    # cap is rejected loudly by the finish_reason guard, never silently truncated)
    sections: Sequence[str] = DEFAULT_SECTIONS
    omit_negative_result_section_if_passed: bool = True
    allow_empty_related_work: bool = False  # permissive degraded mode (§6)


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """One Paper Store paper retrieved for the drafting context.

    ``citation_key`` is the BibTeX key the drafting LLM is instructed to cite and
    that the audit pass resolves against ``PaperStore.has_bibtex``. ``score`` is the
    lexical relevance used for descending-score bundle packing; ``token_estimate``
    is the chunk's contribution to ``max_bundle_tokens``.
    """

    work_id: str
    citation_key: str
    title: str
    authors: tuple[str, ...]
    year: int | None
    text: str
    score: float
    token_estimate: int


@dataclass(frozen=True, slots=True)
class InternalReference:
    """A prior internal finding the report may cross-reference (spec 011 §5.6).

    Rendered as plain text ``[Internal Cycle #N, hash <7-char>]`` — never as a
    BibTeX entry — because Ledger entries are not peer-reviewed literature. The
    ``citation_key`` is the full ``entry_hash`` (the audit resolves a cited key
    against the Ledger by this hash or the hypothesis id).
    """

    citation_key: str  # the EvidenceLedgerEntry provenance hash (full 64-hex)
    hypothesis_id: str
    cycle_index: int  # 1-based position among this hypothesis's entries (newest=1)


@dataclass(frozen=True, slots=True)
class ContextBundle:
    """The context-fit retrieval bundle a single ``write_report`` call drafts over.

    Transient (never persisted as-is; the audit-trail subset goes to ``bundle.json``).
    ``chunks`` are descending-score and already trimmed to ``max_bundle_tokens``.
    ``internal_references`` are the resolvable Ledger cross-refs available to the
    drafting prompts. ``total_tokens`` is the packed size; ``dropped_work_ids`` is
    the tail-trim audit trail.
    """

    query_terms: tuple[str, ...]
    chunks: tuple[RetrievedChunk, ...]
    internal_references: tuple[InternalReference, ...]
    total_tokens: int
    dropped_work_ids: tuple[str, ...] = ()

    @property
    def grounded_citation_keys(self) -> tuple[str, ...]:
        """The academic citation keys the drafting LLM may legitimately cite."""
        return tuple(chunk.citation_key for chunk in self.chunks)

    @property
    def internal_citation_keys(self) -> tuple[str, ...]:
        """The internal-provenance keys (Ledger entry hashes) the LLM may cite."""
        return tuple(ref.citation_key for ref in self.internal_references)


@dataclass(frozen=True, slots=True)
class CitationAuditReport:
    """Outcome of the citation-fabrication audit (spec 011 §3, §5.6).

    ``cited_keys`` are every ``\\cite``/``\\citep`` key found in the LaTeX;
    ``bibtex_keys`` are the keys present in the synthesized BibTeX; ``fabricated_
    keys`` are cited keys that resolve to NEITHER the Paper Store nor the Ledger
    (the integrity failure); ``orphan_keys`` are BibTeX entries that were never
    cited. ``passed`` is True iff ``fabricated_keys`` is empty.
    """

    cited_keys: tuple[str, ...]
    bibtex_keys: tuple[str, ...]
    fabricated_keys: tuple[str, ...]
    orphan_keys: tuple[str, ...]
    internal_keys: tuple[str, ...]
    passed: bool
