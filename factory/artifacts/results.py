# results.py — Execution and Verdict Artifact Models
#
# This file defines the artifacts capturing the outcomes of deliberations, physical
# experiments, surrogate predictions, validations, and operator actions.
#
# Use cases:
# 1. Storing multi-model deliberation outputs and preserved dissents (CouncilVerdict).
# 2. Recording permanent physical discoveries with full provenance links (EvidenceLedgerEntry).
# 3. Generating write-ready publications (RunReport).
# 4. Capturing the results of G4 validation checks (ValidationResult).
# 5. Capturing surrogate-first cheap probes and OOD evaluations (SurrogateProbeResult).
# 6. Auditing administrator commands (FactoryControlEvent).

from __future__ import annotations

import logging
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.artifacts.core import (
    ArtifactHash,
    ContentDigest,
    CycleId,
    HypothesisId,
    SimulatorId,
    _ArtifactBase,
)

logger = logging.getLogger("factory.artifacts.results")

# --------------------------------------------------------------------------
# Enums and supporting sub-models
# --------------------------------------------------------------------------


class PersonaName(StrEnum):
    """Adversarial personas that council models run under to provide diversity."""

    VISIONARY = "visionary"
    PESSIMIST = "pessimist"
    PRAGMATIST = "pragmatist"


class CouncilId(StrEnum):
    """The five decision gates driven by councils."""

    C1_WORTHINESS = "C1"
    C2_DESIGN = "C2"
    C3_INTERPRETATION = "C3"
    C4_PEER_REVIEW = "C4"
    C5_PROGRAM_DIRECTION = "C5"


class EvidenceResult(StrEnum):
    """The four terminal results written to the Evidence Ledger."""

    PASSED = "passed"
    FALSIFIED = "falsified"
    INTRACTABLE = "intractable"
    INCONCLUSIVE = "inconclusive"


class CheckId(StrEnum):
    """The nine deterministic G4 portfolio checks (spec 009 §5.1-§5.9)."""

    CONSERVATION = "conservation"
    CONVERGENCE = "convergence"
    REFINEMENT = "refinement"
    CFL = "cfl"
    SYMMETRY_HOLDOUT = "symmetry_holdout"
    LIMITING_CASE = "limiting_case"
    STATISTICAL = "statistical"
    CROSS_SIMULATOR = "cross_simulator"
    PROVENANCE = "provenance"


class CheckResult(StrEnum):
    """Tri-state outcome of a single G4 check (skipped is carried separately)."""

    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


class ValidationVerdict(StrEnum):
    """Binary portfolio verdict; the state machine adds `inconclusive` at G4."""

    PASS = "pass"
    FAIL = "fail"


class DissentEntry(BaseModel):
    """Represents a minority objection preserved from deliberation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    persona: PersonaName
    view: str
    rationale: str


class UncertaintyBlock(BaseModel):
    """Typed block representing statistical error estimates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric_name: str
    point_estimate: float
    ci_lower: float
    ci_upper: float
    ci_method: Literal["t_interval", "bootstrap", "bca"]
    n_seeds: int


class RelitigationTrigger(BaseModel):
    """Trigger conditions for repeating experiments."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    condition: str
    check_fn: str
    last_evaluated_at: datetime | None
    currently_satisfied: bool


class ProvenanceBlock(BaseModel):
    """Records the exact reproducible lineage of code, simulator, and inputs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_hash: str
    env_hash: str
    input_hash: ArtifactHash
    seed: int | None
    simulator_id: SimulatorId | None
    simulator_version: str | None
    container_sha: str | None


