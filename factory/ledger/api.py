# api.py — Evidence Ledger CRUD and SQLite Persistence Interface
#
# This file implements the durable SQLite-backed Evidence Ledger. It handles
# database connection setup, DDL schema bootstrapping, CRUD operations for
# EvidenceLedgerEntry artifacts, and dynamic trigger evaluations.
#
# Use cases:
# 1. Storing completed experiment results with full provenance.
# 2. Re-verifying artifact integrity hashes on read.
# 3. Querying prior evidence for surrogate training.
# 4. Performing re-litigation checks across entries.

from __future__ import annotations

import functools
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Concatenate, Literal, Protocol

from factory import telemetry
from factory.artifacts.api import (
    ArtifactHash,
    CouncilVerdict,
    CycleId,
    EvidenceLedgerEntry,
    EvidenceResult,
    ExperimentSpec,
    FactoryError,
    HypothesisId,
    RunReport,
    _ArtifactBase,
)
from factory.artifacts.persist import load_artifact_verified
from factory.ledger.queries import (
    evaluate_trigger_state,
    run_dissent_heavy_entries,
    run_high_uncertainty_with_dependents,
    run_saturated_hypothesis_clusters,
    run_top_cited_entries,
    run_top_high_surprise_with_dependents,
)

if TYPE_CHECKING:
    # Type-only import for the list_c5_decisions return annotation. The RUNTIME import is
    # deferred inside that method to break the state_machine <-> ledger initialization
    # cycle (factory.state_machine imports factory.ledger); C5DecisionRecord itself depends
    # only on factory.artifacts. TYPE_CHECKING is never executed at runtime, so this adds
    # no import edge to the live module graph.
    from factory.state_machine.c5_decision import C5DecisionRecord

logger = logging.getLogger("factory.ledger.api")

# Phase A pins the schema (spec 012 §2/§4.1/§6): the DDL below is version "1" and a DB
# whose schema_meta.schema_version differs is REFUSED (LedgerSchemaMismatch), not
# migrated. The canonical content is the artifact JSON (the source of truth); a schema
# change is a Phase B concern routed through export→upgrade→restore (runbook §2.10),
# never an in-place ALTER that would let the SQLite projection diverge silently.
CURRENT_SCHEMA_VERSION = "1"

# Registered ledger telemetry event names (spec 012 §3.2). Emitting any other name
# from this module is a taxonomy violation; these three are the only ones declared in
# events.py and accepted by the spec-014 aggregator.
_EVENT_ENTRY_INSERTED = "factory.ledger.entry_inserted"
_EVENT_TRIGGER_CHECK_FAILED = "factory.ledger.trigger_check_failed"
_EVENT_EVALUATE_TRIGGERS_COMPLETE = "factory.ledger.evaluate_triggers_complete"

# Canonical SQLite DDL (spec §4.1), loaded once at import. schema.sql is the SSOT;
# `_bootstrap_schema` executes it via executescript on first open.
_SCHEMA_SQL = (Path(__file__).resolve().parent / "schema.sql").read_text(encoding="utf-8")


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so a contained rename is durable across a crash (POSIX)."""
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _remove_dir_tree(path: str) -> None:
    """Remove a staging directory and its contents, tolerating prior cleanup."""
    shutil.rmtree(path, ignore_errors=True)


class _HasLock(Protocol):
    """Structural type for a host that exposes the ledger's serialization lock."""

    _lock: threading.RLock


