# migration.py — Strategy Archive (spec 016) SQLite schema migration.
#
# NOTE: the Evidence Ledger (spec 012) is PHASE-A PINNED — it has NO migration path
# (a version mismatch is refused at open; a Phase B change routes through
# export→upgrade→restore, runbook §2.10). The only migration that lives here is the
# Strategy Archive's, a cross-spec seam imported by factory.strategy.archive.
#
# Use cases:
# 1. Migrating StrategyArchive schema to PRIMARY KEY (sha, experiment_id)
#    and adding problem_id column to experiments table.

from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger("factory.ledger.migration")


def migrate_strategy_archive(conn: sqlite3.Connection) -> None:
    """Migrate the Strategy Archive database schema to support multi-experiment keys.

    Updates the strategies table primary key to (sha, experiment_id) and adds
    problem_id to experiments table if not present.
    """
    logger.info("migrate_strategy_archive called")
    cursor = conn.cursor()

    # 1. Migrate experiments table (add problem_id)
    try:
        cursor.execute("ALTER TABLE experiments ADD COLUMN problem_id TEXT;")
        conn.commit()
        logger.info("Added problem_id column to experiments table.")
    except sqlite3.OperationalError:
        # Already exists
        pass

    # 2. Check if strategies primary key is only 'sha'
    # In SQLite, we can inspect table_info
    table_info = cursor.execute("PRAGMA table_info(strategies);").fetchall()
    # Find columns that are part of the primary key
    pk_cols = [row[1] for row in table_info if row[5] > 0]

    if len(pk_cols) == 1 and pk_cols[0] == "sha":
        logger.info("Migrating strategies table primary key to (sha, experiment_id)")

        # We need to recreate the table.
        # Rename old table
        cursor.execute("ALTER TABLE strategies RENAME TO strategies_old;")

        # Create new strategies table with compound primary key
        cursor.execute("""
            CREATE TABLE strategies (
                sha                         TEXT NOT NULL,
                experiment_id               INTEGER NOT NULL REFERENCES experiments(id),
                summary                     TEXT NOT NULL,
                summary_md                  TEXT NOT NULL,
                kind                        TEXT NOT NULL,
                provenance                  TEXT NOT NULL,
                reward_ema                  REAL,
                surprise_ema                REAL,
                feasibility_distance_ema    REAL,
                feasible_count              INTEGER NOT NULL DEFAULT 0,
                visits                      INTEGER NOT NULL DEFAULT 0,
                behavior_descriptor_json    TEXT,
                constraint_overshoot_json   TEXT,
                summary_evidence_version    INTEGER NOT NULL DEFAULT 0,
                summary_at_version          INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (sha, experiment_id)
            );
        """)

        # Get columns of strategies_old
        cursor.execute("PRAGMA table_info(strategies_old);")
        old_cols = {row[1] for row in cursor.fetchall()}

        col_selects = []
        col_selects.append("sha")
        col_selects.append("experiment_id" if "experiment_id" in old_cols else "1 AS experiment_id")
        col_selects.append("summary" if "summary" in old_cols else "'Legacy Strategy' AS summary")
        col_selects.append(
            "summary_md"
            if "summary_md" in old_cols
            else "'Legacy Strategy Description' AS summary_md"
        )
        col_selects.append("kind" if "kind" in old_cols else "'novel' AS kind")
        col_selects.append("provenance" if "provenance" in old_cols else "'legacy' AS provenance")

        for col in ["reward_ema", "surprise_ema", "feasibility_distance_ema"]:
            col_selects.append(col if col in old_cols else f"NULL AS {col}")
        for col in ["feasible_count", "visits"]:
            col_selects.append(col if col in old_cols else f"0 AS {col}")
        for col in ["behavior_descriptor_json", "constraint_overshoot_json"]:
            col_selects.append(col if col in old_cols else f"NULL AS {col}")

        select_clause = ", ".join(col_selects)

        cursor.execute(f"""
            INSERT INTO strategies (
                sha, experiment_id, summary, summary_md, kind, provenance,
                reward_ema, surprise_ema, feasibility_distance_ema,
                feasible_count, visits, behavior_descriptor_json, constraint_overshoot_json
            )
            SELECT {select_clause}
            FROM strategies_old;
        """)

        # Drop old table
        cursor.execute("DROP TABLE strategies_old;")
        conn.commit()
        logger.info("Successfully migrated strategies table primary key.")
