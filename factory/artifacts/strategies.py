# strategies.py — Strategy-related Artifact Models
#
# This file defines the artifacts used to manage the Strategy Archive, supporting
# Bayesian surprise tracking, composite UCT scores, and diversity coordinates.
#
# Use cases:
# 1. Storing active search heuristics and their performance histories (Strategy).
# 2. Aggregating rewards and constraint overshoots at cycle terminals (StrategyCycleEvidence).
# 3. Categorizing strategies into novel, mutated, crossover, or library sets.

from __future__ import annotations

import logging
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_validator

from factory.artifacts.core import ArtifactValidationError, CycleId, _ArtifactBase

logger = logging.getLogger("factory.artifacts.strategies")

# --------------------------------------------------------------------------
# Enums and supporting sub-models
# --------------------------------------------------------------------------


class StrategyKind(StrEnum):
    """Categorization of how the strategy was created in the archive."""

    NOVEL = "novel"
    MUTATE = "mutate"
    CROSSOVER = "crossover"
    LIBRARY = "library"


class BehaviorDescriptor(BaseModel):
    """Behavior-space coordinates for diversity mapping (e.g. MAP-Elites)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    vector: tuple[float, ...]
    cell_id: str | None

    def to_cell_key(self) -> tuple[str, ...]:
        """Return the MAP-Elites cell key for elite bookkeeping."""
        return (self.cell_id,) if self.cell_id is not None else ()

    def to_vector(self) -> tuple[float, ...]:
        """Return the fixed-length numeric vector for cosine-distance novelty."""
        return self.vector


class ConstraintOvershootStats(BaseModel):
    """Summarizes physical or technical boundary violations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n_violating: int
    mean_overshoot: float
    min_overshoot: float


# --------------------------------------------------------------------------
# Top-level Strategy Artifacts
# --------------------------------------------------------------------------


class Strategy(_ArtifactBase):
    """Represents a search heuristic strategy in the archive."""

    sha: str  # content hash of summary_md
    summary_md: str
    kind: StrategyKind
    parent_shas: tuple[str, ...]
    reward_ema: float | None
    surprise_ema: float | None
    feasibility_distance_ema: float | None
    feasible_count: int
    visits: int
    behavior_descriptor: BehaviorDescriptor
    provenance: str  # e.g., "agent_authored" | "hand_authored"

    @model_validator(mode="after")
    def _parent_shas_match_kind(self) -> Strategy:
        """Enforce the kind↔parent-arity invariant (spec 002 §6, spec 016 §3).

        novel/library have zero parents; mutate has exactly one; crossover has
        two or more. A violation is an integrity defect, raised loudly as an
        ArtifactValidationError (not silently accepted)."""
        n = len(self.parent_shas)
        if self.kind in (StrategyKind.NOVEL, StrategyKind.LIBRARY) and n != 0:
            raise ArtifactValidationError(
                f"Strategy kind={self.kind.value} requires zero parent_shas, got {n}"
            )
        if self.kind is StrategyKind.MUTATE and n != 1:
            raise ArtifactValidationError(
                f"Strategy kind=mutate requires exactly one parent_sha, got {n}"
            )
        if self.kind is StrategyKind.CROSSOVER and n < 2:
            raise ArtifactValidationError(
                f"Strategy kind=crossover requires two or more parent_shas, got {n}"
            )
        return self


class StrategyCycleEvidence(_ArtifactBase):
    """Aggregated experimental evidence returned from a cycle run."""

    strategy_sha: str
    cycle_id: CycleId
    best_objective: float | None
    best_feasibility_distance: float | None
    feasible_count: int
    constraint_overshoots: dict[str, ConstraintOvershootStats]
