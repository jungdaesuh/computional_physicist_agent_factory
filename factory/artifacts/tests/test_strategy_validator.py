# test_strategy_validator.py — Strategy.parent_shas ↔ kind invariant (spec 002 §6)
#
# Spec §6 lists "parent_shas empty for kind=mutate" as an ArtifactValidationError
# trigger. The validator enforces: novel/library => 0 parents, mutate => exactly 1,
# crossover => >= 2. Proves both the loud-reject and the accept paths.

from __future__ import annotations

import pytest

from factory.artifacts.api import Strategy, StrategyKind
from factory.artifacts.core import ArtifactValidationError

_BASE: dict[str, object] = {
    "artifact_type": "Strategy",
    "created_at": "2026-05-23T12:00:00Z",
    "provenance_hash": "a" * 64,
    "sha": "b" * 64,
    "summary_md": "strategy",
    "reward_ema": None,
    "surprise_ema": None,
    "feasibility_distance_ema": None,
    "feasible_count": 0,
    "visits": 0,
    "behavior_descriptor": {"vector": [], "cell_id": None},
    "provenance": "agent_authored",
}


def _strategy(kind: str, parents: tuple[str, ...]) -> Strategy:
    return Strategy.model_validate({**_BASE, "kind": kind, "parent_shas": list(parents)})


@pytest.mark.parametrize(
    "kind,parents",
    [
        (StrategyKind.NOVEL, ()),
        (StrategyKind.LIBRARY, ()),
        (StrategyKind.MUTATE, ("c" * 64,)),
        (StrategyKind.CROSSOVER, ("c" * 64, "d" * 64)),
        (StrategyKind.CROSSOVER, ("c" * 64, "d" * 64, "e" * 64)),
    ],
)
def test_valid_kind_parent_arity_accepted(kind: StrategyKind, parents: tuple[str, ...]) -> None:
    """Each kind accepts its legal parent arity."""
    strategy = _strategy(kind.value, parents)
    assert strategy.kind is kind
    assert len(strategy.parent_shas) == len(parents)


@pytest.mark.parametrize(
    "kind,parents,match",
    [
        (StrategyKind.MUTATE, (), "mutate requires exactly one"),
        (StrategyKind.MUTATE, ("c" * 64, "d" * 64), "mutate requires exactly one"),
        (StrategyKind.CROSSOVER, (), "crossover requires two or more"),
        (StrategyKind.CROSSOVER, ("c" * 64,), "crossover requires two or more"),
        (StrategyKind.NOVEL, ("c" * 64,), "novel requires zero"),
        (StrategyKind.LIBRARY, ("c" * 64,), "library requires zero"),
    ],
)
def test_illegal_kind_parent_arity_raises(
    kind: StrategyKind, parents: tuple[str, ...], match: str
) -> None:
    """An illegal kind↔parent arity raises ArtifactValidationError loudly."""
    with pytest.raises(ArtifactValidationError, match=match):
        _strategy(kind.value, parents)
