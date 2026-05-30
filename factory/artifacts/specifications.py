# specifications.py — Spec-related Artifact Models
#
# This file defines the core specification artifacts used to formulate hypotheses,
# define experimental designs, scope domain-specific boundaries, and set budgets.
#
# Use cases:
# 1. Storing and validating literature gap discoveries (GapCandidate).
# 2. Defining concretized research hypotheses (HypothesisSpec).
# 3. Specifying simulator selections, controls, and multi-fidelity ladders (ExperimentSpec).
# 4. Tracking and bounding computing resources (Budget).
# 5. Restricting factory operations to approved regimes (DomainScope).

from __future__ import annotations

import logging
import math
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory.artifacts.core import (
    ArtifactHash,
    HypothesisId,
    SimulatorId,
    _ArtifactBase,
)

logger = logging.getLogger("factory.artifacts.specifications")

# --------------------------------------------------------------------------
# Enums and supporting sub-models
# --------------------------------------------------------------------------


class GapType(StrEnum):
    """Types of literature gaps discovered by the Gap Miner."""

    STRUCTURAL_HOLE = "structural_hole"
    METHODOLOGY_TRANSFER = "methodology_transfer"
    CONTRADICTION = "contradiction"
    NEGATIVE_RESULT = "negative_result"


class ControlDefinition(BaseModel):
    """Defines the baseline configurations for experimental comparison."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    baseline_simulator_id: SimulatorId
    baseline_config: dict[str, str | int | float | bool]


class FidelityTier(BaseModel):
    """Configuration for a single tier in the Multi-Fidelity Scheduler."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: Literal["dry_run", "surrogate", "mid_fidelity", "oracle", "cross_simulator"]
    cost_estimate_usd: float
    expected_runtime_seconds: float
    kill_threshold: float | None


class BudgetLedgerEntry(BaseModel):
    """A recorded entry of token or monetary spend."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ts: datetime
    module: str
    cost_usd: float
    tokens: int
    description: str


class FalsifiableClaim(BaseModel):
    """The machine-checkable assertion the spec-009 validation portfolio tests the
    measured ``metric`` against: ``direction`` picks the predicate (``equals`` /
    ``at_most`` / ``at_least``) and ``tolerance``/``tolerance_kind`` the band (absolute,
    or relative to ``|claimed_value|``). Consistent ⇒ the hypothesis SURVIVES;
    contradicted ⇒ FALSIFIED — so a wrong parameterized hypothesis is autonomously killed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: str
    claimed_value: float
    tolerance: float
    tolerance_kind: Literal["absolute", "relative"]
    direction: Literal["equals", "at_most", "at_least"]

    @model_validator(mode="after")
    def _finite_and_well_formed(self) -> FalsifiableClaim:
        """Integrity boundary: a claim with a non-finite value or a negative tolerance
        could never be compared, so it is rejected LOUD at construction (not silently
        coerced). ``claimed_value``/``tolerance`` must be finite (NaN/±Inf would also
        break canonical-JSON hashing downstream); ``tolerance`` must be >= 0 since it
        is a comparison half-width, not a signed quantity.
        """
        if not math.isfinite(self.claimed_value):
            raise ValueError(
                f"FalsifiableClaim.claimed_value must be finite, got {self.claimed_value!r}"
            )
        if not math.isfinite(self.tolerance):
            raise ValueError(
                f"FalsifiableClaim.tolerance must be finite, got {self.tolerance!r}"
            )
        if self.tolerance < 0.0:
            raise ValueError(
                f"FalsifiableClaim.tolerance must be non-negative, got {self.tolerance!r}"
            )
        return self


# --------------------------------------------------------------------------
# Top-level Specification Artifacts
# --------------------------------------------------------------------------


