"""Typed error hierarchy for the writer module (spec 011 §3, §6).

Every writer error subclasses the canonical ``FactoryError`` (imported from the
artifacts module — the single source of truth for the base) so a process-wide
``except FactoryError`` catches writer failures alongside every other module's.
Citation fabrication is an integrity boundary: it is raised LOUD and never
defined away (`SPEC.md` §9 — RAG is local-only; a citation that does not trace to
the Paper Store or the Ledger is a fabrication the writer refuses to publish).
"""

from __future__ import annotations

from factory.artifacts import FactoryError


class WriterError(FactoryError):
    """Base exception for the writer module."""


class PaperStoreEmpty(WriterError):
    """No Paper Store results for any query AND degraded mode is disabled (§6)."""


class CitationFabrication(WriterError):
    """A ``\\cite{key}`` does not trace to a Paper Store entry or a Ledger entry.

    The writer's core integrity contract (§5.6): every emitted citation must
    resolve to ``PaperStore.has_bibtex`` or to a ``Ledger`` entry. An unresolved
    key is a fabrication; the offending section is re-drafted once, and a second
    failure escalates by raising this error.
    """


class LatexCompileFailed(WriterError):
    """The optional smoke-compile failed; the orchestrator owns the real compile (§6)."""


class ContextOverflow(WriterError):
    """The retrieval bundle cannot fit the drafting LLM's context even after trimming (§6)."""


class NoCouncilVerdictsToEmbed(WriterError):
    """``c3_verdict`` or ``c4_verdict`` is missing; G5 must run C3+C4 first (§6)."""
