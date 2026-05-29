# promote.py — SQLite all-or-none candidate promotion (spec 008 §5.6) + the
# read-only candidates connection the query_db tool reads.
#
# A cycle stages candidate_<n>.json files (control-knob dicts the agent proposed
# for the chosen simulator). On a terminal, promote_atomic validates EVERY staged
# candidate (canonicalize + sanitize); if ANY fails it raises
# CandidateValidationError and nothing is enqueued (staging preserved for
# forensics). If all pass, every candidate is enqueued INSIDE the caller's open
# transaction; the caller commits, THEN wipes staging (so an interrupted commit
# leaves staging on disk for recovery). Duplicates (sha collision against an
# existing row) bump skipped_duplicate_count instead of inserting.
#
# The candidates table is genver-owned (there is no candidates table elsewhere in
# the ledger). It is the table the read-only query_db tool exposes to the agent.

from __future__ import annotations

import logging
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from factory.genver.canonicalize import (
    candidate_sha256,
    is_candidate_filename,
    load_validate_canonicalize,
)
from factory.genver.errors import CandidateValidationError, RollbackFailed, StagingPromoteRaced

logger = logging.getLogger("factory.genver.promote")

# Candidate boundary JSON is small (a control-knob dict); cap the read so a
# pathological staged file cannot exhaust memory before validation.
_CANDIDATE_READ_CAP = 256 * 1024

_CANDIDATES_DDL = """
CREATE TABLE IF NOT EXISTS candidates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256          TEXT NOT NULL,
    experiment_id   INTEGER NOT NULL,
    problem         TEXT NOT NULL,
    cycle_id        INTEGER NOT NULL,
    model           TEXT NOT NULL,
    seed            INTEGER NOT NULL,
    model_route     TEXT NOT NULL,
    operator_family TEXT,
    boundary_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(sha256, experiment_id)
);
"""


@dataclass(frozen=True)
class PromotionResult:
    """What promote_atomic returns to the loop (spec 008 §3).

    ``staging_dir`` is PRESERVED on return — the caller wipes it ONLY after a
    successful ``conn.commit()``. ``skipped_invalid_count`` is always 0 here:
    invalid candidates arrive via a raised ``CandidateValidationError`` (the
    all-or-none rule), which the caller catches and records.
    """

    inserted_ids: tuple[int, ...]
    inserted_shas: tuple[str, ...]
    skipped_duplicate_count: int
    skipped_invalid_count: int
    staging_dir: Path


def connect_candidates_db(db_path: Path) -> sqlite3.Connection:
    """Open (and bootstrap) the writable candidates SQLite ledger.

    Used by promote_atomic's caller to open the transaction the candidates are
    enqueued inside. The schema is created idempotently so a fresh runs/ tree
    works on first promotion.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute(_CANDIDATES_DDL)
    conn.commit()
    return conn


def open_readonly_candidates_db(db_path: Path) -> sqlite3.Connection:
    """Open the candidates ledger READ-ONLY for the query_db tool.

    Uses SQLite's ``mode=ro`` URI so the agent's SELECT/WITH/EXPLAIN can never
    mutate the ledger even if the SQL guard were bypassed (defense in depth). The
    schema is bootstrapped first (via a separate writable handle) so a brand-new
    cycle can still answer ``SELECT ... FROM candidates`` returning zero rows
    rather than "no such table".
    """
    connect_candidates_db(db_path).close()
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def enqueue_candidate(
    conn: sqlite3.Connection,
    *,
    sha256: str,
    experiment_id: int,
    problem: str,
    cycle_id: int,
    model: str,
    seed: int,
    model_route: str,
    operator_family: str | None,
    boundary_json: str,
) -> int | None:
    """Insert one validated candidate inside the caller's transaction.

    Returns the new row id, or ``None`` when the candidate is a duplicate
    (``(sha256, experiment_id)`` already present) — the caller bumps
    ``skipped_duplicate_count``. Does NOT commit; the caller owns the txn.
    """
    cursor = conn.execute(
        "SELECT 1 FROM candidates WHERE sha256 = ? AND experiment_id = ?",
        (sha256, experiment_id),
    )
    if cursor.fetchone() is not None:
        return None
    cursor = conn.execute(
        """
        INSERT INTO candidates
            (sha256, experiment_id, problem, cycle_id, model, seed,
             model_route, operator_family, boundary_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            sha256,
            experiment_id,
            problem,
            cycle_id,
            model,
            seed,
            model_route,
            operator_family,
            boundary_json,
        ),
    )
    return int(cursor.lastrowid) if cursor.lastrowid is not None else None