class CheckOutcome(BaseModel):
    """The result of a single physical invariance or numerical check.

    SSOT shape for the spec-009 portfolio. The original thin fields
    (check_name/passed/residual/tolerance/skipped/rationale) are retained; the
    rich fields below (check_id/outcome/tolerance_kind/observed/expected/
    threshold/details/confidence_interval/provenance/duration/error) are additive
    with defaults so the portfolio populates per-check diagnostics without
    breaking existing producers.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Additive-since-v1 fields, dropped from the content hash while at their
    # default so adding them is backward-compatible (see core._strip_additive_defaults).
    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "check_id",
            "outcome",
            "skipped_reason",
            "tolerance_kind",
            "tolerance_relative",
            "tolerance_absolute",
            "observed",
            "expected",
            "threshold",
            "confidence_interval",
            "details",
            "provenance",
            "duration_seconds",
            "error_class",
        }
    )

    # --- original thin fields (retained) ---
    check_name: str
    passed: bool
    residual: float | None
    tolerance: float | None
    skipped: bool
    rationale: str | None

    # --- rich per-check detail (additive; spec 009 §3 reference CheckOutcome) ---
    check_id: CheckId | None = None
    outcome: CheckResult | None = None
    skipped_reason: str | None = None
    tolerance_kind: Literal["absolute", "relative", "mixed"] | None = None
    tolerance_relative: float | None = None  # populated when kind == "mixed"
    tolerance_absolute: float | None = None  # populated when kind == "mixed"
    observed: float | None = None
    expected: float | None = None
    threshold: float | None = None
    confidence_interval: tuple[float, float] | None = None
    details: dict[str, str | int | float | bool] = Field(default_factory=dict)
    provenance: ProvenanceBlock | None = None
    duration_seconds: float | None = None
    error_class: str | None = None


class CrossSimulatorComparison(BaseModel):
    """Outcome of comparing results against a secondary simulator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    paired_simulator_id: SimulatorId
    observable: str
    delta: float
    tolerance: float
    tolerance_kind: Literal["relative", "absolute", "mixed"]
    passed: bool


class CrossSimComparison(BaseModel):
    """Rich cross-simulator comparison populated by the spec-009 portfolio.

    Carries the secondary re-run regardless of availability (secondary_* are None
    when no secondary exists), so spec 003's `inconclusive` mapping can read
    whether a secondary was actually used. Additive companion to the original
    CrossSimulatorComparison.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    primary_simulator_id: SimulatorId
    secondary_simulator_id: SimulatorId | None
    primary_value: float | None
    secondary_value: float | None
    tolerance: float | None
    tolerance_kind: Literal["absolute", "relative", "mixed"] | None
    agreement: bool | None
    equivalence_map_version: str | None


class ConservationTolerance(BaseModel):
    """One invariant's tolerance entry consumed by the conservation check (§5.1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invariant: str
    threshold: float
    kind: Literal["absolute", "relative"]


class LimitingCaseSpec(BaseModel):
    """A held-out limiting-case spec consumed by the limiting-case check (§5.6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    transform_fn: str  # dotted path to the limit-config transform
    expected_observable_fn: str  # dotted path to the analytic-answer function
    tolerance: float


# --------------------------------------------------------------------------
# Top-level Results Artifacts
# --------------------------------------------------------------------------


class CouncilVerdict(_ArtifactBase):
    """Deliberation outcome of a decision council."""

    council_id: CouncilId
    question: str
    model_lineup: tuple[str, ...]
    persona_assignment: dict[str, PersonaName]
    chairman_model: str
    majority_view: str
    preserved_dissents: tuple[DissentEntry, ...]
    chairman_decision: Literal["approve", "reject", "qualified", "no_consensus"]
    total_cost_usd: float
    wall_clock_seconds: float
    session_id: str


class EvidenceLedgerEntry(_ArtifactBase):
    """A row inside the SQLite-backed Evidence Ledger, linking all provenance."""

    hypothesis_id: HypothesisId
    result: EvidenceResult
    terminal_state: str
    provenance: ProvenanceBlock
    uncertainty: UncertaintyBlock
    relitigate_if: tuple[RelitigationTrigger, ...]
    council_verdict_hashes: tuple[ArtifactHash, ...]
    run_report_hash: ArtifactHash | None
    surprise_bits: float | None = None


class ReportSection(BaseModel):
    """One section of a RunReport, ordered by `section_index`.

    `kind="negative_result"` (anchor `sec:negative_result`) is the anti-p-hacking
    Negative-Result Discussion the writer (spec 011 §3.1) emits for any falsified/
    inconclusive/intractable/rejected result. `body_md` is optional so an index of
    section headers can be carried without inlining prose.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    section_index: int
    kind: Literal[
        "abstract",
        "introduction",
        "related_work",
        "method",
        "experiment",
        "results",
        "negative_result",
        "limitations",
        "conclusion",
        "provenance_appendix",
    ]
    title: str
    anchor: str
    body_md: str | None = None