def _serialized[HostT: _HasLock, **P, R](
    method: Callable[Concatenate[HostT, P], R],
) -> Callable[Concatenate[HostT, P], R]:
    """Serialize a connection-touching method under the host's ``_lock`` (§5.4 rule 1).

    The orchestrator runs each gate in its own per-gate-timeout worker thread (spec 003
    §5.2), so the ledger's single SQLite connection is opened ``check_same_thread=False``
    (the handle is handed off between threads). Gates run SEQUENTIALLY — never two at
    once — so this lock sees no real contention; it exists to make the cross-thread
    handoff explicit and safe (a full memory barrier + one-operation-at-a-time
    serialization) and to remain correct as defense-in-depth if the sequential
    invariant is ever violated. The lock is re-entrant (``RLock``) because public ops
    compose (``query`` → ``get_by_hash``, ``restore`` → ``insert_entry``) on one thread.

    Both ``Ledger`` and ``EvidenceLedgerReader`` expose ``_lock`` (the reader aliases the
    ledger's), so the same lock guards every access to the one connection.
    """

    @functools.wraps(method)
    def _wrapper(host: HostT, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with host._lock:
            return method(host, *args, **kwargs)

    return _wrapper


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class LedgerError(FactoryError):
    """Base exception for the ledger module."""

    pass


class LedgerWriteFailed(LedgerError):
    """Raised when SQLite insert/update operations fail."""

    pass


class LedgerCorruption(LedgerError):
    """Raised when stored provenance_hash doesn't match recomputed file hash."""

    pass


class EntryNotFound(LedgerError):
    """Raised when a queried hash has no record."""

    pass


class RelitigateCheckFailed(LedgerError):
    """Raised when a trigger condition check raises an exception."""

    pass


class DowngradedDueToStaleness(LedgerError):
    """Raised when trying to read an entry that has been marked stale."""

    pass


class LedgerSchemaMismatch(LedgerError):
    """Raised when DB schema version differs from code."""

    pass


# --------------------------------------------------------------------------
# Dataclasses
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerQuery:
    """Filter set for queries."""

    hypothesis_id: HypothesisId | None = None
    result: EvidenceResult | None = None
    simulator_id: str | None = None
    cycle_id: CycleId | None = None
    has_dissent: bool | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    include_stale: bool = False
    limit: int = 100
    order_by: Literal["created_at_desc", "created_at_asc", "citation_count_desc"] = (
        "created_at_desc"
    )


@dataclass(frozen=True)
class AuditTopCited:
    """Citation audit result row."""

    entry_hash: ArtifactHash
    hypothesis_id: HypothesisId
    citation_count: int
    max_downstream_uncertainty: float
    is_stale: bool


@dataclass(frozen=True)
class AuditHighUncertainty:
    """Uncertainty audit result row."""

    entry_hash: ArtifactHash
    hypothesis_id: HypothesisId
    primary_uncertainty: float
    downstream_dependent_count: int
    is_stale: bool


@dataclass(frozen=True)
class AuditHighSurprise:
    """Surprise audit result row."""

    entry_hash: ArtifactHash
    hypothesis_id: HypothesisId
    surprise_bits: float | None
    downstream_citation_count: int
    composite_score: float
    is_stale: bool


@dataclass(frozen=True)
class SaturatedCluster:
    """C5 gap-cluster saturation row (GC.3 — "retire saturated gap-clusters").

    One per hypothesis whose non-stale entries are SATURATED: at least
    ``min_attempts`` attempts, a ``negative_fraction`` (results in
    {falsified, inconclusive}) at or above the threshold, and a
    ``mean_surprise_bits`` (NULL surprise counted as 0.0) at or below the cap.
    The thresholds are caller-supplied — calibration-pending per
    docs/specs/003-state-machine.md §9; this row reports the measured cluster
    state, it does not itself decide to retire.
    """

    hypothesis_id: HypothesisId
    attempt_count: int
    negative_fraction: float
    mean_surprise_bits: float


@dataclass(frozen=True)
class RetiredCluster:
    """A gap-cluster the C5 council retired (SPEC §3.3 — "retire saturated gap-clusters").

    Durable record of one ``Retire-cluster:`` directive the C5 scheduler applied: the
    council named this ``hypothesis_id`` (the SAME axis the G0 dedup pre-check keys on via
    ``gap_hypothesis_fingerprint`` — ``entries.hypothesis_id``), so a re-entering hypothesis
    whose fingerprint equals it is SUPPRESSED at G0 unless a relitigation trigger revives it.
    ``decision_record_hash`` links the retirement to the ``C5DecisionRecord`` that applied it
    (audit provenance); ``retired_at`` is that decision's timestamp.
    """

    hypothesis_id: HypothesisId
    decision_record_hash: ArtifactHash
    retired_at: datetime


@dataclass(frozen=True)
class DissentHeavyEntry:
    """C5 dissent-heavy entry row (GC.6 — preserved-dissent shortlist).

    A non-stale entry whose ``has_dissent_flag`` is set (a referenced
    CouncilVerdict preserved a dissent). Feeds the "dissent-heavy verdicts" line
    of the C5 program-direction context document (spec 003 §5.5 step 3).
    """

    entry_hash: ArtifactHash
    hypothesis_id: HypothesisId
    primary_uncertainty: float


@dataclass(frozen=True)
class TriggerEvaluationReport:
    """Result of running a trigger evaluation."""

    entry_hash: ArtifactHash
    trigger_index: int
    condition: str
    previous_state: bool
    new_state: bool
    error: str | None = None


@dataclass(frozen=True)
class TrainingDataQuery:
    """Filter query for surrogate model training data."""

    observable: str
    simulator_id: str | None = None
    min_seeds: int = 1
    include_stale: bool = False
    created_after: datetime | None = None
    limit: int = 10_000


@dataclass(frozen=True)
class LedgerTrainingRow:
    """Minimal record for surrogate model consumption."""

    hypothesis_id: HypothesisId
    feature_vector: Sequence[float]
    true_value: float
    uncertainty: float
    provenance_hash: ArtifactHash


# --------------------------------------------------------------------------
# EvidenceLedgerReader
# --------------------------------------------------------------------------


class EvidenceLedgerReader:
    """Read-only interface wrapper for spec 010 (surrogates)."""

    def __init__(self, ledger: Ledger) -> None:
        logger.debug("EvidenceLedgerReader.__init__")
        self._ledger = ledger
        # Alias the wrapped ledger's lock so @_serialized guards this reader's direct
        # connection access (it reaches into self._ledger._conn) with the SAME lock the
        # Ledger uses — one lock per connection, never two.
        self._lock = ledger._lock

    @_serialized
    def query_observable(self, q: TrainingDataQuery) -> Sequence[LedgerTrainingRow]:
        """Return surrogate training rows for ``q.observable`` (spec 012 §3).

        Each row's ``feature_vector`` is built from the row's *originating*
        ``ExperimentSpec`` via the SSOT extractor ``factory.surrogate.features.
        extract_features`` (dim-4, FEATURE_SCHEMA) — never a fabricated constant — so
        ledger training rows and the G3 inference vector share one schema. ``true_value``
        is the observable's reported point estimate (``UncertaintyBlock.point_estimate``).

        Filtering: the SQL restricts by ``simulator_id`` / ``created_after`` /
        ``include_stale`` (stale excluded by default — the surrogate MUST honor it),
        then each candidate is admitted only if its originating ExperimentSpec has
        ``success_metric == q.observable`` and at least ``q.min_seeds`` seeds. Without
        the observable filter the surrogate for one observable would train on rows from
        unrelated observables (silent poisoning).

        Provenance is re-verified on read (delegates to ``Ledger.get_by_hash``); any row
        whose artifact JSON fails verification raises ``LedgerCorruption`` — the
        surrogate fails loud rather than training on poisoned data.
        """
        logger.debug("query_observable(q=%s)", q)
        # Deferred import (repo pattern, cf. state_machine/gates.py): `factory.surrogate`
        # imports `factory.ledger`, so importing the surrogate SSOT extractor at module
        # scope would form an import cycle. The leaf `features` module itself only
        # depends on `factory.artifacts`; resolving it here (after both packages are
        # initialized) is cycle-free and is NOT a dynamic `import()`.
        from factory.surrogate.features import extract_features

        cursor = self._ledger._conn.cursor()
        sql = "SELECT entry_hash FROM entries WHERE 1=1"
        params: list[Any] = []
        if not q.include_stale:
            sql += " AND is_stale = 0"
        if q.simulator_id:
            sql += " AND simulator_id = ?"
            params.append(q.simulator_id)
        if q.created_after:
            sql += " AND created_at >= ?"
            params.append(q.created_after.isoformat())
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(q.limit)

        cursor.execute(sql, params)
        candidate_hashes = [r[0] for r in cursor.fetchall()]

        results: list[LedgerTrainingRow] = []
        for entry_hash in candidate_hashes:
            # Re-verify provenance on read (fail loud on poisoned data, spec 012 §3).
            try:
                entry = self._ledger.get_by_hash(
                    ArtifactHash(entry_hash), allow_stale=q.include_stale
                )
            except DowngradedDueToStaleness:
                continue
            except (LedgerCorruption, EntryNotFound):
                raise
            except Exception as exc:  # noqa: BLE001 — any read failure is corruption here
                raise LedgerCorruption(
                    f"Failed to read training row {entry_hash}: {exc}"
                ) from exc

            # The entry belongs to this observable iff its reported metric IS the
            # observable. This is the SSOT linkage (entry.uncertainty.metric_name is
            # the observable the finding measured); a same-hypothesis entry for a
            # different metric is not a training row for q.observable.
            if entry.uncertainty.metric_name != q.observable:
                continue

            spec = self._ledger._resolve_experiment_spec(entry, q.observable)
            if spec is None:
                # No originating ExperimentSpec for this observable — not a row for q.
                continue
            if len(spec.seed_set) < q.min_seeds:
                continue

            feature_vector = extract_features(spec)
            results.append(
                LedgerTrainingRow(
                    hypothesis_id=entry.hypothesis_id,
                    feature_vector=feature_vector.values,
                    true_value=entry.uncertainty.point_estimate,
                    uncertainty=abs(entry.uncertainty.ci_upper - entry.uncertainty.ci_lower)
                    / 2.0,
                    provenance_hash=entry.provenance_hash,
                )
            )

        return results


# --------------------------------------------------------------------------
# Main Ledger Class
# --------------------------------------------------------------------------


class Ledger:
    """The Evidence Ledger store class."""

    def __init__(
        self,
        db_path: Path | str = Path("runs/ledger.db"),
        cycle_id: CycleId | None = None,
        artifact_root: Path = Path("runs"),
        mock_mode: bool = False,
        verify_on_read: bool = True,
        query_only: bool = False,
    ) -> None:
        logger.debug(
            "Ledger.__init__(db_path=%s, cycle_id=%s, mock_mode=%s, query_only=%s)",
            db_path,
            cycle_id,
            mock_mode,
            query_only,
        )
        self._db_path = ":memory:" if mock_mode else db_path
        self._cycle_id = cycle_id or CycleId("cycle-default")
        self._artifact_root = artifact_root
        self._verify_on_read = verify_on_read
        # Serializes every access to the single SQLite connection. The orchestrator
        # runs each gate in its own per-gate-timeout worker thread (spec 003 §5.2) and
        # the connection is opened check_same_thread=False, so the handle is touched
        # from different threads across a cycle; gates are SEQUENTIAL, so this lock
        # enforces spec 012 §5.4 rule 1 ("exactly one writer at any moment") rather
        # than arbitrating real concurrency. Re-entrant: public ops compose on one
        # thread (query → get_by_hash). See @_serialized.
        self._lock = threading.RLock()
        # Concurrency rule 2 (spec 012 §5.4): a read connection opens read-only and
        # refuses every write method. Enforced both by the SQLite handle (a write
        # raises OperationalError) AND by a pre-check (`_ensure_writable`) so the
        # refusal is a typed, loud error at the API boundary, not a deep SQLite trace.
        self._query_only = query_only and not mock_mode

        if self._query_only:
            # ?mode=ro is read-only; the schema must already exist on disk (a read
            # connection never bootstraps). PRAGMA query_only=ON is the in-engine
            # backstop the spec names explicitly.
            self._conn = sqlite3.connect(
                f"file:{self._db_path}?mode=ro", uri=True, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA query_only = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self._verify_schema_version()
            return

        # Setup writer connection. check_same_thread=False: the orchestrator runs each
        # gate inside its own per-gate-timeout worker thread (spec 003 §5.2), so the G0
        # dedup and G3 surrogate-training reads touch this connection from a thread
        # other than the one __init__ ran on. Without the flag SQLite raises
        # ProgrammingError on that cross-thread use. Safe because gates are SEQUENTIAL
        # and every connection access is serialized under self._lock (@_serialized),
        # so there is never true concurrency — only a handoff (spec 012 §5.4 rule 1).
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row

        # Apply Pragmas. synchronous=FULL (not NORMAL): the ledger is the system of
        # record for durable evidence, so a committed entry must survive power loss
        # rather than risk losing the last WAL frames.
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = FULL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")

        self._bootstrap_schema()

    def _ensure_writable(self) -> None:
        """Refuse a write method on a read-only (`query_only`) connection (§5.4 rule 2)."""
        if self._query_only:
            raise LedgerWriteFailed(
                "Ledger opened query_only=True (read-only connection); "
                "write methods are forbidden — open a writer connection instead."
            )

    def _verify_schema_version(self) -> None:
        """Pin check for a read-only open: refuse a DB whose schema version differs."""
        try:
            cursor = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            )
            row = cursor.fetchone()
        except sqlite3.Error as exc:
            raise LedgerSchemaMismatch(f"Cannot read schema version (read-only): {exc}") from exc
        if row is None or row[0] != CURRENT_SCHEMA_VERSION:
            found = None if row is None else row[0]
            raise LedgerSchemaMismatch(
                f"Expected schema version {CURRENT_SCHEMA_VERSION}, found {found}"
            )

    def _bootstrap_schema(self) -> None:
        """Create the schema from schema.sql (SSOT) and pin/seed the schema version.

        Phase A pins the schema (spec 012 §2/§4.1/§6): a DB whose
        ``schema_meta.schema_version`` differs is REFUSED (LedgerSchemaMismatch), never
        migrated in place. A Phase B schema change routes through
        export→upgrade→restore (runbook §2.10), so the SQLite projection can never
        silently diverge from the canonical artifact JSON. The DDL lives in
        ``factory/ledger/schema.sql`` (single source of truth) and is loaded here.
        """
        logger.debug("_bootstrap_schema() called")
        cursor = self._conn.cursor()
        cursor.executescript(_SCHEMA_SQL)

        cursor.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        row = cursor.fetchone()
        if row:
            version = row[0]
            if version != CURRENT_SCHEMA_VERSION:
                raise LedgerSchemaMismatch(
                    f"Expected schema version {CURRENT_SCHEMA_VERSION}, found {version}"
                )
        else:
            cursor.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (CURRENT_SCHEMA_VERSION,),
            )
            cursor.execute("INSERT INTO schema_meta (key, value) VALUES ('phase', 'A')")

        self._conn.commit()

    # ------------- CRUD -------------

    @_serialized
    def insert_entry(self, entry: EvidenceLedgerEntry) -> ArtifactHash:
        """Inserts a new EvidenceLedgerEntry into the ledger DB and writes JSON."""
        logger.debug("insert_entry(hypothesis_id=%s)", entry.hypothesis_id)
        self._ensure_writable()
        entry.verify_self()

        # Idempotency
        cursor = self._conn.cursor()
        cursor.execute("SELECT 1 FROM entries WHERE entry_hash = ?", (entry.provenance_hash,))
        if cursor.fetchone():
            return entry.provenance_hash

        # Compute uncertainty summary
        primary_uncertainty = abs(entry.uncertainty.ci_upper - entry.uncertainty.ci_lower) / 2.0

        # Denormalized provenance projection computed from the artifact BEFORE the
        # transaction (it reads verdict JSON from disk — keep the DB txn tight):
        #   - has_dissent_flag: 1 iff any referenced CouncilVerdict preserved a dissent
        #     (spec §4.1 column comment / §5.1 step 3). Lost dissent provenance is a
        #     silent integrity defect, so it is computed from the real verdicts.
        #   - council_id per verdict ref: read from the verdict JSON (§5.1 step 5), not
        #     a hardcoded "C1" — audits that group by council depend on it.
        has_dissent = self._compute_has_dissent(entry)
        verdict_council_ids = {
            v_hash: self._lookup_council_id(v_hash) for v_hash in entry.council_verdict_hashes
        }

        # Construct path
        json_rel_path = f"{self._cycle_id}/artifacts/{entry.provenance_hash}.json"
        full_json_path = self._artifact_root / json_rel_path

        # Crash-consistency (append-only audit store): stage the JSON sidecar in a
        # temp file (fsynced), commit the DB rows, THEN os.replace the sidecar into
        # its canonical path and fsync the directory. The canonical file only
        # appears once the DB row is durable, so a crash never leaves a torn file
        # nor an orphaned sidecar without a row. If the DB write fails, the temp
        # dir is removed and no canonical file is created.
        payload = entry.model_dump_json(indent=2).encode("utf-8")
        full_json_path.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = tempfile.mkdtemp(
            dir=full_json_path.parent, prefix=f".{entry.provenance_hash}."
        )
        staged_path = Path(stage_dir) / f"{entry.provenance_hash}.json"
        with staged_path.open("xb") as staged_file:
            staged_file.write(payload)
            staged_file.flush()
            os.fsync(staged_file.fileno())

        try:
            with self._conn:
                # Main entries row
                self._conn.execute(
                    """
                    INSERT INTO entries (
                        entry_hash, hypothesis_id, result, simulator_id, cycle_id,
                        has_dissent_flag, primary_uncertainty, surprise_bits, run_report_hash,
                        is_stale, created_at, json_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        entry.provenance_hash,
                        entry.hypothesis_id,
                        entry.result.value,
                        entry.provenance.simulator_id,
                        self._cycle_id,
                        int(has_dissent),
                        primary_uncertainty,
                        entry.surprise_bits,
                        entry.run_report_hash,
                        entry.created_at.isoformat(),
                        json_rel_path,
                    ),
                )

                # Provenance row
                self._conn.execute(
                    """
                    INSERT INTO provenance_blocks (
                        entry_hash, code_hash, env_hash, input_hash, seed,
                        simulator_version, container_sha
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.provenance_hash,
                        entry.provenance.code_hash,
                        entry.provenance.env_hash,
                        entry.provenance.input_hash,
                        entry.provenance.seed,
                        entry.provenance.simulator_version,
                        entry.provenance.container_sha,
                    ),
                )

                # Triggers
                for idx, trigger in enumerate(entry.relitigate_if):
                    self._conn.execute(
                        """
                        INSERT INTO relitigate_triggers (
                            entry_hash, trigger_index, condition, check_fn,
                            last_evaluated_at, currently_satisfied
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry.provenance_hash,
                            idx,
                            trigger.condition,
                            trigger.check_fn,
                            trigger.last_evaluated_at.isoformat()
                            if trigger.last_evaluated_at
                            else None,
                            int(trigger.currently_satisfied),
                        ),
                    )

                # Verdict references — council_id resolved from the verdict JSON.
                for v_hash in entry.council_verdict_hashes:
                    self._conn.execute(
                        """
                        INSERT INTO council_verdict_refs
                            (entry_hash, verdict_hash, council_id)
                        VALUES (?, ?, ?)
                        """,
                        (entry.provenance_hash, v_hash, verdict_council_ids[v_hash]),
                    )

                # Run report references
                if entry.run_report_hash:
                    self._conn.execute(
                        "INSERT INTO run_report_refs (entry_hash, run_report_hash) VALUES (?, ?)",
                        (entry.provenance_hash, entry.run_report_hash),
                    )

                # Citations. Insert every parent edge UNCONDITIONALLY: under
                # interleaved cycle/gate writes a child can be inserted before its
                # parent, so guarding on the parent already existing silently drops
                # real lineage. entry_citations.cited_hash intentionally has no FK
                # (the cited entry may arrive later); citing_hash is this entry,
                # which is inserted above, so its FK is always satisfied.
                for parent_hash in entry.parent_hashes:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO entry_citations (cited_hash, citing_hash) "
                        "VALUES (?, ?)",
                        (parent_hash, entry.provenance_hash),
                    )
        except sqlite3.OperationalError as e:
            # Commit failed: no canonical sidecar was published, so drop the stage.
            _remove_dir_tree(stage_dir)
            logger.error("Ledger write failed: %s", e)
            raise LedgerWriteFailed(f"Database write failed: {e}") from e

        # DB rows are durably committed; publish the sidecar atomically, then fsync
        # the directory so the rename survives a crash and drop the empty stage dir.
        os.replace(staged_path, full_json_path)
        _fsync_dir(full_json_path.parent)
        _remove_dir_tree(stage_dir)

        # Telemetry (spec §3.2 / §5.1 step 6). No-op until a cycle emitter is bound
        # (soft dependency on spec 014); a missing sink never breaks the insert path.
        telemetry.emit(
            _EVENT_ENTRY_INSERTED,
            {
                "entry_hash": entry.provenance_hash,
                "hypothesis_id": str(entry.hypothesis_id),
                "result": entry.result.value,
                "cycle_id": str(self._cycle_id),
            },
        )

        return entry.provenance_hash

    # ------------- provenance projection helpers (§5.1) -------------

    def _find_artifact_json(self, artifact_hash: str) -> Path | None:
        """Locate a content-addressed artifact JSON anywhere under ``artifact_root``.

        Artifacts persist as ``<artifact_root>/<cycle-id>/artifacts/<hash>.json`` (the
        state machine's layout) — the cycle segment of a *referenced* artifact (a
        verdict, a run report, an ExperimentSpec) is not known here, so the file is
        located by its content-addressed name. Returns None if no such file exists.
        """
        matches = sorted(self._artifact_root.glob(f"*/artifacts/{artifact_hash}.json"))
        return matches[0] if matches else None

    def _compute_has_dissent(self, entry: EvidenceLedgerEntry) -> bool:
        """True iff any referenced CouncilVerdict preserved a dissent (§4.1/§5.1 step 3).

        Reads each verdict JSON from disk and inspects ``preserved_dissents``. A verdict
        whose JSON is absent at insert time contributes no dissent signal (the deep
        integrity check is `verify(deep=True)`); the projection records dissent only on
        positive evidence so the flag never falsely reads "no dissent".
        """
        for v_hash in entry.council_verdict_hashes:
            verdict = self._load_council_verdict(v_hash)
            if verdict is not None and verdict.preserved_dissents:
                return True
        return False

    def _lookup_council_id(self, verdict_hash: str) -> str:
        """Resolve a verdict's ``council_id`` by reading its JSON (§5.1 step 5).

        Falls back to ``"unknown"`` (never a fabricated "C1") when the verdict JSON is
        not present at insert time, so an audit grouping by council can distinguish a
        genuinely-unresolved ref from a real council attribution.
        """
        verdict = self._load_council_verdict(verdict_hash)
        return str(verdict.council_id) if verdict is not None else "unknown"

    def _load_council_verdict(self, verdict_hash: str) -> CouncilVerdict | None:
        """Load + verify a referenced CouncilVerdict artifact, or None if absent/unreadable."""
        path = self._find_artifact_json(verdict_hash)
        if path is None:
            return None
        try:
            verdict = CouncilVerdict.from_json(path.read_bytes())
            verdict.verify_self()
        except Exception as exc:  # noqa: BLE001 — unreadable ref is "absent" for projection
            logger.debug("council verdict %s unreadable: %s", verdict_hash, exc)
            return None
        return verdict

    def _resolve_experiment_spec(
        self, entry: EvidenceLedgerEntry, observable: str
    ) -> ExperimentSpec | None:
        """Find the ExperimentSpec that originated ``entry`` for ``observable`` (§3).

        The surrogate feature vector is extracted from the *originating* ExperimentSpec.
        That spec is not referenced by hash on the entry, so it is located in the
        entry's own cycle ``artifacts/`` directory (where the cycle persisted it) and
        matched on ``hypothesis_id`` AND ``success_metric == observable``. Returns None
        when no matching spec exists — the row is then not part of this observable's
        training set (rather than being fabricated).
        """
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT json_path FROM entries WHERE entry_hash = ?", (entry.provenance_hash,)
        )
        row = cursor.fetchone()
        if row is None:
            return None
        artifacts_dir = (self._artifact_root / row["json_path"]).parent
        if not artifacts_dir.is_dir():
            return None
        for path in sorted(artifacts_dir.glob("*.json")):
            if path.name == "INDEX.json":
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or raw.get("artifact_type") != "ExperimentSpec":
                continue
            if raw.get("hypothesis_id") != entry.hypothesis_id:
                continue
            if raw.get("success_metric") != observable:
                continue
            spec = ExperimentSpec.from_json(raw)
            spec.verify_self()
            return spec
        return None

    @_serialized
    def get_by_hash(
        self, entry_hash: ArtifactHash, allow_stale: bool = False
    ) -> EvidenceLedgerEntry:
        """Retrieve and verify a ledger entry.

        Raises DowngradedDueToStaleness if the entry is flagged stale and the
        caller did not pass allow_stale=True. Staleness is an explicit per-call
        decision (no hidden instance state), so concurrent readers cannot affect
        one another's stale-visibility.
        """
        logger.debug("get_by_hash(entry_hash=%s, allow_stale=%s)", entry_hash, allow_stale)
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT json_path, is_stale FROM entries WHERE entry_hash = ?", (entry_hash,)
        )
        row = cursor.fetchone()
        if not row:
            raise EntryNotFound(f"No entry found for hash: {entry_hash}")
        if row["is_stale"] and not allow_stale:
            raise DowngradedDueToStaleness(f"Entry {entry_hash} is stale.")

        path = self._artifact_root / row["json_path"]
        if not path.exists():
            raise EntryNotFound(f"JSON artifact file missing at: {path}")

        try:
            with open(path, "rb") as f:
                entry = EvidenceLedgerEntry.from_json(json.load(f))
        except Exception as e:
            raise LedgerCorruption(f"Artifact JSON is corrupt or invalid: {e}") from e

        if self._verify_on_read:
            entry.verify_self()
            if entry.provenance_hash != entry_hash:
                raise LedgerCorruption("Hash verification failed.")

        return entry

    @_serialized
    def get_by_id(self, hypothesis_id: HypothesisId) -> list[EvidenceLedgerEntry]:
        """Gets all entries for a given hypothesis ID, sorted newest first."""
        logger.debug("get_by_id(hypothesis_id=%s)", hypothesis_id)
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT entry_hash FROM entries WHERE hypothesis_id = ? ORDER BY created_at DESC",
            (hypothesis_id,),
        )
        rows = cursor.fetchall()
        entries = []
        for r in rows:
            try:
                entries.append(self.get_by_hash(ArtifactHash(r[0])))
            except DowngradedDueToStaleness:
                continue
        return entries

    @_serialized
    def query(self, q: LedgerQuery) -> list[EvidenceLedgerEntry]:
        """Performs a filtered query of ledger entries.

        All LedgerQuery fields are honored (AND-combined): hypothesis_id, result,
        simulator_id, cycle_id, has_dissent, created_after/before, include_stale, plus
        every order_by including ``citation_count_desc`` (ranked by reverse-citation
        count via the entry_citations index).
        """
        logger.debug("query(q=%s)", q)
        cursor = self._conn.cursor()

        # citation_count_desc needs the reverse-citation count per entry; the other
        # orderings select from `entries` alone. A LEFT JOIN + GROUP BY gives the count
        # while still selecting only matching entries.
        rank_by_citations = q.order_by == "citation_count_desc"
        if rank_by_citations:
            sql = (
                "SELECT e.entry_hash FROM entries AS e "
                "LEFT JOIN entry_citations AS c ON c.cited_hash = e.entry_hash WHERE 1=1"
            )
            col = "e."
        else:
            sql = "SELECT entry_hash FROM entries AS e WHERE 1=1"
            col = "e."
        params: list[Any] = []

        if not q.include_stale:
            sql += f" AND {col}is_stale = 0"
        if q.hypothesis_id:
            sql += f" AND {col}hypothesis_id = ?"
            params.append(q.hypothesis_id)
        if q.result:
            sql += f" AND {col}result = ?"
            params.append(q.result.value)
        if q.simulator_id:
            sql += f" AND {col}simulator_id = ?"
            params.append(q.simulator_id)
        if q.cycle_id:
            sql += f" AND {col}cycle_id = ?"
            params.append(q.cycle_id)
        if q.has_dissent is not None:
            sql += f" AND {col}has_dissent_flag = ?"
            params.append(int(q.has_dissent))
        if q.created_after:
            sql += f" AND {col}created_at >= ?"
            params.append(q.created_after.isoformat())
        if q.created_before:
            sql += f" AND {col}created_at <= ?"
            params.append(q.created_before.isoformat())

        if rank_by_citations:
            sql += " GROUP BY e.entry_hash ORDER BY COUNT(c.citing_hash) DESC, e.created_at DESC"
        elif q.order_by == "created_at_asc":
            sql += " ORDER BY e.created_at ASC"
        else:
            sql += " ORDER BY e.created_at DESC"

        sql += " LIMIT ?"
        params.append(q.limit)

        cursor.execute(sql, params)
        rows = cursor.fetchall()

        # Thread include_stale through to the read so stale rows the SQL admitted are
        # actually returned. Previously get_by_hash always rejected stale entries and
        # the DowngradedDueToStaleness was swallowed here, so include_stale=True
        # silently yielded zero stale entries.
        return [
            self.get_by_hash(ArtifactHash(r[0]), allow_stale=q.include_stale) for r in rows
        ]

    @_serialized
    def count_active_by_result(self, result: EvidenceResult) -> int:
        """Count non-stale entries with ``result`` (a pure aggregate — NO artifact load).

        ``SELECT COUNT(*)`` over the ``entries`` projection, filtered to
        ``is_stale = 0`` (active supply only, matching ``query``'s default) and the given
        ``result``. Unlike ``query`` this never reads or verify-on-reads any artifact
        JSON, so it is O(1) in artifact I/O and cannot raise on a corrupt sidecar — the
        right shape for a per-tick C5 supply signal that must not load (or crash on) every
        passed finding. Returns the row count.
        """
        logger.debug("count_active_by_result(result=%s)", result.value)
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM entries WHERE is_stale = 0 AND result = ?",
            (result.value,),
        )
        row = cursor.fetchone()
        return int(row[0])

    @_serialized
    def update_relitigate_status(
        self,
        entry_hash: ArtifactHash,
        trigger_index: int,
        currently_satisfied: bool,
    ) -> None:
        """Record a successful trigger evaluation; clears any prior last_error."""
        logger.debug(
            "update_relitigate_status(entry_hash=%s, idx=%d, satisfied=%s)",
            entry_hash,
            trigger_index,
            currently_satisfied,
        )
        self._ensure_writable()
        with self._conn:
            self._conn.execute(
                """
                UPDATE relitigate_triggers
                SET currently_satisfied = ?, last_evaluated_at = ?, last_error = NULL
                WHERE entry_hash = ? AND trigger_index = ?
                """,
                (
                    int(currently_satisfied),
                    datetime.now(UTC).isoformat(),
                    entry_hash,
                    trigger_index,
                ),
            )

    @_serialized
    def mark_stale(self, entry_hash: ArtifactHash, reason: str, marked_by: str) -> None:
        """Flags an entry as stale, excluding it from default queries."""
        logger.debug("mark_stale(entry_hash=%s)", entry_hash)
        self._ensure_writable()
        with self._conn:
            self._conn.execute(
                """
                UPDATE entries
                SET is_stale = 1, stale_reason = ?, stale_marked_by = ?, stale_marked_at = ?
                WHERE entry_hash = ?
                """,
                (reason, marked_by, datetime.now(UTC).isoformat(), entry_hash),
            )

    @_serialized
    def update_surprise(self, entry_hash: ArtifactHash, bits: float) -> None:
        """Writes/updates the surprise bits index on an entry."""
        logger.debug("update_surprise(entry_hash=%s, bits=%f)", entry_hash, bits)
        self._ensure_writable()
        cursor = self._conn.cursor()
        cursor.execute("SELECT 1 FROM entries WHERE entry_hash = ?", (entry_hash,))
        if not cursor.fetchone():
            raise EntryNotFound(f"No entry found for hash: {entry_hash}")

        with self._conn:
            self._conn.execute(
                "UPDATE entries SET surprise_bits = ? WHERE entry_hash = ?",
                (bits, entry_hash),
            )

    # ------------- Audit (C5 surface) -------------

    @_serialized
    def top_cited_entries(self, k: int = 20, min_uncertainty: float = 0.0) -> list[AuditTopCited]:
        """Retrieves top cited entries for audit."""
        logger.debug("top_cited_entries(k=%d)", k)
        rows = run_top_cited_entries(self._conn, k, min_uncertainty)
        return [
            AuditTopCited(
                entry_hash=ArtifactHash(r[0]),
                hypothesis_id=HypothesisId(r[1]),
                citation_count=r[2],
                max_downstream_uncertainty=r[3] or 0.0,
                is_stale=bool(r[4]),
            )
            for r in rows
        ]

    @_serialized
    def high_uncertainty_with_dependents(
        self,
        uncertainty_threshold: float,
        min_dependents: int = 1,
    ) -> list[AuditHighUncertainty]:
        """Retrieves high uncertainty entries with dependents."""
        logger.debug("high_uncertainty_with_dependents")
        rows = run_high_uncertainty_with_dependents(
            self._conn, uncertainty_threshold, min_dependents
        )
        return [
            AuditHighUncertainty(
                entry_hash=ArtifactHash(r[0]),
                hypothesis_id=HypothesisId(r[1]),
                primary_uncertainty=r[2],
                downstream_dependent_count=r[3],
                is_stale=bool(r[4]),
            )
            for r in rows
        ]

    @_serialized
    def top_high_surprise_with_dependents(self, k: int) -> list[AuditHighSurprise]:
        """Retrieves surprise × citation composite ranking list."""
        logger.debug("top_high_surprise_with_dependents(k=%d)", k)
        rows = run_top_high_surprise_with_dependents(self._conn, k)
        return [
            AuditHighSurprise(
                entry_hash=ArtifactHash(r[0]),
                hypothesis_id=HypothesisId(r[1]),
                surprise_bits=r[2],
                downstream_citation_count=r[3],
                composite_score=r[4],
                is_stale=bool(r[5]),
            )
            for r in rows
        ]

    @_serialized
    def saturated_hypothesis_clusters(
        self,
        *,
        min_attempts: int,
        negative_fraction_threshold: float,
        max_mean_surprise_bits: float,
    ) -> tuple[SaturatedCluster, ...]:
        """C5 gap-cluster saturation signal (GC.3 — "retire saturated gap-clusters").

        Groups non-stale entries by ``hypothesis_id`` and returns each cluster that is
        saturated under the caller-supplied thresholds: ``attempt_count`` >=
        ``min_attempts``, ``negative_fraction`` (results in {falsified, inconclusive})
        >= ``negative_fraction_threshold``, and ``mean_surprise_bits`` (NULL surprise
        counted as 0.0) <= ``max_mean_surprise_bits``. Ordered by ``attempt_count``
        descending. The thresholds are calibration-pending (docs/specs/003-state-
        machine.md §9); this method classifies but hardcodes no retire policy.
        """
        logger.debug(
            "saturated_hypothesis_clusters(min_attempts=%d, negative_fraction_threshold=%f, "
            "max_mean_surprise_bits=%f)",
            min_attempts,
            negative_fraction_threshold,
            max_mean_surprise_bits,
        )
        rows = run_saturated_hypothesis_clusters(
            self._conn,
            min_attempts=min_attempts,
            negative_fraction_threshold=negative_fraction_threshold,
            max_mean_surprise_bits=max_mean_surprise_bits,
        )
        return tuple(
            SaturatedCluster(
                hypothesis_id=HypothesisId(r[0]),
                attempt_count=r[1],
                negative_fraction=r[2],
                mean_surprise_bits=r[3],
            )
            for r in rows
        )

    @_serialized
    def dissent_heavy_entries(self, k: int) -> tuple[DissentHeavyEntry, ...]:
        """C5 dissent-heavy entries signal (GC.6 — preserved-dissent shortlist).

        Returns the top-``k`` non-stale entries whose ``has_dissent_flag`` is set,
        ordered by ``primary_uncertainty`` descending. Feeds the "dissent-heavy
        verdicts" line of the C5 program-direction context document (spec 003 §5.5).
        """
        logger.debug("dissent_heavy_entries(k=%d)", k)
        rows = run_dissent_heavy_entries(self._conn, k)
        return tuple(
            DissentHeavyEntry(
                entry_hash=ArtifactHash(r[0]),
                hypothesis_id=HypothesisId(r[1]),
                primary_uncertainty=r[2],
            )
            for r in rows
        )

    @_serialized
    def flagged_stale_entries(self) -> list[EvidenceLedgerEntry]:
        """Gets all stale entries (staleness gate explicitly bypassed for this read)."""
        logger.debug("flagged_stale_entries")
        cursor = self._conn.cursor()
        cursor.execute("SELECT entry_hash FROM entries WHERE is_stale = 1")
        rows = cursor.fetchall()
        return [self.get_by_hash(ArtifactHash(r[0]), allow_stale=True) for r in rows]

    # ------------- C5 measurable-decision audit surface (spec 003 §5.5) -------------

    def c5_decisions_dir(self) -> Path:
        """The directory the C5 scheduler persists its decision records under (SSOT path).

        ``<artifact_root>/_c5/decisions/`` — a sibling of the per-cycle artifact trees, so
        a slow-cadence C5 decision record lives in the SAME runs workspace this ledger
        indexes (one root). The C5 scheduler writes ``<hash>.json`` here via
        ``write_artifact_atomic``; ``list_c5_decisions`` reads them back. Computing the
        path in one place keeps the writer and the audit reader from drifting (DRY).
        """
        return self._artifact_root / "_c5" / "decisions"

    @_serialized
    def list_c5_decisions(self, *, limit: int | None = None) -> list[C5DecisionRecord]:
        """Surface persisted C5 decision records, newest-first, for the human spot-check audit.

        Reads every ``<artifact_root>/_c5/decisions/<hash>.json`` through the artifact
        integrity boundary (``load_artifact_verified``), so a tampered decision record is
        caught LOUDLY rather than served as authentic — the same verify-on-read guarantee
        every ledger read carries. Ordered by the record's ``created_at`` descending (then
        hash) so the most recent program-direction decisions surface first; ``limit`` caps
        the result. Additive read-only surface for the slow-cadence audit — it never
        mutates the ledger or the SQLite projection.
        """
        logger.debug("list_c5_decisions(limit=%s)", limit)
        # Deferred import to break an initialization cycle (the repo's sanctioned pattern,
        # cf. EvidenceLedgerReader.query_observable): importing factory.state_machine.*
        # runs its package __init__, which imports factory.ledger — a module-scope import
        # here would invert the state_machine -> ledger layering. C5DecisionRecord itself
        # only depends on factory.artifacts, so resolving it at call time (after both
        # packages are initialized) is cycle-free. This is NOT a dynamic import().
        from factory.state_machine.c5_decision import C5DecisionRecord

        decisions_dir = self.c5_decisions_dir()
        if not decisions_dir.is_dir():
            return []
        records = [
            load_artifact_verified(path, C5DecisionRecord)
            for path in sorted(decisions_dir.glob("*.json"))
            if path.name != "INDEX.json"
        ]
        records.sort(key=lambda r: (r.created_at, r.provenance_hash), reverse=True)
        return records if limit is None else records[:limit]

    # ------------- C5 cluster retirement (SPEC §3.3 enforcement, T7) -------------

    @_serialized
    def record_retired_clusters(
        self,
        hypothesis_ids: Sequence[HypothesisId],
        *,
        decision_record_hash: ArtifactHash,
        retired_at: datetime,
    ) -> None:
        """Durably record the gap-clusters a C5 decision retired (SPEC §3.3 enforcement).

        Persists each ``hypothesis_id`` the C5 council named in a ``Retire-cluster:`` directive
        into the ``retired_clusters`` table so the G0 dedup pre-check can SUPPRESS a re-entering
        hypothesis on the SAME axis it keys on (``gap_hypothesis_fingerprint`` ==
        ``entries.hypothesis_id``). Idempotent on the ``hypothesis_id`` primary key:
        re-retiring an already-retired cluster REFRESHES its ``decision_record_hash`` /
        ``retired_at`` to the latest deciding record (the freshest provenance), never
        duplicates a row. An empty ``hypothesis_ids`` is a no-op (a decision retired nothing).
        The writer owns this typed surface — the state machine never opens the SQLite file
        itself (spec 012 §5.4 rule 4), so retirement persistence stays inside the integrity
        boundary.
        """
        logger.debug(
            "record_retired_clusters(count=%d, decision_record_hash=%s)",
            len(hypothesis_ids),
            decision_record_hash,
        )
        self._ensure_writable()
        if not hypothesis_ids:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO retired_clusters (hypothesis_id, decision_record_hash, retired_at)
                VALUES (?, ?, ?)
                ON CONFLICT(hypothesis_id) DO UPDATE SET
                    decision_record_hash = excluded.decision_record_hash,
                    retired_at = excluded.retired_at
                """,
                [
                    (str(hid), str(decision_record_hash), retired_at.isoformat())
                    for hid in hypothesis_ids
                ],
            )

    @_serialized
    def retired_cluster_ids(self) -> frozenset[HypothesisId]:
        """The set of currently-retired gap-cluster ids (the G0 suppression set, SPEC §3.3).

        The G0 dedup pre-check membership-tests a re-entering gap's
        ``gap_hypothesis_fingerprint`` against this set; a hit PARKS the hypothesis unless one
        of its relitigation triggers is satisfied. A frozenset (immutable) so the caller cannot
        mutate the ledger's view, and O(1) membership. Read-safe on a query_only connection
        (pure SELECT).
        """
        logger.debug("retired_cluster_ids()")
        cursor = self._conn.cursor()
        cursor.execute("SELECT hypothesis_id FROM retired_clusters")
        return frozenset(HypothesisId(r[0]) for r in cursor.fetchall())

    @_serialized
    def list_retired_clusters(self) -> tuple[RetiredCluster, ...]:
        """List every retired gap-cluster with its deciding record + timestamp (audit surface).

        Newest retirement first (``retired_at`` desc, then ``hypothesis_id``). Read-only;
        complements ``retired_cluster_ids`` (the fast suppression-set membership view) with the
        full provenance the slow-cadence human audit needs to see WHICH C5 decision retired a
        cluster and WHEN.
        """
        logger.debug("list_retired_clusters()")
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT hypothesis_id, decision_record_hash, retired_at "
            "FROM retired_clusters ORDER BY retired_at DESC, hypothesis_id ASC"
        )
        return tuple(
            RetiredCluster(
                hypothesis_id=HypothesisId(r[0]),
                decision_record_hash=ArtifactHash(r[1]),
                retired_at=datetime.fromisoformat(r[2]),
            )
            for r in cursor.fetchall()
        )

    # ------------- Verification -------------

    @_serialized
    def verify(self, entry_hash: ArtifactHash, deep: bool = False) -> None:
        """Verify a stored entry's integrity (spec §2/§3/§5.3).

        Shallow: re-read the entry JSON and recompute its provenance_hash (via
        get_by_hash); a mismatch raises LedgerCorruption.

        Deep (``deep=True``): additionally walk the integrity boundary — confirm every
        referenced CouncilVerdict JSON and the RunReport JSON exist on disk under
        artifact_root AND hash to their referenced hash. A dangling or tampered
        reference raises LedgerCorruption (LOUD); a referenced-artifact integrity
        failure poisons the entry and must never pass silently.
        """
        logger.debug("verify(entry_hash=%s, deep=%s)", entry_hash, deep)
        # Shallow verify (recomputes the entry hash); allow_stale so a quarantined
        # entry can still be integrity-checked during an audit.
        entry = self.get_by_hash(entry_hash, allow_stale=True)
        if not deep:
            return

        for v_hash in entry.council_verdict_hashes:
            self._deep_verify_ref(v_hash, CouncilVerdict, "CouncilVerdict")
        if entry.run_report_hash is not None:
            self._deep_verify_ref(entry.run_report_hash, RunReport, "RunReport")

    def _deep_verify_ref[DeepRefT: _ArtifactBase](
        self, ref_hash: str, artifact_cls: type[DeepRefT], label: str
    ) -> None:
        """Confirm a referenced artifact JSON exists on disk and hashes to ``ref_hash``.

        The integrity boundary for deep verify: a missing file, an unparseable/tampered
        file, or a content hash that disagrees with the referenced hash all raise
        LedgerCorruption (LOUD). Reusing load_artifact_verified gives a single
        verify-on-read implementation (SSOT) and a uniform tamper signal.
        """
        path = self._find_artifact_json(ref_hash)
        if path is None:
            raise LedgerCorruption(
                f"deep verify: referenced {label} {ref_hash} not found under "
                f"{self._artifact_root}"
            )
        try:
            artifact = load_artifact_verified(path, artifact_cls)
        except Exception as exc:  # noqa: BLE001 — any load/verify failure is corruption
            raise LedgerCorruption(
                f"deep verify: referenced {label} {ref_hash} failed verification: {exc}"
            ) from exc
        if artifact.provenance_hash != ref_hash:
            raise LedgerCorruption(
                f"deep verify: {label} at {path} hashes to {artifact.provenance_hash}, "
                f"referenced as {ref_hash}"
            )

    @_serialized
    def find_orphan_artifacts(self) -> list[Path]:
        """List EvidenceLedgerEntry JSON files under artifact_root with no DB row (§5.1).

        The insert flow can leave a sidecar without a row only if a write crashed
        between commit and publish (rare) or a dev hand-wrote one; `ledger verify
        --orphans` surfaces them for recovery (re-insert) or cleanup. Only files whose
        ``artifact_type`` is ``EvidenceLedgerEntry`` are considered — other artifact
        types (verdicts, specs) legitimately live in the same directories without a
        ledger row.
        """
        logger.debug("find_orphan_artifacts()")
        cursor = self._conn.cursor()
        known = {row[0] for row in cursor.execute("SELECT entry_hash FROM entries").fetchall()}
        orphans: list[Path] = []
        for path in sorted(self._artifact_root.glob("*/artifacts/*.json")):
            if path.name == "INDEX.json" or path.stem in known:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict) and raw.get("artifact_type") == "EvidenceLedgerEntry":
                orphans.append(path)
        return orphans

    # ------------- Re-litigation -------------

    @_serialized
    def evaluate_triggers(
        self,
        entry_hashes: Sequence[ArtifactHash] | None = None,
    ) -> list[TriggerEvaluationReport]:
        """Re-run every relitigation check_fn and persist the new satisfaction state.

        Spec §5.5/§6 relitigation semantics (keep-going, never abort):
          - On a successful check, ``currently_satisfied`` is updated to the result and
            ``last_error`` is cleared.
          - On a check_fn ERROR (unknown check, or a check that raised), the trigger
            KEEPS its prior ``currently_satisfied`` value (it is NOT flipped to True or
            False), ``last_error`` is persisted, a ``factory.ledger.trigger_check_failed``
            event is emitted, and the batch CONTINUES to the next trigger. The state
            machine treats "error" as "not currently satisfied" for its G0 decision.

        A failing check is an actionable signal for human review, never a reason to
        abort the batch or to mistrust the entry. A single summary
        ``factory.ledger.evaluate_triggers_complete`` event closes every run.
        """
        logger.debug("evaluate_triggers(entry_hashes=%s)", entry_hashes)
        self._ensure_writable()
        reports: list[TriggerEvaluationReport] = []
        cursor = self._conn.cursor()

        sql = (
            "SELECT entry_hash, trigger_index, condition, check_fn, currently_satisfied "
            "FROM relitigate_triggers"
        )
        params: list[Any] = []
        if entry_hashes:
            placeholders = ",".join("?" for _ in entry_hashes)
            sql += f" WHERE entry_hash IN ({placeholders})"
            params.extend(entry_hashes)

        cursor.execute(sql, params)
        rows = cursor.fetchall()

        for r in rows:
            e_hash = r[0]
            idx = r[1]
            cond = r[2]
            check_fn = r[3]
            curr_sat = bool(r[4])

            try:
                new_state = evaluate_trigger_state(
                    e_hash, idx, check_fn, self._cycle_id, self._artifact_root
                )
                err: str | None = None
            except Exception as exc:  # noqa: BLE001 — keep-going: any check failure is non-fatal
                err = f"{type(exc).__name__}: {exc}"

            if err is None:
                # Successful check: persist the freshly computed state, clear last_error.
                self.update_relitigate_status(ArtifactHash(e_hash), idx, new_state)
                persisted_state = new_state
            else:
                # Failed check: keep the prior state, record the error, emit telemetry,
                # and continue with the rest of the batch.
                self._record_trigger_error(ArtifactHash(e_hash), idx, err)
                persisted_state = curr_sat
                telemetry.emit(
                    _EVENT_TRIGGER_CHECK_FAILED,
                    {
                        "entry_hash": str(e_hash),
                        "trigger_index": int(idx),
                        "check_fn": str(check_fn),
                        "error": err,
                    },
                    level="warn",
                )

            reports.append(
                TriggerEvaluationReport(
                    entry_hash=ArtifactHash(e_hash),
                    trigger_index=idx,
                    condition=cond,
                    previous_state=curr_sat,
                    new_state=persisted_state,
                    error=err,
                )
            )

        telemetry.emit(
            _EVENT_EVALUATE_TRIGGERS_COMPLETE,
            {
                "evaluated_count": len(reports),
                "failed_count": sum(1 for rep in reports if rep.error is not None),
                "flipped_to_true_count": sum(
                    1
                    for rep in reports
                    if rep.error is None and not rep.previous_state and rep.new_state
                ),
                "cycle_id": str(self._cycle_id),
            },
        )
        return reports

    def _record_trigger_error(
        self, entry_hash: ArtifactHash, trigger_index: int, error: str
    ) -> None:
        """Persist a trigger evaluation error without touching its satisfaction state."""
        logger.error(
            "trigger eval error (entry=%s, idx=%d): %s", entry_hash, trigger_index, error
        )
        with self._conn:
            self._conn.execute(
                """
                UPDATE relitigate_triggers
                SET last_error = ?, last_evaluated_at = ?
                WHERE entry_hash = ? AND trigger_index = ?
                """,
                (error, datetime.now(UTC).isoformat(), entry_hash, trigger_index),
            )

    # ------------- Backup / Export -------------

    @_serialized
    def export(self, dst: Path, output_format: Literal["jsonl"] = "jsonl") -> int:
        """Stream every entry to a deterministic JSONL dump (spec §5.8).

        Each line is the full EvidenceLedgerEntry (read back through get_by_hash, so it
        passes verification) plus a ``_ledger_state`` sidecar carrying the SQLite-only
        mutable state: ``is_stale``, ``surprise_bits``, and the per-trigger evaluation
        state (``currently_satisfied``/``last_evaluated_at``/``last_error``). Rows are
        sorted by ``created_at`` then ``entry_hash`` so the dump is byte-deterministic
        for a given DB state and a re-export round-trips identically.
        """
        logger.debug("export(dst=%s)", dst)
        if output_format != "jsonl":
            raise LedgerError(f"Unsupported export format: {output_format}")
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT entry_hash, is_stale, surprise_bits FROM entries "
            "ORDER BY created_at ASC, entry_hash ASC"
        )
        rows = cursor.fetchall()

        count = 0
        with open(dst, "w", encoding="utf-8") as f:
            for r in rows:
                entry = self.get_by_hash(ArtifactHash(r[0]), allow_stale=True)
                payload = entry.model_dump(mode="json")
                payload["_ledger_state"] = {
                    "is_stale": bool(r[1]),
                    "surprise_bits": r[2],
                    "triggers": self._export_trigger_state(r[0]),
                }
                f.write(json.dumps(payload, sort_keys=True) + "\n")
                count += 1
        return count

    def _export_trigger_state(self, entry_hash: str) -> list[dict[str, Any]]:
        """Read the per-trigger mutable state for an entry, ordered by trigger_index."""
        cursor = self._conn.cursor()
        cursor.execute(
            "SELECT trigger_index, currently_satisfied, last_evaluated_at, last_error "
            "FROM relitigate_triggers WHERE entry_hash = ? ORDER BY trigger_index ASC",
            (entry_hash,),
        )
        return [
            {
                "trigger_index": row["trigger_index"],
                "currently_satisfied": bool(row["currently_satisfied"]),
                "last_evaluated_at": row["last_evaluated_at"],
                "last_error": row["last_error"],
            }
            for row in cursor.fetchall()
        ]

    @_serialized
    def restore(
        self,
        src: Path,
        input_format: Literal["jsonl"] = "jsonl",
        deep_verify_sample: float = 0.05,
    ) -> int:
        """Rebuild a fresh DB from a JSONL dump (spec §5.8).

        Refuses a non-empty DB (it would mix histories). For each line: re-validate the
        artifact, re-verify its hash (via insert_entry), re-establish the stale flag,
        surprise_bits, AND the per-trigger evaluation state from ``_ledger_state``.
        After all inserts, runs shallow verify on every entry and deep verify on a
        ``deep_verify_sample`` fraction (default 5%); a failure raises LedgerCorruption
        and leaves the partial DB in place for inspection.
        """
        logger.debug("restore(src=%s)", src)
        self._ensure_writable()
        if input_format != "jsonl":
            raise LedgerError(f"Unsupported restore format: {input_format}")
        cursor = self._conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM entries")
        if cursor.fetchone()[0] > 0:
            raise LedgerError("Cannot restore onto a non-empty database.")

        restored_hashes: list[ArtifactHash] = []
        with open(src, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                data = json.loads(line)
                sidecar = data.pop("_ledger_state", {})
                entry = EvidenceLedgerEntry.from_json(data)
                self.insert_entry(entry)

                if sidecar.get("is_stale"):
                    self.mark_stale(entry.provenance_hash, "Restored stale status", "restore_op")
                if sidecar.get("surprise_bits") is not None:
                    self.update_surprise(entry.provenance_hash, sidecar["surprise_bits"])
                for trig in sidecar.get("triggers", []):
                    self._restore_trigger_state(entry.provenance_hash, trig)
                restored_hashes.append(entry.provenance_hash)

        # Post-restore integrity: shallow verify all; deep verify a sample (§5.8).
        # deep_verify_sample=0.0 disables the deep pass (used when referenced artifacts
        # — verdicts/reports — were not archived alongside the entry-only export).
        for entry_hash in restored_hashes:
            self.verify(entry_hash, deep=False)
        if deep_verify_sample > 0.0 and restored_hashes:
            sample_count = max(1, int(len(restored_hashes) * deep_verify_sample))
            for entry_hash in restored_hashes[:sample_count]:
                self.verify(entry_hash, deep=True)
        return len(restored_hashes)

    def _restore_trigger_state(self, entry_hash: ArtifactHash, trig: dict[str, Any]) -> None:
        """Re-establish one trigger's mutable state from an export sidecar entry."""
        with self._conn:
            self._conn.execute(
                """
                UPDATE relitigate_triggers
                SET currently_satisfied = ?, last_evaluated_at = ?, last_error = ?
                WHERE entry_hash = ? AND trigger_index = ?
                """,
                (
                    int(bool(trig.get("currently_satisfied"))),
                    trig.get("last_evaluated_at"),
                    trig.get("last_error"),
                    entry_hash,
                    trig.get("trigger_index"),
                ),
            )

    @_serialized
    def close(self) -> None:
        """Closes connection."""
        logger.debug("close() called")
        self._conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
