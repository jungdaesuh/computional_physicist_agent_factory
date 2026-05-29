from __future__ import annotations

import sqlite3
from collections.abc import Generator
from datetime import UTC, datetime

import pytest

from factory.artifacts.core import CycleId
from factory.artifacts.strategies import StrategyCycleEvidence, StrategyKind
from factory.strategy.api import StrategyArchive, StrategyArchiveConfig
from factory.strategy.archive import MockGuideLLM
from factory.strategy.errors import SurpriseInvariantViolation

_ZERO_HASH = "0" * 64


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    db = sqlite3.connect(":memory:")
    yield db
    db.close()


def _evidence(strategy_sha: str, *, objective: float, feasible: int) -> StrategyCycleEvidence:
    evidence = StrategyCycleEvidence(
        artifact_type="strategy_cycle_evidence",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        strategy_sha=strategy_sha,
        cycle_id=CycleId("cycle-typical"),
        best_objective=objective,
        best_feasibility_distance=0.05,
        feasible_count=feasible,
        constraint_overshoots={},
    )
    return evidence.model_copy(update={"provenance_hash": evidence.compute_hash()})


def test_config_phase_a_defaults() -> None:
    """Phase-A defaults: binary surprise, descriptors not enforced, convex weights."""
    config = StrategyArchiveConfig()
    assert config.surprise_mode == "binary"
    assert config.enforce_behavior_descriptors is False
    assert config.reward_alpha + config.surprise_beta == pytest.approx(1.0)
    with pytest.raises(SurpriseInvariantViolation):
        StrategyArchiveConfig(reward_alpha=0.8, surprise_beta=0.4)


@pytest.mark.anyio
async def test_archive_end_to_end_add_attribute_select(conn: sqlite3.Connection) -> None:
    """Add 3 strategies, attribute surprise+reward on one, select_lineages(1) returns it.

    The flagship spec 016 §7 smoke: with one strategy evaluated (high feasible reward)
    and the other two cold, the convex UCT composite must surface the evaluated SHA.
    """
    archive = StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=MockGuideLLM(bool_responses=[False] * 5 + [True] * 5),
        experiment_id=1,
        problem_id="stellarator",
    )

    sha_eval = archive.add_strategy("# Evaluated QS strategy\nrefine grid.", (), StrategyKind.NOVEL)
    archive.add_strategy("# Cold strategy A\nprobe iota.", (), StrategyKind.NOVEL)
    archive.add_strategy("# Cold strategy B\nprobe triangularity.", (), StrategyKind.NOVEL)

    evidence = _evidence(sha_eval, objective=-2.0, feasible=3)
    surprise_bits = await archive.attribute_surprise(sha_eval, evidence)
    reward = archive.attribute_reward(sha_eval, evidence)

    # Directional belief shift (prior pessimistic, posterior optimistic) is non-zero.
    assert surprise_bits > 0.0
    # Feasible cycle with best_objective=-2.0 -> reward = -(-2.0) = 2.0 (§5.6).
    assert reward == pytest.approx(2.0)

    selected = archive.select_lineages(1)
    assert selected == [sha_eval]
