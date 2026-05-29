# transfer.py — Priors Transfer between Strategy Archives
#
# This file implements the priors transfer logic, enabling cross-run transfer
# of successful strategies from previous problem runs into a new archive.
#
# Use cases:
# 1. Loading top strategies from a historical problem_id to seed a new experiment.

from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger("factory.strategy.transfer")


def transfer_priors_from(
    conn: sqlite3.Connection,
    dest_experiment_id: int,
    source_experiment_id: int,
    k: int,
) -> None:
    """Import the top-K strategies from a sibling experiment, identified by id.

    Spec 016 §5.7: imports the top-K (by `reward_ema` DESC, `feasible_count` DESC,
    `sha` ASC) strategies of `source_experiment_id` into `dest_experiment_id`. Each
    imported row keeps the same content-addressed `summary_md`/`sha`, prefixes
    `provenance` with `transferred_from_exp_<source_experiment_id>`, and resets
    `reward_ema`/`surprise_ema`/`feasibility_distance_ema`/`feasible_count`/`visits`/
    `behavior_descriptor` to NULL/0 so the importing experiment starts each lineage with
    a clean slate. `INSERT OR IGNORE` dedups against an already-present identical
    strategy; edges are NOT transferred (a transferred strategy is a fresh root).

    Args:
        conn: SQLite connection to the strategy archive database.
        dest_experiment_id: The target experiment ID to copy strategies into.
        source_experiment_id: The source experiment ID (a sibling problem) to copy from.
        k: The maximum number of top strategies to transfer.
    """
    logger.info(
        "transfer_priors_from(dest_experiment_id=%d, source_experiment_id=%d, k=%d)",
        dest_experiment_id,
        source_experiment_id,
        k,
    )

    cursor = conn.cursor()
    rows = cursor.execute(
        """
        SELECT sha, summary_md, kind, summary
          FROM strategies
         WHERE experiment_id = ?
           AND reward_ema IS NOT NULL
         ORDER BY reward_ema DESC, feasible_count DESC, sha ASC
         LIMIT ?
        """,
        (source_experiment_id, k),
    ).fetchall()

    for sha, summary_md, kind, summary in rows:
        cursor.execute(
            """
            INSERT OR IGNORE INTO strategies (
                sha, experiment_id, summary, summary_md, kind, provenance,
                reward_ema, surprise_ema, feasibility_distance_ema,
                feasible_count, visits, behavior_descriptor_json,
                constraint_overshoot_json
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, 0, NULL, NULL)
            """,
            (
                sha,
                dest_experiment_id,
                summary,
                summary_md,
                kind,
                f"transferred_from_exp_{source_experiment_id}",
            ),
        )
    conn.commit()
    logger.info("Transferred %d strategies successfully", len(rows))