class RunReport(_ArtifactBase):
    """The publishable LaTeX/PDF document with BibTeX bibliography.

    `section_index` is additive (spec 011 §3.1): an ordered tuple of ReportSection
    entries enabling the mandatory `kind="negative_result"` section. Default empty
    preserves backward compatibility.
    """

    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset({"section_index"})

    hypothesis_id: HypothesisId
    title: str
    abstract: str
    latex_source: str
    figure_paths: tuple[str, ...]
    bibtex: str
    embedded_council_verdict_hashes: tuple[ArtifactHash, ...]
    g6_approved: bool
    g6_approver: str | None
    g6_approved_at: datetime | None
    section_index: tuple[ReportSection, ...] = Field(default_factory=tuple)


class ValidationResult(_ArtifactBase):
    """Full suite verification result (G4).

    SSOT shape for the spec-009 portfolio. The original thin fields are retained
    for backward compatibility; the rich fields below carry the per-check
    `CheckOutcome` detail, the binary `verdict`, the pre-registered metric +
    its CI (the cherry-pick firewall surface), the rich cross-sim comparison,
    the mirrored provenance block, and the config/inputs hashes the portfolio
    records. All rich fields are additive with defaults so existing producers
    and fixtures stay valid; downstream waves populate them.
    """

    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "hypothesis_hash",
            "candidate_hash",
            "cycle_id",
            "verdict",
            "pre_registered_metric_name",
            "pre_registered_metric_value",
            "pre_registered_metric_uncertainty",
            "ci_method",
            "cross_sim_comparison",
            "cross_simulator_present",
            "provenance",
            "portfolio_config_hash",
            "inputs_hash",
            "duration_seconds",
        }
    )

    hypothesis_id: HypothesisId
    experiment_spec_hash: ArtifactHash
    per_check_outcomes: tuple[CheckOutcome, ...]
    residuals: dict[str, float]
    tolerances: dict[str, float]
    cross_simulator_comparison: CrossSimulatorComparison | None
    reweighted_for_missing_cross_sim: bool
    overall_verdict: Literal["pass", "fail", "inconclusive"]
    input_hashes_used: tuple[ArtifactHash, ...]

    # --- rich SSOT fields (additive; spec 009 §4 reference ValidationResult) ---
    # hypothesis_hash IS a provenance edge (the parent HypothesisSpec, set to its
    # provenance_hash by run_portfolio). candidate_hash / portfolio_config_hash /
    # inputs_hash are ContentDigests: internal fingerprints of the candidate run, the
    # portfolio config, and the (experiment, hypothesis, candidate, config) input set —
    # NOT separately persisted artifacts, so verify-chain must NOT walk them as edges.
    hypothesis_hash: ArtifactHash | None = None  # parent — carries pre_registered_metric
    candidate_hash: ContentDigest | None = None
    cycle_id: CycleId | None = None
    verdict: ValidationVerdict | None = None
    pre_registered_metric_name: str | None = None
    pre_registered_metric_value: float | None = None
    pre_registered_metric_uncertainty: tuple[float, float] | None = None
    ci_method: Literal["bootstrap", "t_interval"] | None = None
    cross_sim_comparison: CrossSimComparison | None = None
    # The named SPEC §2 / GLOSSARY field: True iff a secondary simulator actually ran.
    # A deterministic projection of `cross_sim_comparison.secondary_simulator_id is not
    # None` (the producer in portfolio._assemble keeps them in lock-step), surfaced as a
    # first-class bool so the state-machine G4 router reads it by name instead of
    # re-deriving the proxy. ADDITIVE (in _ADDITIVE_FIELDS), NOT a member of the
    # _HASH_EXCLUDED_FIELDS envelope set: it is content (not post-hoc-mutable like
    # surprise_bits), so at its `False` default it is stripped from the hash — keeping
    # every pre-existing thin/no-secondary artifact byte-stable — and when True it
    # re-enters the hash exactly as `cross_sim_comparison` itself does (additive),
    # carrying no INDEPENDENT identity since it is a pure function of that already-hashed
    # field (so it can never flip the hash of two otherwise-identical results).
    cross_simulator_present: bool = False
    provenance: ProvenanceBlock | None = None  # mirrors what is written to the ledger
    portfolio_config_hash: ContentDigest | None = None
    inputs_hash: ContentDigest | None = None
    duration_seconds: float | None = None

    @model_validator(mode="after")
    def _verdict_consistent_with_checks(self) -> ValidationResult:
        """PASS only if ALL nine checks are present AND every non-skipped one passed.

        Fail-closed at the artifact layer (defense-in-depth alongside the portfolio's
        own `_aggregate_verdict`, spec 009 §4): a PASS verdict over an INCOMPLETE
        portfolio — any of the nine `CheckId`s missing — is the integrity hole an
        incomplete-but-green result would punch, so it is rejected at construction.
        A non-PASS (FAIL) verdict may legitimately carry a partial set, so completeness
        is required only to justify a PASS. Enforced only when the rich binary `verdict`
        is set, so legacy thin results (verdict=None) are unaffected. Tampering surfaces
        immediately at construction."""
        if self.verdict is None:
            return self
        present = {o.check_id for o in self.per_check_outcomes if o.check_id is not None}
        complete = present == frozenset(CheckId)
        decisive_pass = complete and all(o.passed for o in self.per_check_outcomes if not o.skipped)
        expected = ValidationVerdict.PASS if decisive_pass else ValidationVerdict.FAIL
        if self.verdict != expected:
            raise ValueError(
                f"verdict {self.verdict!r} inconsistent with per-check outcomes "
                f"(expected {expected!r}: a PASS requires ALL {len(frozenset(CheckId))} "
                f"checks present [{len(present)} present] and every non-skipped check to pass)"
            )
        return self