def _staged_candidate_files(staging_dir: Path) -> list[Path]:
    if not staging_dir.is_dir():
        return []
    return sorted(
        p for p in staging_dir.iterdir() if p.is_file() and is_candidate_filename(p.name)
    )


def promote_atomic(
    *,
    conn: sqlite3.Connection,
    staging_dir: Path,
    experiment_id: int,
    problem: str,
    cycle_id: int,
    model: str,
) -> PromotionResult:
    """Validate every staged candidate then atomically enqueue (all-or-none).

    Workflow (spec 008 §5.6):
      * Collect every ``candidate_<n>.json`` in ``staging_dir``.
      * Canonicalize + sanitize each. If ANY fails, raise
        ``CandidateValidationError`` listing all failures — NOTHING is enqueued,
        staging is preserved, the caller records
        ``error_type=candidate_validation_failed``.
      * Otherwise enqueue every boundary inside the caller's transaction;
        sha-collision duplicates bump ``skipped_duplicate_count``.
      * Staging is PRESERVED on return — the caller invokes ``wipe_staging`` on
        ``PromotionResult.staging_dir`` ONLY after ``conn.commit()`` succeeds.

    Raises ``StagingPromoteRaced`` if a staged file vanishes between the listing
    and the read (another process touched the staging dir — a bug, not a runtime).
    """
    staged = _staged_candidate_files(staging_dir)

    # Phase 1: validate ALL before mutating the DB (all-or-none atomicity).
    validated: list[tuple[str, str]] = []  # (sha256, canonical_json)
    failures: list[str] = []
    seeds_by_sha: dict[str, int] = {}
    families_by_sha: dict[str, str | None] = {}
    for path in staged:
        try:
            raw = path.read_text(encoding="utf-8")[:_CANDIDATE_READ_CAP]
        except FileNotFoundError as exc:
            raise StagingPromoteRaced(
                f"staged candidate {path.name} vanished during promotion"
            ) from exc
        try:
            canonical, sha = load_validate_canonicalize(path.name, raw)
        except CandidateValidationError as exc:
            failures.extend(exc.failures)
            continue
        import json as _json

        validated.append((sha, _json.dumps(canonical, sort_keys=True, separators=(",", ":"))))
        seeds_by_sha[sha] = cycle_id * 1000 + len(validated) - 1
        families_by_sha[sha] = _read_operator_family(path)

    if failures:
        # All-or-none: a single invalid candidate blocks the whole promotion.
        raise CandidateValidationError(tuple(failures))

    # Phase 2: enqueue all validated candidates inside the caller's open txn.
    inserted_ids: list[int] = []
    inserted_shas: list[str] = []
    skipped_duplicate = 0
    for sha, canonical_json in validated:
        seed = seeds_by_sha[sha]
        row_id = enqueue_candidate(
            conn,
            sha256=sha,
            experiment_id=experiment_id,
            problem=problem,
            cycle_id=cycle_id,
            model=model,
            seed=seed,
            model_route=f"genver/{model}/{cycle_id}",
            operator_family=families_by_sha[sha],
            boundary_json=canonical_json,
        )
        if row_id is None:
            skipped_duplicate += 1
        else:
            inserted_ids.append(row_id)
            inserted_shas.append(sha)

    return PromotionResult(
        inserted_ids=tuple(inserted_ids),
        inserted_shas=tuple(inserted_shas),
        skipped_duplicate_count=skipped_duplicate,
        skipped_invalid_count=0,
        staging_dir=staging_dir,
    )


def _read_operator_family(candidate_path: Path) -> str | None:
    """Read the optional ``candidate_<n>.operator_family`` sidecar (one line)."""
    sidecar = candidate_path.with_suffix(".operator_family")
    if not sidecar.is_file():
        return None
    return sidecar.read_text(encoding="utf-8").strip() or None


def wipe_staging(staging_dir: Path) -> None:
    """Delete the staging dir tree. Caller invokes ONLY after conn.commit().

    Raises ``RollbackFailed`` on a filesystem error (the cycle is durably
    recorded but staging artifacts leak — operator alert).
    """
    if not staging_dir.exists():
        return
    try:
        shutil.rmtree(staging_dir)
    except OSError as exc:
        raise RollbackFailed(
            f"wipe_staging failed for {staging_dir} after commit: {exc}"
        ) from exc


def boundary_sha256_for(boundary: dict[str, object]) -> str:
    """Public helper: canonical sha256 of a candidate (for tests / dedup probes)."""
    from factory.genver.canonicalize import canonicalize_candidate

    return candidate_sha256(canonicalize_candidate(boundary))


__all__ = [
    "PromotionResult",
    "boundary_sha256_for",
    "connect_candidates_db",
    "enqueue_candidate",
    "open_readonly_candidates_db",
    "promote_atomic",
    "wipe_staging",
]
