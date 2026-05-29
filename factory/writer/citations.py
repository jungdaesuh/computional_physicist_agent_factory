"""Citation-fabrication audit (spec 011 §5.6) — the writer's integrity boundary.

Every ``\\cite{key}``/``\\citep{key}`` the drafting LLM emits MUST trace back to
either a Paper Store record (``PaperStore.has_bibtex``) — an academic citation — or
a Ledger entry (``ledger.get_by_hash`` / ``ledger.get_by_id`` /
``ledger.query``) — an internal-provenance reference. A key that resolves to
neither is a fabrication: the writer refuses to publish it. This is a LOUD
integrity check (`SPEC.md` §9 RAG-is-local-only), never defined away.
"""

from __future__ import annotations

import re

from factory.artifacts import EvidenceResult, HypothesisSpec
from factory.ledger import Ledger, LedgerQuery
from factory.writer.bibtex import bibtex_keys
from factory.writer.errors import CitationFabrication
from factory.writer.types import CitationAuditReport, ContextBundle

# Matches \cite, \citep, \citet, \citealp ... with one brace group of comma-joined
# keys (e.g. \citep{a, b}). Optional [..] pre/post notes are skipped. The key group
# is `[^}\\]*` — it excludes the close brace AND the backslash: a BibTeX key never
# contains a backslash, so excluding it stops a TRUNCATED `\cite{key` (an LLM section
# cut off mid-citation by a token cap) from greedily swallowing a following LaTeX
# command (e.g. an appended `\marginpar{...}`) up to the next `}` and manufacturing a
# bogus key. A dangling unclosed cite then matches nothing (correct: a torn citation
# is not a real one); the truncation itself is caught loudly upstream by the
# finish_reason guard in `SectionDrafter.draft`.
_CITE_RE = re.compile(r"\\cite[a-zA-Z]*\s*(?:\[[^\]]*\]\s*){0,2}\{([^}\\]*)\}")
# A full 64-hex provenance hash (an internal Ledger reference key).
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def extract_cited_keys(latex_source: str) -> tuple[str, ...]:
    """Every distinct cite-key referenced in the LaTeX, order-stable.

    Handles multi-key citations (``\\citep{a,b}``) and citation commands with
    optional note arguments. Order-stable + unique so the audit report is
    deterministic.
    """
    seen: dict[str, None] = {}
    for group in _CITE_RE.findall(latex_source):
        for key in group.split(","):
            cleaned = key.strip()
            if cleaned:
                seen.setdefault(cleaned, None)
    return tuple(seen)


def _resolves_to_ledger(
    ledger: Ledger, hypothesis: HypothesisSpec, key: str, internal_keys: frozenset[str]
) -> bool:
    """True iff ``key`` names a real Ledger entry (spec 011 §5.6 resolution order).

    Resolution order: (1) a key already known from the bundle's internal references;
    (2) a full provenance hash that ``ledger.get_by_hash`` finds; (3) any entry hash
    for this hypothesis via ``ledger.get_by_id``; (4) a passed entry in the same
    hypothesis line via ``ledger.query``. Only a 64-hex key can be a Ledger ref, so
    a non-hash key short-circuits to False (it must be an academic key or a fab).
    """
    if key in internal_keys:
        return True
    if _HASH_RE.match(key) is None:
        return False
    try:
        ledger.get_by_hash(key)  # key is a validated 64-hex digest (ArtifactHash) per _HASH_RE
        return True
    except Exception:  # noqa: BLE001 — any read failure means "did not resolve here"
        pass
    by_id = {entry.provenance_hash for entry in ledger.get_by_id(hypothesis.hypothesis_id)}
    if key in by_id:
        return True
    queried = ledger.query(LedgerQuery(result=EvidenceResult.PASSED, include_stale=True))
    return any(entry.provenance_hash == key for entry in queried)


def audit_citations(
    *,
    latex_source: str,
    bibtex: str,
    bundle: ContextBundle,
    ledger: Ledger,
    hypothesis: HypothesisSpec,
) -> CitationAuditReport:
    """Audit every emitted citation against the Paper Store + Ledger (spec 011 §5.6).

    A cited key is RESOLVED if it appears in the synthesized BibTeX (academic) OR
    resolves to a Ledger entry (internal). Resolved-internal keys are recorded
    separately (they are never in BibTeX). Any cited key resolving to neither is
    ``fabricated``. ``orphan_keys`` are BibTeX entries that were never cited
    (informational, not a failure). Does NOT raise — the re-draft loop in ``api.py``
    decides whether ``passed`` is fatal.
    """
    cited = extract_cited_keys(latex_source)
    declared = bibtex_keys(bibtex)
    declared_set = frozenset(declared)
    grounded = frozenset(bundle.grounded_citation_keys)
    internal_known = frozenset(bundle.internal_citation_keys)

    fabricated: list[str] = []
    internal: list[str] = []
    for key in cited:
        if key in declared_set or key in grounded:
            continue  # academic citation backed by the corpus
        if _resolves_to_ledger(ledger, hypothesis, key, internal_known):
            internal.append(key)
            continue
        fabricated.append(key)

    cited_set = frozenset(cited)
    orphans = tuple(key for key in declared if key not in cited_set)
    return CitationAuditReport(
        cited_keys=cited,
        bibtex_keys=declared,
        fabricated_keys=tuple(fabricated),
        orphan_keys=orphans,
        internal_keys=tuple(internal),
        passed=not fabricated,
    )


def assert_no_fabrication(report: CitationAuditReport) -> None:
    """Raise ``CitationFabrication`` if the audit found any unresolved citation.

    The terminal guard after the bounded re-draft loop: a fabricated key that
    survives a re-draft is the integrity failure the writer must never publish.
    """
    if not report.passed:
        raise CitationFabrication(
            "Citation audit failed: the following \\cite keys trace to neither the "
            f"Paper Store nor the Ledger: {', '.join(report.fabricated_keys)}. "
            "Every emitted citation must resolve to a Paper Store entry "
            "(PaperStore.has_bibtex) or a Ledger entry (spec 011 §5.6)."
        )
