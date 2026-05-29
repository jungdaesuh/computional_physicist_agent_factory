# queries.py — SQL Audit Queries and Helper functions for the Evidence Ledger
#
# This file contains the SQLite queries and database operations for auditing
# compounding internal hallucinations, evaluating triggers, and backing up the ledger.
#
# Use cases:
# 1. Ranking entries by citation count to spot high-leverage findings (top_cited_entries).
# 2. Shortlisting high-uncertainty entries with dependent child nodes.
# 3. Querying surprise-bits × citation composites (top_high_surprise_with_dependents).
# 4. Evaluating dotted-path trigger conditions.

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import factory.ledger.triggers as triggers

if TYPE_CHECKING:
    import sqlite3


logger = logging.getLogger("factory.ledger.queries")


class UnknownTriggerCheck(Exception):
    """Raised when a relitigation trigger names a check_fn outside the allowed registry.

    Trigger check functions are derived from ledger-row data; resolving them by
    dynamic import would let whoever can write a row choose code to execute. The
    set of permissible checks is therefore a fixed, audited registry — any other
    check_fn is rejected loudly rather than imported.
    """


def run_top_cited_entries(conn: sqlite3.Connection, k: int, min_uncertainty: float) -> list[Any]:
    """Runs the top cited entries query against the DB connection."""
    logger.info("run_top_cited_entries(k=%d, min_uncertainty=%f)", k, min_uncertainty)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT e.entry_hash,
               e.hypothesis_id,
               COUNT(c.citing_hash)         AS citation_count,
               MAX(child.primary_uncertainty) AS max_downstream_uncertainty,
               e.is_stale
          FROM entries        AS e
          JOIN entry_citations AS c    ON c.cited_hash = e.entry_hash
          JOIN entries        AS child ON child.entry_hash = c.citing_hash
         WHERE e.is_stale = 0
           AND e.primary_uncertainty >= ?
         GROUP BY e.entry_hash
         ORDER BY citation_count DESC
         LIMIT ?
        """,
        (min_uncertainty, k),
    )
    return cursor.fetchall()


def run_high_uncertainty_with_dependents(
    conn: sqlite3.Connection, threshold: float, min_dependents: int
) -> list[Any]:
    """Runs the high uncertainty with dependents query."""
    logger.info(
        "run_high_uncertainty_with_dependents(threshold=%f, min_dependents=%d)",
        threshold,
        min_dependents,
    )
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT e.entry_hash,
               e.hypothesis_id,
               e.primary_uncertainty,
               COUNT(c.citing_hash) AS downstream_dependent_count,
               e.is_stale
          FROM entries        AS e
          LEFT JOIN entry_citations AS c ON c.cited_hash = e.entry_hash
         WHERE e.is_stale = 0
           AND e.primary_uncertainty >= ?
         GROUP BY e.entry_hash
        HAVING COUNT(c.citing_hash) >= ?
         ORDER BY (e.primary_uncertainty * COUNT(c.citing_hash)) DESC
        """,
        (threshold, min_dependents),
    )
    return cursor.fetchall()


def run_top_high_surprise_with_dependents(conn: sqlite3.Connection, k: int) -> list[Any]:
    """Runs the surprise x citation audit query (FIX_PLAN §26.4)."""
    logger.info("run_top_high_surprise_with_dependents(k=%d)", k)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT e.entry_hash,
               e.hypothesis_id,
               e.surprise_bits,
               COALESCE(COUNT(c.citing_hash), 0) AS downstream_citation_count,
               COALESCE(
                   e.surprise_bits * COUNT(c.citing_hash),
                   0.0
               ) AS composite_score,
               e.is_stale
          FROM entries        AS e
          LEFT JOIN entry_citations AS c ON c.cited_hash = e.entry_hash
         WHERE e.is_stale = 0
         GROUP BY e.entry_hash
         ORDER BY (e.surprise_bits IS NULL) ASC,
                  composite_score DESC
         LIMIT ?
        """,
        (k,),
    )
    return cursor.fetchall()


# A trigger check answers "is this re-litigation condition currently met?" given the
# entry under evaluation. The implementations live in `factory.ledger.triggers` and
# read live signals (catalog manifest version/container sha, surrogate training
# timestamp, domain scope) from on-disk records; the registry exists so unknown
# check_fn values are rejected rather than imported from data (code-from-data boundary).
TriggerCheck = Callable[[str, str, Path], bool]


# Fixed, audited registry of permissible relitigation check functions. Keyed by the
# exact check_fn string stored on the ledger row, mapped to the real implementation in
# `factory.ledger.triggers`. This is the ONLY resolution path — there is no dynamic
# import (code-from-data) fallback; the dotted string is the *name* of an allowed
# check, never a path the resolver imports.
_TRIGGER_CHECKS: dict[str, TriggerCheck] = {
    "factory.ledger.triggers.simulator_version_changed": triggers.simulator_version_changed,
    "factory.ledger.triggers.container_sha_changed": triggers.container_sha_changed,
    "factory.ledger.triggers.surrogate_retrained_after": triggers.surrogate_retrained_after,
    "factory.ledger.triggers.domain_scope_expanded": triggers.domain_scope_expanded,
    # Parked-for-lack-of-tooling re-entry: a catalog simulator was added that
    # supports the parked hypothesis (emitted by the state-machine terminal mapping).
    "factory.ledger.triggers.catalog_simulator_added": triggers.catalog_simulator_added,
}


def evaluate_trigger_state(
    entry_hash: str,
    trigger_index: int,
    check_fn_path: str,
    cycle_id: str,
    artifact_root: Path,
) -> bool:
    """Evaluate a relitigation trigger via the typed check registry.

    Returns whether the trigger condition is currently satisfied. Raises
    UnknownTriggerCheck if ``check_fn_path`` is not a registered check — the
    caller must surface that loudly (integrity boundary), never silently retain
    the prior state.
    """
    logger.info(
        "evaluate_trigger_state(entry_hash=%s, trigger_index=%s, check_fn_path=%s)",
        entry_hash,
        trigger_index,
        check_fn_path,
    )
    check = _TRIGGER_CHECKS.get(check_fn_path)
    if check is None:
        raise UnknownTriggerCheck(f"Unregistered relitigation check_fn: {check_fn_path!r}")
    return check(entry_hash, cycle_id, artifact_root)
