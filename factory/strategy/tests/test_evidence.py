# test_evidence.py — P0-4: the StrategyCycleEvidence producer (evidence.py)
#
# Covers collect_cycle_strategy_evidence (group + aggregate), positive_constraint_overshoots
# (positive-only stats), and merge_constraint_overshoot_json (deterministic fold).

from __future__ import annotations

import json

import pytest

from factory.artifacts.core import CycleId
from factory.artifacts.strategies import ConstraintOvershootStats
from factory.strategy.evidence import (
    CandidateCycleMetrics,
    collect_cycle_strategy_evidence,
    merge_constraint_overshoot_json,
    positive_constraint_overshoots,
)


def test_positive_constraint_overshoots_counts_only_positive() -> None:
    """Only strictly-positive magnitudes count; satisfied constraints are omitted."""
    stats = positive_constraint_overshoots(
        [
            {"aspect": 0.4, "iota": 0.0},
            {"aspect": 0.2},
            {"iota": -1.0},
        ]
    )
    assert set(stats) == {"aspect"}
    assert stats["aspect"].n_violating == 2
    assert stats["aspect"].mean_overshoot == pytest.approx(0.3)
    assert stats["aspect"].min_overshoot == 0.2


def test_collect_groups_by_strategy_and_aggregates() -> None:
    """One StrategyCycleEvidence per strategy: best feasible objective, min distance, counts."""
    candidates = [
        CandidateCycleMetrics("shaB", objective=-1.0, feasibility_distance=0.3, is_feasible=True),
        CandidateCycleMetrics("shaA", objective=-2.0, feasibility_distance=0.5, is_feasible=True),
        CandidateCycleMetrics(
            "shaA",
            objective=-0.5,
            feasibility_distance=0.1,
            is_feasible=False,
            constraint_overshoots={"aspect": 0.7},
        ),
    ]
    evidence = collect_cycle_strategy_evidence(CycleId("cycle-1"), candidates)

    # Deterministic ordering by strategy_sha ascending (spec §5.8).
    assert [e.strategy_sha for e in evidence] == ["shaA", "shaB"]

    sha_a = evidence[0]
    # best_objective is the min over FEASIBLE candidates only (-2.0, not -0.5).
    assert sha_a.best_objective == -2.0
    # best_feasibility_distance is the min over ALL candidates (0.1).
    assert sha_a.best_feasibility_distance == 0.1
    assert sha_a.feasible_count == 1
    assert sha_a.constraint_overshoots["aspect"].n_violating == 1
    # Content-addressed: provenance_hash is finalized to its own content hash.
    assert sha_a.provenance_hash == sha_a.compute_hash()


def test_collect_no_feasible_objective_is_none() -> None:
    """A strategy with no feasible candidate reports best_objective=None."""
    candidates = [
        CandidateCycleMetrics("shaX", objective=-1.0, feasibility_distance=0.9, is_feasible=False),
    ]
    evidence = collect_cycle_strategy_evidence(CycleId("cycle-2"), candidates)
    assert evidence[0].best_objective is None
    assert evidence[0].best_feasibility_distance == 0.9
    assert evidence[0].feasible_count == 0


def test_merge_constraint_overshoot_json_folds_and_supersedes() -> None:
    """New stats overlay existing per-constraint entries; keys stay sorted/deterministic."""
    existing = json.dumps(
        {
            "aspect": {"n_violating": 1, "mean_overshoot": 0.5, "min_overshoot": 0.5},
            "iota": {"n_violating": 2, "mean_overshoot": 0.2, "min_overshoot": 0.1},
        }
    )
    merged = merge_constraint_overshoot_json(
        existing,
        {"aspect": ConstraintOvershootStats(n_violating=3, mean_overshoot=0.9, min_overshoot=0.4)},
    )
    parsed = json.loads(merged)
    # aspect superseded by the new stats; iota preserved.
    assert parsed["aspect"]["n_violating"] == 3
    assert parsed["iota"]["n_violating"] == 2
    # Deterministic sorted key order.
    assert list(parsed.keys()) == ["aspect", "iota"]


def test_merge_constraint_overshoot_json_from_empty() -> None:
    """None existing JSON yields exactly the new stats."""
    merged = merge_constraint_overshoot_json(
        None,
        {"aspect": ConstraintOvershootStats(n_violating=1, mean_overshoot=0.5, min_overshoot=0.5)},
    )
    assert json.loads(merged) == {
        "aspect": {"n_violating": 1, "mean_overshoot": 0.5, "min_overshoot": 0.5}
    }
