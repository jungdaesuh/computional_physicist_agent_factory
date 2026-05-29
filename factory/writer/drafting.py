"""Section-by-section LLM drafting (spec 011 §5.4-§5.5).

Each section is drafted by one LLM call against a strict per-section prompt
(``factory/writer/sections/<section>.md``) that sees only the relevant bundle
slice + the structured evidence/verdicts. Prose is GENERATED, never templated:
the writer's premise is a retrieval-augmented manuscript generator, and the
prompts forbid citing anything outside the retrieved bundle. The Negative-Result
Discussion (§5.5) is mandatory and its prompt forbids hedging.

Drafting is bounded: each section call is capped at ``max_section_tokens`` and the
cumulative cost is checked against ``safety_cost_cap_usd`` so a single report can
never spend uncapped. When a ``BudgetTracker`` is supplied, every call's
cost+tokens accrue to the hypothesis budget (spec §8, soft seam).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources

from factory.artifacts import (
    CouncilVerdict,
    EvidenceLedgerEntry,
    HypothesisId,
    HypothesisSpec,
)
from factory.budget import BudgetTracker
from factory.llm_client import DecisionClient
from factory.writer.errors import WriterError
from factory.writer.types import ContextBundle, RetrievedChunk, WriterConfig

# Section name (document order, spec §3) -> the immutable ReportSection.kind it maps
# to (spec 002 ReportSection / §3.1). ``negative_result_discussion`` is the only
# name whose kind differs from the name; that kind carries the ``sec:negative_
# result`` anchor the operator UI + C5 audit join on.
SECTION_KIND: Mapping[str, str] = {
    "abstract": "abstract",
    "introduction": "introduction",
    "related_work": "related_work",
    "method": "method",
    "experiment": "experiment",
    "results": "results",
    "limitations": "limitations",
    "negative_result_discussion": "negative_result",
    "conclusion": "conclusion",
    "provenance_appendix": "provenance_appendix",
}

# Human-readable LaTeX \section titles, keyed by ReportSection.kind.
SECTION_TITLE: Mapping[str, str] = {
    "abstract": "Abstract",
    "introduction": "Introduction",
    "related_work": "Related Work",
    "method": "Method",
    "experiment": "Experiment",
    "results": "Results",
    "negative_result": "Negative-Result Discussion",
    "limitations": "Limitations",
    "conclusion": "Conclusion",
    "provenance_appendix": "Provenance Appendix",
}

# The C4 decisions that, alongside a non-passed evidence result, force the
# Negative-Result Discussion ON (spec §3.1 / §5.5).
_REJECTING_C4 = frozenset({"reject", "no_consensus"})


@cache
def load_template(section: str) -> str:
    """Load and cache one section's prompt template from the packaged ``sections/``.

    Resolved via ``importlib.resources`` so it works from a source checkout and an
    installed wheel alike. Cached for the process lifetime (templates are static).
    """
    try:
        return (
            resources.files("factory.writer.sections")
            .joinpath(f"{section}.md")
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError) as exc:
        raise WriterError(f"Missing section prompt template: {section}.md") from exc


@dataclass(frozen=True, slots=True)
class SectionDraft:
    """One drafted section: its kind/title/anchor, body LaTeX, and call cost."""

    name: str
    kind: str
    title: str
    anchor: str
    body: str
    cost_usd: float
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class DraftInputs:
    """The immutable evidence package the section prompts are filled from.

    Bundles everything a section template can reference so prompt construction is a
    pure function of this object + the bundle. Keeps ``api.py`` from threading a
    dozen positional args through every draft call (SRP: this owns "what the
    prompts know").
    """

    hypothesis: HypothesisSpec
    evidence: EvidenceLedgerEntry
    c3_verdict: CouncilVerdict
    c4_verdict: CouncilVerdict
    bundle: ContextBundle
    verdict_hashes: tuple[str, ...]


def negative_result_required(inputs: DraftInputs, config: WriterConfig) -> bool:
    """Whether the Negative-Result Discussion is mandatory (spec §3.1, §5.5).

    Required when the adjudicated result is anything other than ``passed`` OR the
    C4 chairman rejected/failed-to-consense. A clean pass MAY omit it per
    ``omit_negative_result_section_if_passed``; when that flag is False the section
    is always drafted (the report carries an explicit "no negative result" note).
    """
    non_pass = inputs.evidence.result.value != "passed"
    rejected = inputs.c4_verdict.chairman_decision in _REJECTING_C4
    if non_pass or rejected:
        return True
    return not config.omit_negative_result_section_if_passed


def _metric_summary(evidence: EvidenceLedgerEntry) -> str:
    u = evidence.uncertainty
    return (
        f"{u.metric_name} = {u.point_estimate:.4g} "
        f"(95% CI [{u.ci_lower:.4g}, {u.ci_upper:.4g}], {u.ci_method}, n={u.n_seeds})"
    )


def _provenance_summary(evidence: EvidenceLedgerEntry) -> str:
    p = evidence.provenance
    return (
        f"code_hash={p.code_hash[:12]}, env_hash={p.env_hash[:12]}, "
        f"simulator_id={p.simulator_id or 'n/a'}, "
        f"simulator_version={p.simulator_version or 'n/a'}, seed={p.seed}"
    )


def _evidence_block(chunks: tuple[RetrievedChunk, ...]) -> str:
    if not chunks:
        return "(no local papers retrieved)"
    lines = []
    for chunk in chunks:
        authors = ", ".join(chunk.authors) if chunk.authors else "Unknown"
        year = chunk.year if chunk.year is not None else "n.d."
        lines.append(
            f"- \\cite{{{chunk.citation_key}}}: {chunk.title} ({authors}, {year}). "
            f"{chunk.text.strip()}"
        )
    return "\n".join(lines)


def _internal_block(inputs: DraftInputs) -> str:
    refs = inputs.bundle.internal_references
    if not refs:
        return "(none)"
    return "; ".join(
        f"[Internal Cycle #{ref.cycle_index}, hash {ref.citation_key[:7]}]" for ref in refs
    )


def _dissents_block(verdict: CouncilVerdict) -> str:
    if not verdict.preserved_dissents:
        return "(none)"
    return " | ".join(
        f"{d.model_id} ({d.persona.value}): {d.view}" for d in verdict.preserved_dissents
    )


def _relitigation_block(evidence: EvidenceLedgerEntry) -> str:
    if not evidence.relitigate_if:
        return "(none registered)"
    return "; ".join(trigger.condition for trigger in evidence.relitigate_if)


def _prompt_fields(inputs: DraftInputs) -> dict[str, str]:
    """The substitution map shared by every section template.

    Defined once (DRY): each template references the subset of keys it needs via
    ``str.format``. All values are strings so formatting never raises on a missing
    spec field.
    """
    hyp = inputs.hypothesis
    ev = inputs.evidence
    all_dissents = inputs.c3_verdict.preserved_dissents + inputs.c4_verdict.preserved_dissents
    return {
        "if_then": hyp.if_then,
        "measurable_metric": hyp.measurable_metric,
        "pre_registered_metric": hyp.pre_registered_metric,
        "kill_criteria": "; ".join(hyp.kill_criteria) or "(none)",
        "expected_effect": f"{hyp.expected_effect_size:.4g} {hyp.expected_effect_unit}",
        "result": ev.result.value,
        "metric_summary": _metric_summary(ev),
        "provenance_summary": _provenance_summary(ev),
        "relitigation_triggers": _relitigation_block(ev),
        "c3_decision": inputs.c3_verdict.chairman_decision,
        "c4_decision": inputs.c4_verdict.chairman_decision,
        "dissents": _dissents_block(
            inputs.c3_verdict
        )
        if all_dissents
        else "(none)",
        "evidence": _evidence_block(inputs.bundle.chunks),
        "query_terms": ", ".join(inputs.bundle.query_terms) or "(none)",
        "internal_references": _internal_block(inputs),
        "verdict_hashes": ", ".join(inputs.verdict_hashes) or "(none)",
    }


def _fill(template: str, fields: Mapping[str, str]) -> str:
    """Substitute ``{field}`` placeholders without touching literal LaTeX braces.

    The templates contain literal LaTeX braces (``\\cite{key}``, ``\\section``,
    ``\\begin{document}``) that ``str.format`` would misread as fields. So this does
    explicit per-field replacement of exactly the known ``{name}`` keys, leaving all
    other braces verbatim — robust to LaTeX in the prompt body.
    """
    for name, value in fields.items():
        template = template.replace("{" + name + "}", value)
    return template


def build_prompt(section: str, inputs: DraftInputs, *, extra_directive: str = "") -> str:
    """Assemble the full system+section prompt for one section (spec §5.4).

    The shared header (``_shared.md``) carries the hard anti-fabrication rules and
    the exact allowed citation-key allowlist (the grounded bundle keys); the
    section template carries the section-specific instructions. ``extra_directive``
    is appended on a re-draft to strip an offending fabricated key (§5.6).
    """
    fields = _prompt_fields(inputs)
    allowed = ", ".join(inputs.bundle.grounded_citation_keys) or "(none — cite nothing)"
    shared = _fill(load_template("_shared"), {"allowed_keys": allowed})
    body = _fill(load_template(section), fields)
    prompt = f"{shared}\n\n{body}"
    if extra_directive:
        prompt = f"{prompt}\n\nADDITIONAL CONSTRAINT (re-draft):\n{extra_directive}"
    return prompt


@dataclass(frozen=True, slots=True)
class SectionDrafter:
    """Drives the drafting LLM under the writer's cost cap + optional budget seam.

    Encapsulates the single knowledge "how the writer talks to the LLM": prompt ->
    one bounded ``invoke`` -> text + cost. Holds the running cumulative cost so the
    ``safety_cost_cap_usd`` ceiling is enforced across the whole report, not just
    per call.
    """

    llm: DecisionClient
    config: WriterConfig
    hypothesis_id: HypothesisId
    budget_tracker: BudgetTracker | None = None

    def draft(
        self,
        section: str,
        inputs: DraftInputs,
        *,
        cumulative_cost: float,
        extra_directive: str = "",
    ) -> SectionDraft:
        """Draft one section; raise WriterError if the cost cap would be exceeded.

        The cap is checked AFTER the call against the cumulative total so a single
        report's drafting spend is bounded (spec §8); the per-call output is bounded
        by ``max_section_tokens``. Cost+tokens accrue to the hypothesis budget when
        a tracker is present (soft seam — never the writer's failure if absent).
        """
        prompt = build_prompt(section, inputs, extra_directive=extra_directive)
        response = self.llm.invoke(
            ({"role": "user", "content": prompt},),
            model=self.config.drafting_model_id,
            max_tokens=self.config.max_section_tokens,
        )
        if response.finish_reason == "length":
            # A token-truncated section is malformed (e.g. a torn `\cite{` that would
            # corrupt the assembled LaTeX / citation audit). Fail loud rather than ship
            # it — never silently publish a truncated body (spec 011 §5.4).
            raise WriterError(
                f"Section {section!r} draft was truncated at the "
                f"{self.config.max_section_tokens}-token cap (finish_reason='length'). "
                "Raise WriterConfig.max_section_tokens for this report; a truncated "
                "section must never be published."
            )
        if cumulative_cost + response.cost_usd > self.config.safety_cost_cap_usd:
            raise WriterError(
                f"Drafting cost cap exceeded at section {section!r}: "
                f"{cumulative_cost + response.cost_usd:.4f} > "
                f"{self.config.safety_cost_cap_usd:.4f} USD (spec 011 §8). "
                "Raise WriterConfig.safety_cost_cap_usd or shorten the report."
            )
        if self.budget_tracker is not None:
            self.budget_tracker.record(
                hypothesis_id=self.hypothesis_id,
                module="writer",
                cost_usd=response.cost_usd,
                tokens=response.input_tokens + response.output_tokens,
                wall_clock_seconds=0.0,
                description=f"writer.draft_section:{section}",
            )
        kind = SECTION_KIND[section]
        return SectionDraft(
            name=section,
            kind=kind,
            title=SECTION_TITLE[kind],
            anchor=f"sec:{kind}",
            body=response.text.strip(),
            cost_usd=response.cost_usd,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
        )