class SurrogateProbeResult(_ArtifactBase):
    """Result of running a candidate against a cheap surrogate model (G3).

    `baseline_value`, `confidence_too_low`, and `training_set_hash` are additive
    (spec 010 §3.1/§5.7): `pass_vs_baseline` is only meaningful relative to the
    baseline the candidate was compared against, `confidence_too_low` carries the
    `sigma > confidence_floor` escalation flag, and `training_set_hash` fingerprints
    the surrogate's training rows. `training_set_hash` is a ContentDigest, NOT a
    provenance edge: the training set is not persisted as a typed artifact under the
    cycle, so verify-chain identifies it as content but does not walk it. Defaults
    preserve backward compatibility.
    """

    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"baseline_value", "confidence_too_low", "training_set_hash"}
    )

    hypothesis_id: HypothesisId
    experiment_spec_hash: ArtifactHash
    predicted_value: float
    uncertainty: UncertaintyBlock
    ood_flag: bool
    ood_distance_percentile: float
    pass_vs_baseline: Literal["pass", "fail", "escalate"]
    surrogate_model_id: str
    feature_vector_hash: str
    baseline_value: float | None = None
    confidence_too_low: bool = False
    training_set_hash: ContentDigest | None = None


class FactoryControlEvent(_ArtifactBase):
    """Audit record for system operator command mutations."""

    event_type: Literal["pause", "resume", "approve", "reject", "abort"]
    target_id: str | None
    reason: str | None
    operator: str
    invoked_at: datetime
