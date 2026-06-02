# test_transfer.py — Unit tests for priors transfer logic
#
# Verifies copying top-K strategies by problem ID across experiments.

from __future__ import annotations

import sqlite3
from collections.abc import Generator

import pytest

from factory.strategy.archive import StrategyArchive
from factory.strategy.strategy_config import StrategyArchiveConfig
from factory.strategy.transfer import transfer_priors_from


@pytest.fixture
def db_conn() -> Generator[sqlite3.Connection, None, None]:
    """Provide a clean in-memory SQLite database connection with experiments schema."""
    conn = sqlite3.connect(":memory:")
    cursor = conn.cursor()
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS experiments (id INTEGER PRIMARY KEY, problem_id TEXT)"
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS strategies (
            sha TEXT NOT NULL,
            experiment_id INTEGER NOT NULL,
            summary TEXT,
            summary_md TEXT,
            kind TEXT,
            provenance TEXT,
            reward_ema REAL,
            surprise_ema REAL,
            feasibility_distance_ema REAL,
            feasible_count INTEGER,
            visits INTEGER,
            behavior_descriptor_json TEXT,
            constraint_overshoot_json TEXT,
            PRIMARY KEY (sha, experiment_id)
        )
        """
    )
    conn.commit()
    yield conn
    conn.close()


def test_transfer_priors_from_success(db_conn: sqlite3.Connection) -> None:
    """Verify that strategies are copied correctly and metrics are zeroed/NULL."""
    cursor = db_conn.cursor()

    # Create source experiment and target experiment
    cursor.execute("INSERT INTO experiments (id, problem_id) VALUES (1, 'stellarator-mhd')")
    cursor.execute("INSERT INTO experiments (id, problem_id) VALUES (2, 'stellarator-quasi')")

    # Insert strategy into source experiment
    cursor.execute(
        """
        INSERT INTO strategies (
            sha, experiment_id, summary, summary_md, kind, provenance,
            reward_ema, feasible_count, visits
        )
        VALUES ('shaA', 1, 'Summary A', 'Summary MD A', 'novel', 'agent_authored', 0.9, 5, 2)
        """
    )
    db_conn.commit()

    # Transfer from source experiment 1 (by id, per spec §3/§5.7) to experiment 2
    transfer_priors_from(db_conn, dest_experiment_id=2, source_experiment_id=1, k=5)

    # Check that strategy was copied to experiment 2
    row = cursor.execute(
        "SELECT sha, experiment_id, provenance, reward_ema FROM strategies WHERE experiment_id = 2"
    ).fetchone()
    assert row is not None
    assert row[0] == "shaA"
    assert row[1] == 2
    assert row[2] == "transferred_from_exp_1"
    assert row[3] is None  # Reward EMA is zeroed/NULL


def test_archive_transfer_priors_carries_top_k_through_public_method() -> None:
    """StrategyArchive.transfer_priors_from imports the top-K sibling priors with reset EMAs.

    The bare ``transfer_priors_from`` SQL is covered above; this drives the PUBLIC archive
    method end-to-end (the path production takes when ``config.cross_run_transfer_k > 0``) over
    the REAL archive schema, exercising the top-K ``LIMIT`` + ``reward_ema``-DESC ordering the
    single-row test cannot.
    """
    conn = sqlite3.connect(":memory:")
    try:
        source = StrategyArchive(
            config=StrategyArchiveConfig.phase_b(),
            conn=conn,
            guide_llm=None,
            experiment_id=1,
            problem_id="source-run",
        )
        # Only ``reward_ema``-non-NULL rows are eligible to transfer; seed three rewarded
        # lineages with distinct rewards so the top-K cut is observable.
        for sha, reward in (("shaHi", 0.9), ("shaMid", 0.5), ("shaLo", 0.1)):
            source.conn.execute(
                """INSERT INTO strategies
                       (sha, experiment_id, summary, summary_md, kind, provenance,
                        reward_ema, feasible_count, visits)
                   VALUES (?, 1, ?, ?, 'novel', 'agent_authored', ?, 1, 1)""",
                (sha, f"summary {sha}", f"# {sha}", reward),
            )
        conn.commit()

        dest = StrategyArchive(
            config=StrategyArchiveConfig.phase_b(),
            conn=conn,
            guide_llm=None,
            experiment_id=2,
            problem_id="dest-run",
        )
        dest.transfer_priors_from(source_experiment_id=1, k=2)

        imported = conn.execute(
            "SELECT sha, provenance, reward_ema FROM strategies WHERE experiment_id = 2"
        ).fetchall()
        # Only the top-2 by reward_ema DESC cross over; the lowest-reward lineage is left behind.
        assert {row[0] for row in imported} == {"shaHi", "shaMid"}
        # Each imported lineage starts cold: provenance prefixed, reward EMA reset to NULL.
        for _sha, provenance, reward_ema in imported:
            assert provenance == "transferred_from_exp_1"
            assert reward_ema is None
    finally:
        conn.close()
