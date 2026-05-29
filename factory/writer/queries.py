"""Query construction from a HypothesisSpec (spec 011 §5.1).

The writer grounds Related Work in *retrieved* evidence, not the first N caller
records. The retrieval query is derived deterministically from the hypothesis's
own falsifiable content — its if/then, the measurable + pre-registered metric, and
any re-litigation conditions that reference prior literature — so the bundle is
about *this* claim. A small domain stop-word list strips connective filler so the
Paper Store's term-overlap ranking is not dominated by "if"/"then"/"the".
"""

from __future__ import annotations

import re

from factory.artifacts import EvidenceLedgerEntry, HypothesisSpec

# Connective/boilerplate tokens that carry no retrieval signal. Kept deliberately
# small (the Paper Store owns ranking); these are the words the if/then template
# and metric phrasing inject that would otherwise dominate term overlap.
_STOP_WORDS: frozenset[str] = frozenset(
    {
        "if",
        "then",
        "the",
        "a",
        "an",
        "is",
        "are",
        "of",
        "to",
        "and",
        "or",
        "for",
        "in",
        "on",
        "by",
        "with",
        "that",
        "this",
        "it",
        "be",
        "as",
        "at",
        "from",
        "than",
        "improves",
        "improve",
        "rationale",
        "metric",
        "measurable",
        "expected",
        "effect",
        "size",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")


def _content_terms(text: str) -> tuple[str, ...]:
    """Lower-cased content tokens (≥3 chars, not stop-words), order-stable + unique."""
    seen: dict[str, None] = {}
    for match in _TOKEN_RE.findall(text.lower()):
        if match not in _STOP_WORDS:
            seen.setdefault(match, None)
    return tuple(seen)


def build_query(hypothesis: HypothesisSpec, evidence: EvidenceLedgerEntry) -> str:
    """Build the retrieval query string for one hypothesis (spec 011 §5.1).

    Combines the if/then claim, the measurable + pre-registered metric, and the
    *conditions* of any relitigation triggers (which name what would force a
    re-examination — often prior-literature claims). Returns a space-joined term
    string the Paper Store's ``query`` consumes; empty only for a contentless
    hypothesis (which then yields zero hits -> PaperStoreEmpty in strict mode).
    """
    sources: list[str] = [
        hypothesis.if_then,
        hypothesis.measurable_metric,
        hypothesis.pre_registered_metric,
    ]
    sources.extend(trigger.condition for trigger in evidence.relitigate_if)
    terms: dict[str, None] = {}
    for source in sources:
        for term in _content_terms(source):
            terms.setdefault(term, None)
    return " ".join(terms)


def query_terms(hypothesis: HypothesisSpec, evidence: EvidenceLedgerEntry) -> tuple[str, ...]:
    """The deduplicated content terms of the retrieval query (for bundle provenance)."""
    return tuple(build_query(hypothesis, evidence).split())
