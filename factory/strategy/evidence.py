# evidence.py — Cycle-to-StrategyCycleEvidence producer for the Strategy Archive
#
# This module is the PRODUCER side of the StrategyCycleEvidence contract (spec 016
# §4.4 / §10): it aggregates one cycle's per-candidate metrics into one immutable
# `StrategyCycleEvidence` per strategy, which the archive then consumes in
# `attribute_surprise` / `attribute_reward`. It is pure (no SQLite, no LLM): the
# descriptor backfill WRITE lives on `StrategyArchive.backfill_behavior_descriptor`
# (spec 016 §5.4 step 2); this module only computes the typed evidence.
#
# Three public functions per spec §10:
#   - collect_cycle_strategy_evidence: candidates -> tuple[StrategyCycleEvidence, ...]
#   - positive_constraint_overshoots:  per-candidate overshoots -> per-constraint stats
#   - merge_constraint_overshoot_json: fold new per-constraint stats into stored JSON
#
# Constraints: immutable inputs/outputs, functional aggregation, deterministic
# ordering (sorted by strategy_sha / constraint name) for the spec 002 provenance-hash
# replay contract. No dynamic imports. No `Any`. No defensive try/catch.

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from factory.artifacts.core import ArtifactHash, CycleId
from factory.artifacts.strategies import ConstraintOvershootStats, StrategyCycleEvidence

logger = logging.getLogger("factory.strategy.evidence")

_ZERO_HASH: ArtifactHash = "0" * 64


@dataclass(frozen=True, slots=True)
class CandidateCycleMetrics:
    """One evaluated candidate's metrics within a single cycle, tagged to its strategy.

    `objective` and `feasibility_distance` are None when the cycle produced no such
    measurement for the candidate. `is_feasible` is the candidate's feasibility verdict.
    `constraint_overshoots` maps each violated constraint to its POSITIVE overshoot
    magnitude (> 0.0); a constraint the candidate satisfied is simply absent — callers
    never encode satisfaction as a 0.0 or negative entry.
    """

    strategy_sha: str
    objective: float | None
    feasibility_distance: float | None
    is_feasible: bool
    constraint_overshoots: Mapping[str, float] = field(default_factory=dict)


def positive_constraint_overshoots(
    per_candidate_overshoots: Sequence[Mapping[str, float]],
) -> dict[str, ConstraintOvershootStats]:
    """Aggregate per-candidate positive overshoots into per-constraint stats.

    For each constraint, considers ONLY strictly-positive overshoot magnitudes across
    the cycle's candidates (a non-positive or absent value is a satisfied constraint and
    contributes nothing). Emits a `ConstraintOvershootStats` per constraint that had at
    least one positive overshoot, with `n_violating` = number of violating candidates,
    `mean_overshoot` = arithmetic mean of those positive magnitudes, and `min_overshoot`
    = the smallest positive magnitude (the closest violation). Constraints with zero
    positive overshoots are omitted, so the result maps exactly the violated constraints.
    """
    logger.info("positive_constraint_overshoots(n_candidates=%d)", len(per_candidate_overshoots))
    positives: dict[str, list[float]] = {}
    for overshoots in per_candidate_overshoots:
        for name, magnitude in overshoots.items():
            if magnitude > 0.0:
                positives.setdefault(name, []).append(magnitude)

    return {
        name: ConstraintOvershootStats(
            n_violating=len(magnitudes),
            mean_overshoot=sum(magnitudes) / len(magnitudes),
            min_overshoot=min(magnitudes),
        )
        for name, magnitudes in sorted(positives.items())
    }


def _strategy_cycle_evidence(
    *,
    strategy_sha: str,
    cycle_id: CycleId,
    candidates: Sequence[CandidateCycleMetrics],
) -> StrategyCycleEvidence:
    """Build one content-addressed StrategyCycleEvidence for a single strategy's candidates.

    `best_objective` is the minimum objective over FEASIBLE candidates (smaller objective
    is better per §5.6) or None if no feasible candidate reported an objective.
    `best_feasibility_distance` is the minimum distance over ALL candidates (closest to
    feasible) or None if none reported one. `feasible_count` counts feasible candidates.
    """
    feasible_objectives = [
        c.objective for c in candidates if c.is_feasible and c.objective is not None
    ]
    distances = [c.feasibility_distance for c in candidates if c.feasibility_distance is not None]
    overshoots = positive_constraint_overshoots(
        [c.constraint_overshoots for c in candidates]
    )

    evidence = StrategyCycleEvidence(
        artifact_type="strategy_cycle_evidence",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        strategy_sha=strategy_sha,
        cycle_id=cycle_id,
        best_objective=min(feasible_objectives) if feasible_objectives else None,
        best_feasibility_distance=min(distances) if distances else None,
        feasible_count=sum(1 for c in candidates if c.is_feasible),
        constraint_overshoots=overshoots,
    )
    return evidence.model_copy(update={"provenance_hash": evidence.compute_hash()})


def collect_cycle_strategy_evidence(
    cycle_id: CycleId,
    candidates: Sequence[CandidateCycleMetrics],
) -> tuple[StrategyCycleEvidence, ...]:
    """Aggregate a cycle's candidate metrics into one StrategyCycleEvidence per strategy.

    Groups `candidates` by `strategy_sha` and returns one immutable, content-addressed
    `StrategyCycleEvidence` per distinct strategy, ordered by `strategy_sha` ascending so
    the producer is bit-reproducible across runs (spec 016 §5.8). Strategies with no
    candidates in this cycle simply do not appear. The returned evidence is what the
    state machine feeds to `attribute_surprise` / `attribute_reward`, and its
    `strategy_sha` is the descriptor-backfill key for `backfill_behavior_descriptor`.
    """
    logger.info(
        "collect_cycle_strategy_evidence(cycle_id=%s, n_candidates=%d)",
        cycle_id,
        len(candidates),
    )
    by_strategy: dict[str, list[CandidateCycleMetrics]] = {}
    for candidate in candidates:
        by_strategy.setdefault(candidate.strategy_sha, []).append(candidate)

    return tuple(
        _strategy_cycle_evidence(
            strategy_sha=strategy_sha,
            cycle_id=cycle_id,
            candidates=grouped,
        )
        for strategy_sha, grouped in sorted(by_strategy.items())
    )


def merge_constraint_overshoot_json(
    existing_json: str | None,
    new_overshoots: Mapping[str, ConstraintOvershootStats],
) -> str:
    """Fold new per-constraint stats into a stored constraint_overshoot_json map.

    Parses the existing `{constraint_name: ConstraintOvershootStats}` JSON (None / empty
    means no prior stats), overlays `new_overshoots` (last-write-wins per constraint —
    the latest cycle's stats supersede a stale entry for the same constraint), and
    returns canonical JSON with sorted keys so the stored value is deterministic. A
    persisted-but-unparseable map is a stored-state integrity defect and raises loudly
    (ValueError) rather than being silently discarded.
    """
    logger.info("merge_constraint_overshoot_json(n_new=%d)", len(new_overshoots))
    merged: dict[str, ConstraintOvershootStats] = {}
    if existing_json:
        parsed = json.loads(existing_json)
        if not isinstance(parsed, dict):
            raise ValueError(
                f"Stored constraint_overshoot_json must be a JSON object, got "
                f"{type(parsed).__name__}"
            )
        for name, raw in parsed.items():
            merged[name] = ConstraintOvershootStats.model_validate(raw)

    merged.update(new_overshoots)

    return json.dumps(
        {name: merged[name].model_dump() for name in sorted(merged)},
        sort_keys=True,
        separators=(",", ":"),
    )
