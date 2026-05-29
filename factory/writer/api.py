"""The RAG Writer — local-only, retrieval-augmented manuscript generator (spec 011).

``Writer.write_report`` turns a closed (passed OR falsified) hypothesis and its
evidence package into a ``RunReport`` artifact: LaTeX source + figures + BibTeX +
embedded C3/C4 verdict hashes + an ordered ``section_index``. Every hypothesis that
reaches G5 — including falsified, inconclusive, and intractable terminations —
produces a report; the Negative-Result Discussion is the anti-p-hacking defense
(`SPEC.md` §10 #4). The pipeline (§3): retrieve from the Paper Store -> assemble a
context bundle -> draft sections with the LLM -> audit every citation against the
Paper Store + Ledger -> synthesize BibTeX from cached records -> embed verdicts ->
emit the artifact. Citation fabrication is a LOUD integrity boundary (§5.6).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from factory import telemetry
from factory.artifacts import (
    CouncilVerdict,
    EvidenceLedgerEntry,
    HypothesisSpec,
    ReportSection,
    RunReport,
)
from factory.budget import BudgetTracker
from factory.ledger import Ledger
from factory.literature import PaperStore
from factory.llm_client import DecisionClient
from factory.module_contracts import ModuleContract
from factory.writer.bibtex import synthesize_bibliography
from factory.writer.citations import assert_no_fabrication, audit_citations
from factory.writer.drafting import (
    DraftInputs,
    SectionDraft,
    SectionDrafter,
    negative_result_required,
)
from factory.writer.errors import (
    CitationFabrication,
    NoCouncilVerdictsToEmbed,
    PaperStoreEmpty,
    WriterError,
)
from factory.writer.latex import assemble_document
from factory.writer.persist import PersistedReport, persist_report
from factory.writer.retrieval import retrieve_bundle
from factory.writer.types import (
    CitationAuditReport,
    ContextBundle,
    RetrievalConfig,
    WriterConfig,
)

_ZERO_HASH = "0" * 64
_EVENT_NS = "factory.writer"

MODULE_CONTRACT = ModuleContract(
    module_name="writer",
    spec_id="011",
    responsibility="Generate RunReport artifacts from adjudicated evidence via local RAG.",
    required_inputs=(
        "HypothesisSpec",
        "EvidenceLedgerEntry",
        "CouncilVerdict",
    ),
    produced_outputs=("RunReport",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


class Writer:
    """Local-only RAG manuscript generator (spec 011 §3).

    Injected with the spec-007 ``PaperStore`` (the only legal citation source), the
    spec-012 ``Ledger`` (internal cross-references), an LLM ``DecisionClient`` (prose
    drafting; mocked in tests), and a ``WriterConfig``. Holds no per-report state;
    ``write_report`` is reentrant given distinct inputs.
    """

    def __init__(
        self,
        paper_store: PaperStore,
        ledger: Ledger,
        llm: DecisionClient,
        config: WriterConfig | None = None,
        *,
        mock_mode: bool = False,
        budget_tracker: BudgetTracker | None = None,
    ) -> None:
        self._paper_store = paper_store
        self._ledger = ledger
        self._llm = llm
        self._config = config if config is not None else WriterConfig()
        self._mock_mode = mock_mode
        self._budget_tracker = budget_tracker

    @property
    def config(self) -> WriterConfig:
        """The writer's behaviour configuration (read-only)."""
        return self._config

    def write_report(
        self,
        hypothesis: HypothesisSpec,
        evidence: EvidenceLedgerEntry,
        c3_verdict: CouncilVerdict,
        c4_verdict: CouncilVerdict,
        figure_paths: Sequence[Path],
        cycle_id: str,
        *,
        artifacts_root: Path | None = None,
    ) -> RunReport:
        """Produce a ``RunReport`` for a closed hypothesis (spec 011 §3, §5).

        EVERY hypothesis that reaches G5 produces a report; when
        ``evidence.result != passed`` (or C4 rejected) the Negative-Result
        Discussion (§5.5) is mandatory and non-trivial — the anti-p-hacking
        invariant. When ``artifacts_root`` is given, the on-disk report bundle
        (``runreport_<hash>/``: report.tex/references.bib/figures/bundle.json/
        metadata.json) is written there (§4); the artifact is always returned.

        Raises:
            NoCouncilVerdictsToEmbed: a verdict argument is missing (§6).
            PaperStoreEmpty: no relevant papers and degraded mode is off (§6).
            CitationFabrication: a citation survives re-draft unresolved (§5.6, §6).
            ContextOverflow: the bundle cannot fit the drafting context (§6).
        """
        self._require_verdicts(c3_verdict, c4_verdict)
        bundle = self._retrieve(hypothesis, evidence)
        self._emit_bundle_assembled(cycle_id, hypothesis, bundle)

        draft_inputs = DraftInputs(
            hypothesis=hypothesis,
            evidence=evidence,
            c3_verdict=c3_verdict,
            c4_verdict=c4_verdict,
            bundle=bundle,
            verdict_hashes=(c3_verdict.provenance_hash, c4_verdict.provenance_hash),
        )
        sections, audit = self._draft_and_audit(cycle_id, draft_inputs)
        assert_no_fabrication(audit)  # LOUD: no fabricated citation survives (§5.6)

        title = f"Findings for {hypothesis.hypothesis_id}"
        latex_source = assemble_document(
            title=title,
            sections=sections,
            c3_verdict=c3_verdict,
            c4_verdict=c4_verdict,
            figure_paths=tuple(str(path) for path in figure_paths),
        )
        bibtex = synthesize_bibliography(self._paper_store, bundle.chunks)
        abstract = next((s.body for s in sections if s.kind == "abstract"), "")

        report = self._build_report(
            hypothesis=hypothesis,
            title=title,
            abstract=abstract,
            latex_source=latex_source,
            bibtex=bibtex,
            figure_paths=tuple(str(path) for path in figure_paths),
            sections=sections,
            verdict_hashes=draft_inputs.verdict_hashes,
        )

        if artifacts_root is not None:
            self._persist(artifacts_root, report, bibtex, bundle)
        self._emit_report_emitted(cycle_id, report, sections)
        return report

    def audit_citations(
        self,
        latex_source: str,
        bibtex: str,
        *,
        hypothesis: HypothesisSpec,
        bundle: ContextBundle,
    ) -> CitationAuditReport:
        """Standalone citation audit (spec 011 §3, §5.6).

        Every ``\\cite{key}`` must resolve to the Paper Store (academic) or the
        Ledger (internal provenance). Does not raise; returns the report so callers
        can inspect ``fabricated_keys`` / ``passed``.
        """
        return audit_citations(
            latex_source=latex_source,
            bibtex=bibtex,
            bundle=bundle,
            ledger=self._ledger,
            hypothesis=hypothesis,
        )

    @classmethod
    def mock_writer(cls, *, inject_fabricated_citation: bool = False) -> Writer:
        """Deterministic mock writer (spec 011 §3; runbook §1e).

        Wires the 20-paper fixture ``PaperStore.mock()``, an in-memory ``Ledger``,
        and the deterministic ``MockLLMClient`` so downstream tests get a real
        ``RunReport`` with grounded citations and no network/API key.
        """
        from factory.writer.mock import MockLLMClient

        return cls(
            paper_store=PaperStore.mock(),
            ledger=Ledger(mock_mode=True),
            llm=MockLLMClient(inject_fabricated_citation=inject_fabricated_citation),
            mock_mode=True,
        )

    # ------------------------------------------------------------------
    # Pipeline steps
    # ------------------------------------------------------------------

    @staticmethod
    def _require_verdicts(
        c3_verdict: CouncilVerdict | None, c4_verdict: CouncilVerdict | None
    ) -> None:
        """Reject a missing C3/C4 verdict (spec §6 — G5 must run both first).

        The declared ``write_report`` signature is non-optional, but the
        state-machine seam can pass ``None`` at runtime (a G5 ordering bug); this is
        an integrity boundary, so the missing verdict is named loudly rather than
        crashing later with an opaque attribute error.
        """
        if c3_verdict is None or c4_verdict is None:
            raise NoCouncilVerdictsToEmbed(
                "write_report requires both C3 and C4 verdicts; the state machine "
                "must run G5's councils before invoking the writer (spec 003 / 011 §6)."
            )

    def _retrieve(
        self, hypothesis: HypothesisSpec, evidence: EvidenceLedgerEntry
    ) -> ContextBundle:
        return retrieve_bundle(
            paper_store=self._paper_store,
            ledger=self._ledger,
            hypothesis=hypothesis,
            evidence=evidence,
            config=self._config.retrieval,
            allow_empty=self._config.allow_empty_related_work,
        )

    def _draft_and_audit(
        self, cycle_id: str, inputs: DraftInputs
    ) -> tuple[tuple[SectionDraft, ...], CitationAuditReport]:
        """Draft every section, then audit; re-draft one offending section once (§5.6).

        Drafts the configured sections in dependency order (factual sections first,
        abstract late), skipping the Negative-Result Discussion unless it is required.
        After assembly the citations are audited; a fabricated citation triggers ONE
        re-draft of the section that emitted it under a strict strip directive. A
        second failure escalates (the caller raises ``CitationFabrication``).
        """
        drafter = SectionDrafter(
            llm=self._llm,
            config=self._config,
            hypothesis_id=inputs.hypothesis.hypothesis_id,
            budget_tracker=self._budget_tracker,
        )
        order = self._section_order(inputs)
        cumulative = 0.0
        sections: list[SectionDraft] = []
        for name in order:
            draft = drafter.draft(name, inputs, cumulative_cost=cumulative)
            cumulative += draft.cost_usd
            sections.append(draft)
            self._emit_section_drafted(cycle_id, draft)

        audit = self._audit(inputs, tuple(sections))
        if audit.passed:
            self._emit_audit(cycle_id, audit, passed=True)
            return tuple(sections), audit

        # One re-draft of every section that emitted a fabricated key (§5.6).
        sections = self._redraft_fabrications(
            cycle_id, drafter, inputs, sections, audit, cumulative
        )
        audit = self._audit(inputs, tuple(sections))
        self._emit_audit(cycle_id, audit, passed=audit.passed)
        return tuple(sections), audit

    def _redraft_fabrications(
        self,
        cycle_id: str,
        drafter: SectionDrafter,
        inputs: DraftInputs,
        sections: list[SectionDraft],
        audit: CitationAuditReport,
        cumulative: float,
    ) -> list[SectionDraft]:
        """Re-draft each section carrying a fabricated key, ONCE, under a strip directive."""
        fabricated = frozenset(audit.fabricated_keys)
        directive = (
            "A previous draft cited keys that exist in NO legal source: "
            f"{', '.join(audit.fabricated_keys)}. Remove every such \\cite entirely; "
            "cite only the allowed keys, or cite nothing."
        )
        redrafted: list[SectionDraft] = []
        for section in sections:
            from factory.writer.citations import extract_cited_keys

            if fabricated & frozenset(extract_cited_keys(section.body)):
                new_draft = drafter.draft(
                    section.name, inputs, cumulative_cost=cumulative, extra_directive=directive
                )
                cumulative += new_draft.cost_usd
                redrafted.append(new_draft)
                self._emit_section_drafted(cycle_id, new_draft)
            else:
                redrafted.append(section)
        return redrafted

    def _audit(
        self, inputs: DraftInputs, sections: tuple[SectionDraft, ...]
    ) -> CitationAuditReport:
        latex = assemble_document(
            title="audit",
            sections=sections,
            c3_verdict=inputs.c3_verdict,
            c4_verdict=inputs.c4_verdict,
            figure_paths=(),
        )
        bibtex = synthesize_bibliography(self._paper_store, inputs.bundle.chunks)
        return audit_citations(
            latex_source=latex,
            bibtex=bibtex,
            bundle=inputs.bundle,
            ledger=self._ledger,
            hypothesis=inputs.hypothesis,
        )

    def _section_order(self, inputs: DraftInputs) -> tuple[str, ...]:
        """Drafting order: factual sections first, abstract late (spec §5.4).

        Method/Experiment/Results are drafted before Introduction/Related Work
        (which depend on positioning), and the Abstract after everything factual.
        The Negative-Result Discussion is included only when required (§3.1/§5.5);
        a clean pass that opts to omit it leaves it out entirely.
        """
        include_negative = negative_result_required(inputs, self._config)
        configured = tuple(self._config.sections)
        return tuple(
            name
            for name in configured
            if name != "negative_result_discussion" or include_negative
        )

    def _build_report(
        self,
        *,
        hypothesis: HypothesisSpec,
        title: str,
        abstract: str,
        latex_source: str,
        bibtex: str,
        figure_paths: tuple[str, ...],
        sections: tuple[SectionDraft, ...],
        verdict_hashes: tuple[str, ...],
    ) -> RunReport:
        """Construct the immutable, self-verifying ``RunReport`` (spec §5.6-§5.8).

        ``section_index`` carries every drafted section (kind + stable anchor),
        including ``kind="negative_result"`` (anchor ``sec:negative_result``) when
        present — the join key the operator UI + C5 audit use. ``g6_approved`` is
        always False: the writer never self-grants approval (that is G6's job).
        """
        section_index = tuple(
            ReportSection(
                section_index=index,
                kind=section.kind,  # type: ignore[arg-type]  # kind is a closed Literal set
                title=section.title,
                anchor=section.anchor,
                body_md=section.body,
            )
            for index, section in enumerate(sections)
        )
        report = RunReport(
            artifact_type="RunReport",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=verdict_hashes,
            hypothesis_id=hypothesis.hypothesis_id,
            title=title,
            abstract=abstract,
            latex_source=latex_source,
            figure_paths=figure_paths,
            bibtex=bibtex,
            embedded_council_verdict_hashes=verdict_hashes,
            g6_approved=False,
            g6_approver=None,
            g6_approved_at=None,
            section_index=section_index,
        )
        return report.model_copy(update={"provenance_hash": report.compute_hash()})

    def _persist(
        self, artifacts_root: Path, report: RunReport, bibtex: str, bundle: ContextBundle
    ) -> PersistedReport:
        return persist_report(
            artifacts_root=artifacts_root, report=report, bibtex=bibtex, bundle=bundle
        )

    # ------------------------------------------------------------------
    # Telemetry (soft seam — no-op when no emitter is bound)
    # ------------------------------------------------------------------

    def _emit_bundle_assembled(
        self, cycle_id: str, hypothesis: HypothesisSpec, bundle: ContextBundle
    ) -> None:
        telemetry.emit(
            f"{_EVENT_NS}.bundle_assembled",
            {
                "cycle_id": cycle_id,
                "hypothesis_id": str(hypothesis.hypothesis_id),
                "paper_count": len(bundle.chunks),
                "internal_reference_count": len(bundle.internal_references),
                "total_tokens": bundle.total_tokens,
                "dropped": len(bundle.dropped_work_ids),
            },
        )

    def _emit_section_drafted(self, cycle_id: str, draft: SectionDraft) -> None:
        telemetry.emit(
            f"{_EVENT_NS}.section_drafted",
            {
                "cycle_id": cycle_id,
                "section": draft.name,
                "kind": draft.kind,
                "cost_usd": draft.cost_usd,
                "output_tokens": draft.output_tokens,
            },
        )

    def _emit_audit(self, cycle_id: str, audit: CitationAuditReport, *, passed: bool) -> None:
        suffix = "audit_passed" if passed else "audit_failed"
        telemetry.emit(
            f"{_EVENT_NS}.{suffix}",
            {
                "cycle_id": cycle_id,
                "cited": len(audit.cited_keys),
                "fabricated": list(audit.fabricated_keys),
                "internal": len(audit.internal_keys),
            },
            level="info" if passed else "error",
        )

    def _emit_report_emitted(
        self, cycle_id: str, report: RunReport, sections: tuple[SectionDraft, ...]
    ) -> None:
        telemetry.emit(
            f"{_EVENT_NS}.report_emitted",
            {
                "cycle_id": cycle_id,
                "report_hash": report.provenance_hash,
                "section_count": len(sections),
                "has_negative_result": any(s.kind == "negative_result" for s in sections),
                "bibtex_entries": report.bibtex.count("@"),
            },
        )


__all__ = [
    "MODULE_CONTRACT",
    "CitationAuditReport",
    "CitationFabrication",
    "ContextBundle",
    "NoCouncilVerdictsToEmbed",
    "PaperStoreEmpty",
    "RetrievalConfig",
    "Writer",
    "WriterConfig",
    "WriterError",
    "describe_contract",
]