class GapCandidate(_ArtifactBase):
    """A literature-derived research direction candidate."""

    # Additive-since-v1 fields, dropped from the content hash while at their default
    # (see core._strip_additive_defaults), so a GapCandidate built WITHOUT them hashes
    # EXACTLY as before they existed — every legacy fixture/golden-hash stays stable.
    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"source_domain", "target_domain"}
    )

    gap_type: GapType
    rationale: str
    source_papers: tuple[str, ...]  # OpenAlex Work IDs
    confidence: float = Field(ge=0.0, le=1.0)
    seed_query: str

    # Cross-domain provenance (SPEC §11 Phase C "methodology transferred from MD into
    # plasma"). For a methodology_transfer gap, ``source_domain`` is the physical domain
    # the method ORIGINATES in and ``target_domain`` the domain it would transfer INTO.
    # The literature layer cannot name these (OpenAlex citation clusters carry no
    # physical-domain label), so they stay None at mining time and are resolved at the
    # G1 spec-minting seam (state_machine.gates) against the catalog manifest, which is
    # the SSOT for a simulator's domain. None on a same-domain gap.
    source_domain: str | None = None
    target_domain: str | None = None


class HypothesisSpec(_ArtifactBase):
    """A concretized, falsifiable hypothesis specification."""

    # Additive-since-v1 fields, dropped from the content hash while at their default
    # so adding them is backward-compatible (see core._strip_additive_defaults): a
    # HypothesisSpec built without them hashes EXACTLY as before they existed.
    _ADDITIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"falsifiable_claim", "control_parameters", "source_domain", "target_domain"}
    )

    hypothesis_id: HypothesisId
    parent_gap_hash: ArtifactHash
    if_then: str
    measurable_metric: str
    expected_effect_size: float
    expected_effect_unit: str
    confidence_interval: tuple[float, float]
    kill_criteria: tuple[str, ...]
    pre_registered_metric: str
    qualified_track: bool = False  # Set true if C1 worthiness was qualified

    # The machine-readable claim the spec-009 validation portfolio tests the measured
    # `pre_registered_metric` against: consistent ⇒ the hypothesis survives, contradicted
    # ⇒ FALSIFIED. None on the legacy free-text-only shape (no claim-mismatch check).
    falsifiable_claim: FalsifiableClaim | None = None

    # Structured simulator knobs (e.g. {"potential":"harmonic","omega":1.0,
    # "box_length":12.0}) the experiment design (state_machine `_build_experiment_spec`)
    # stamps into `ExperimentSpec.control_definition.baseline_config`, so an arbitrary
    # parameterized hypothesis yields a real experiment. Empty ⇒ the design falls back to
    # the canonical control-problem registry.
    control_parameters: dict[str, str | int | float | bool] = Field(default_factory=dict)

    # Cross-domain provenance (SPEC §11 Phase C). ``target_domain`` is the domain the
    # hypothesis is posed IN (it mirrors the single ``domain`` G1 resolves from the
    # catalog); ``source_domain`` is the FOREIGN domain a transferred methodology came
    # from, threaded through from the parent GapCandidate. When ``source_domain`` is set
    # AND differs from ``target_domain``, the hypothesis is cross-domain and G1.5 requires
    # BOTH domains to be in the cycle's DomainScope before it may PASS (see gates._run_g1_5).
    # Both None ⇒ a same-domain hypothesis, scoped on the single domain alone.
    #
    # SCOPE BOUNDARY (SPEC §13 OPEN-RESEARCH): these fields and the G1.5 enforcement are
    # the cross-domain hypothesis-PROPOSAL + scope-gating surface ONLY. The cross-domain
    # CODE-GEN generalization (actually transferring a method's IMPLEMENTATION across
    # simulator families) is open research and is deliberately NOT modeled here.
    source_domain: str | None = None
    target_domain: str | None = None


class ExperimentSpec(_ArtifactBase):
    """Details of the simulator selection and experimental execution setup."""

    hypothesis_id: HypothesisId
    simulator_id: SimulatorId
    control_definition: ControlDefinition
    fidelity_ladder: tuple[FidelityTier, ...]
    seed_set: tuple[int, ...]
    success_metric: str
    kill_criteria: tuple[str, ...]


class Budget(_ArtifactBase):
    """The budget envelope for a single hypothesis run."""

    hypothesis_id: HypothesisId
    dollar_cap: float
    wall_clock_cap_seconds: float
    token_cap: int
    iteration_cap: int
    running_ledger: tuple[BudgetLedgerEntry, ...] = Field(default_factory=tuple)


class DomainScope(_ArtifactBase):
    """Approved simulator families and physical regimes."""

    allowed_domains: tuple[str, ...]
    allowed_simulator_ids: tuple[SimulatorId, ...]
    expansion_criteria: tuple[str, ...]
