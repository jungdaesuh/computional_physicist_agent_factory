# test_descriptor_backfill.py — P0-3 + P2-C: descriptor backfill wiring + LOUD integrity
#
# Backfill wires extract_behavior_descriptor -> set_behavior_descriptor (previously zero
# callers, so MAP-Elites/novelty were inert). A healthy backfilled archive must select
# without raising even under enforce_behavior_descriptors=True. A persisted-but-malformed
# descriptor must raise loudly (BehaviorDescriptorCorrupt), never silently degrade.

from __future__ import annotations

import sqlite3
from collections.abc import Generator

import pytest

from factory.artifacts.strategies import StrategyKind
from factory.strategy.archive import StrategyArchive
from factory.strategy.errors import BehaviorDescriptorCorrupt
from factory.strategy.strategy_config import StrategyArchiveConfig


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    db = sqlite3.connect(":memory:")
    yield db
    db.close()


def test_backfill_populates_descriptor_and_occupies_cell(conn: sqlite3.Connection) -> None:
    """backfill_behavior_descriptor derives the descriptor from summary_md and persists it."""
    archive = StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=None,
        experiment_id=1,
        problem_id="stellarator",
    )
    sha = archive.add_strategy(
        "# Strategy\nrefine grid resolution and mesh for MHD stability with gradient gd step.",
        (),
        StrategyKind.NOVEL,
    )
    assert archive.get_occupied_cells() == set()

    descriptor = archive.backfill_behavior_descriptor(sha)
    assert len(descriptor.vector) == 3
    assert descriptor.cell_id is not None
    # The cell is now occupied — the MAP-Elites substrate is live for this strategy.
    assert archive.get_occupied_cells() == {descriptor.cell_id}


def test_select_lineages_healthy_backfilled_archive_does_not_raise(
    conn: sqlite3.Connection,
) -> None:
    """With descriptors backfilled, enforce=True selection succeeds on a healthy archive."""
    archive = StrategyArchive(
        config=StrategyArchiveConfig(enforce_behavior_descriptors=True),
        conn=conn,
        guide_llm=None,
        experiment_id=1,
        problem_id="stellarator",
    )
    sha = archive.add_strategy("# S\nrefine grid for stability.", (), StrategyKind.NOVEL)
    archive.backfill_behavior_descriptor(sha)

    # No BehaviorDescriptorMissing now that the descriptor is populated.
    assert archive.select_lineages(1) == [sha]


def test_top_k_raises_loud_on_malformed_descriptor(conn: sqlite3.Connection) -> None:
    """A persisted, unparseable behavior_descriptor_json is surfaced loudly, not masked."""
    archive = StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=None,
        experiment_id=1,
        problem_id="stellarator",
    )
    sha = archive.add_strategy("# S\nrefine grid.", (), StrategyKind.NOVEL)
    # Corrupt the stored descriptor with non-JSON bytes.
    conn.execute(
        "UPDATE strategies SET behavior_descriptor_json = ? WHERE sha = ?",
        ("{not valid json", sha),
    )
    conn.commit()

    with pytest.raises(BehaviorDescriptorCorrupt):
        archive.top_k(5)
