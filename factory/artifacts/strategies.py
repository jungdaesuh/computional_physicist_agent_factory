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
# cell_id string-encoding convention (SSOT)
# --------------------------------------------------------------------------
#
# `BehaviorDescriptor.cell_id` is a *string-encoded* MAP-Elites coordinate. The
# descriptor schema is intentionally not extended with a typed domain/lineage field
# (spec 016 §9 flags `BehaviorDescriptor` schema portability across simulators as an
# open question), so per-strategy domain provenance and the cross-domain crossover
# lineage flag are carried as additive, parseable PREFIX SEGMENTS on `cell_id`:
#
#     "[xdom=<d1>+<d2>+...;]dom=<domain>;<base-cell>"
#
# - `dom=<domain>;`  — the single domain a strategy belongs to (e.g. `dom=quantum1d;`).
# - `xdom=<d1>+<d2>;` — present ONLY on a crossover whose parents span ≥2 distinct
#   domains; the `+`-joined sorted distinct parent domains (the cross-domain lineage tag).
#
# Both prefixes are optional and order-stable; a bare `cell_L_M_H` (no prefix) is the
# legacy single-cell encoding and is preserved unchanged for back-compat.
_DOMAIN_PREFIX = "dom="
_CROSSOVER_DOMAIN_PREFIX = "xdom="
_SEGMENT_SEPARATOR = ";"
_DOMAIN_JOINER = "+"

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

    def domain(self) -> str | None:
        """Decode the single-domain tag from `cell_id`, or None when untagged.

        Parses the additive `dom=<domain>;` prefix segment (see the cell_id encoding
        SSOT above). A `cell_id` with no `dom=` segment — the legacy bare-cell encoding —
        returns None, so an untagged strategy is treated as domain-unknown, never as a
        spurious distinct domain.
        """
        return _decode_domain(self.cell_id)

    def crossover_domains(self) -> tuple[str, ...]:
        """Decode the cross-domain crossover lineage tag from `cell_id`.

        Returns the sorted distinct parent domains carried by the `xdom=<d1>+<d2>;`
        prefix segment, or `()` when the strategy carries no such tag (single-domain or
        non-crossover strategies). A non-empty result IS the observable cross-domain
        marker: `len(...) >= 2` exactly when the crossover's parents spanned ≥2 domains.
        """
        return _decode_crossover_domains(self.cell_id)


def _split_segments(cell_id: str | None) -> tuple[tuple[str, ...], str]:
    """Partition a `cell_id` into its leading `key=value;` tag segments and base cell.

    Tag segments are the leading `<prefix>=<value>;`-terminated runs; the remainder
    (after the last consumed `;`) is the base MAP-Elites cell. Returns
    `((segment, ...), base_cell)`. A `None`/empty `cell_id` yields `((), "")`.
    """
    if not cell_id:
        return (), ""
    segments: list[str] = []
    remainder = cell_id
    while True:
        head, sep, tail = remainder.partition(_SEGMENT_SEPARATOR)
        if sep == "" or "=" not in head:
            break
        segments.append(head)
        remainder = tail
    return tuple(segments), remainder


def _decode_domain(cell_id: str | None) -> str | None:
    """Return the `dom=` segment value of a `cell_id`, or None when absent."""
    segments, _ = _split_segments(cell_id)
    for segment in segments:
        if segment.startswith(_DOMAIN_PREFIX):
            return segment[len(_DOMAIN_PREFIX) :]
    return None


def _decode_crossover_domains(cell_id: str | None) -> tuple[str, ...]:
    """Return the `+`-joined domains of the `xdom=` segment, or `()` when absent."""
    segments, _ = _split_segments(cell_id)
    for segment in segments:
        if segment.startswith(_CROSSOVER_DOMAIN_PREFIX):
            payload = segment[len(_CROSSOVER_DOMAIN_PREFIX) :]
            return tuple(payload.split(_DOMAIN_JOINER)) if payload else ()
    return ()


def encode_domain_cell_id(domain: str, base_cell: str | None) -> str:
    """Build a `cell_id` carrying a single strategy's `dom=<domain>;` tag (SSOT encoder).

    Prefixes the `dom=<domain>;` segment onto an optional base MAP-Elites cell. This is
    the producer side of `BehaviorDescriptor.domain()`; recording a strategy's domain on
    its descriptor uses this so the prefix convention has exactly one source.
    """
    suffix = base_cell or ""
    return f"{_DOMAIN_PREFIX}{domain}{_SEGMENT_SEPARATOR}{suffix}"


def encode_cross_domain_cell_id(domains: tuple[str, ...], base_cell: str | None) -> str:
    """Build a `cell_id` carrying the cross-domain crossover lineage tag (SSOT encoder).

    `domains` is the set of distinct parent domains a crossover spanned (deduplicated and
    sorted here so the encoding is order-stable and content-addressing is reproducible).
    Emits `xdom=<d1>+<d2>+...;<base_cell>`, preserving any base MAP-Elites cell. The
    caller is responsible for only invoking this when `len(set(domains)) >= 2`; this
    function does not itself decide the ≥2-domain policy.
    """
    sorted_domains = tuple(sorted(set(domains)))
    tag = f"{_CROSSOVER_DOMAIN_PREFIX}{_DOMAIN_JOINER.join(sorted_domains)}"
    suffix = base_cell or ""
    return f"{tag}{_SEGMENT_SEPARATOR}{suffix}"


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
