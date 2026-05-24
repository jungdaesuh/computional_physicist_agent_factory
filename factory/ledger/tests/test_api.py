# test_api.py — Unit tests for the Ledger API
#
# Verifies SQLite version check constraints, corruption raises, and stale mark checks.

import sqlite3
from pathlib import Path

import pytest

from factory.artifacts.api import EvidenceLedgerEntry
from factory.ledger import (
    DowngradedDueToStaleness,
    EntryNotFound,
    Ledger,
    LedgerCorruption,
    LedgerQuery,
    LedgerSchemaMismatch,
    LedgerWriteFailed,
    RelitigateCheckFailed,
)
from factory.ledger.migration import migrate_evidence_ledger


def test_schema_mismatch(tmp_path: Path) -> None:
    """Verifies that mismatching version meta in DB raises LedgerSchemaMismatch."""
    db_file = tmp_path / "mismatch.db"

    # Pre-seed version meta with an unsupported future value.
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '999');")
    conn.commit()
    conn.close()

    with pytest.raises(LedgerSchemaMismatch):
        Ledger(db_path=db_file)


def test_migrated_schema_v2_opens(tmp_path: Path) -> None:
    """Verifies that Phase B schema migration remains readable by Ledger."""
    db_file = tmp_path / "migrated.db"

    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    migrate_evidence_ledger(conn)
    version = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    conn.close()

    assert version == ("2",)

    with Ledger(db_path=db_file):
        pass


def test_ledger_corruption_raises_on_verification(tmp_path: Path) -> None:
    """Verifies that tampering with json files raises LedgerCorruption during get_by_hash."""
    with Ledger(db_path=tmp_path / "corrupt.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        e_hash = ledger.insert_entry(entry)

        # Corrupt the json file on disk directly
        json_path = tmp_path / ledger._cycle_id / "artifacts" / f"{e_hash}.json"
        assert json_path.exists()

        with open(json_path, "w", encoding="utf-8") as f:
            f.write('{"artifact_type": "EvidenceLedgerEntry", "corrupt": "invalid"}')

        with pytest.raises(LedgerCorruption):
            ledger.get_by_hash(e_hash)


def test_stale_excluded_by_default_but_returned_when_requested(tmp_path: Path) -> None:
    """include_stale=True must actually return stale entries, not silently drop them.

    Regression: query() previously resolved every row via get_by_hash without
    allow_stale, swallowed the DowngradedDueToStaleness, and returned 0 stale
    entries even when include_stale=True. Now the flag is threaded through.
    """
    with Ledger(db_path=tmp_path / "stale.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        e_hash = ledger.insert_entry(entry)
        ledger.mark_stale(e_hash, "test stale", "operator")

        # Default: stale entry is hidden.
        assert ledger.query(LedgerQuery(include_stale=False)) == []

        # Explicit include_stale=True: the stale entry IS returned (was 0 before fix).
        stale_results = ledger.query(LedgerQuery(include_stale=True))
        assert [e.provenance_hash for e in stale_results] == [e_hash]
        assert len(ledger.flagged_stale_entries()) == 1


def test_get_by_hash_rejects_stale_unless_allowed(tmp_path: Path) -> None:
    """A stale entry raises DowngradedDueToStaleness unless allow_stale=True."""
    with Ledger(db_path=tmp_path / "stale2.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        e_hash = ledger.insert_entry(entry)
        ledger.mark_stale(e_hash, "obsoleted", "operator")

        with pytest.raises(DowngradedDueToStaleness):
            ledger.get_by_hash(e_hash)

        assert ledger.get_by_hash(e_hash, allow_stale=True).provenance_hash == e_hash


def _rehashed(entry: EvidenceLedgerEntry, **updates: object) -> EvidenceLedgerEntry:
    """Return a copy of ``entry`` with ``updates`` applied and a recomputed hash."""
    rebuilt = entry.model_copy(update=updates)
    return rebuilt.model_copy(update={"provenance_hash": rebuilt.compute_hash()})


def test_citation_edge_recorded_when_child_inserted_before_parent(tmp_path: Path) -> None:
    """A parent edge is recorded even if the cited parent is not yet in the ledger.

    Regression: insert_entry previously guarded the citation insert on the parent
    already existing, so a child written before its parent permanently lost the
    lineage edge. The edge must be recorded unconditionally (cited node may arrive
    later).
    """
    with Ledger(db_path=tmp_path / "cite.db", artifact_root=tmp_path) as ledger:
        base = EvidenceLedgerEntry.from_fixture("typical")
        missing_parent = "f" * 64
        child = _rehashed(
            base, hypothesis_id="HYP-CHILD", parent_hashes=(missing_parent,)
        )

        child_hash = ledger.insert_entry(child)

        edges = ledger._conn.execute(
            "SELECT cited_hash, citing_hash FROM entry_citations WHERE citing_hash = ?",
            (child_hash,),
        ).fetchall()
        assert [(r["cited_hash"], r["citing_hash"]) for r in edges] == [
            (missing_parent, child_hash)
        ]


def test_evaluate_triggers_raises_on_unknown_check_fn(tmp_path: Path) -> None:
    """An unregistered check_fn is surfaced loudly and its last_error persisted.

    Regression: evaluate_triggers previously swallowed the failure, kept the prior
    satisfaction state, and reported success-shaped rows. Re-litigation is an
    integrity boundary, so an unknown/failing check must raise.
    """
    base = EvidenceLedgerEntry.from_fixture("typical")
    bad_trigger = base.relitigate_if[0].model_copy(update={"check_fn": "evil.module.exec"})
    entry = _rehashed(base, hypothesis_id="HYP-BADTRIG", relitigate_if=(bad_trigger,))

    with Ledger(db_path=tmp_path / "trig.db", artifact_root=tmp_path) as ledger:
        e_hash = ledger.insert_entry(entry)

        with pytest.raises(RelitigateCheckFailed):
            ledger.evaluate_triggers([e_hash])

        # The error is persisted to the trigger row (was silently dropped before).
        last_error = ledger._conn.execute(
            "SELECT last_error FROM relitigate_triggers WHERE entry_hash = ?",
            (e_hash,),
        ).fetchone()["last_error"]
        assert last_error is not None and "evil.module.exec" in last_error


def test_sidecar_not_published_when_db_write_fails(tmp_path: Path) -> None:
    """If the DB transaction fails, the canonical JSON sidecar is never created.

    Proves the commit-then-publish ordering: the sidecar appears only after the
    rows are durably committed, so a failed write leaves neither a torn file nor
    an orphaned sidecar without a row.
    """
    with Ledger(db_path=tmp_path / "torn.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        canonical = (
            tmp_path / str(ledger._cycle_id) / "artifacts" / f"{entry.provenance_hash}.json"
        )

        # Force the transaction to fail by dropping a table insert_entry writes to.
        ledger._conn.execute("DROP TABLE provenance_blocks")

        with pytest.raises(LedgerWriteFailed):
            ledger.insert_entry(entry)

        # No canonical sidecar, and no leftover staging directories.
        assert not canonical.exists()
        artifacts_dir = tmp_path / str(ledger._cycle_id) / "artifacts"
        leftovers = [p.name for p in artifacts_dir.iterdir()] if artifacts_dir.exists() else []
        assert leftovers == []


def test_insert_then_read_round_trips_through_atomic_sidecar(tmp_path: Path) -> None:
    """A committed entry's sidecar is published atomically and reads back verified."""
    with Ledger(db_path=tmp_path / "rt.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        e_hash = ledger.insert_entry(entry)

        canonical = tmp_path / str(ledger._cycle_id) / "artifacts" / f"{e_hash}.json"
        assert canonical.exists()
        # Only the canonical file remains — staging dir was cleaned up.
        siblings = sorted(p.name for p in canonical.parent.iterdir())
        assert siblings == [f"{e_hash}.json"]

        assert ledger.get_by_hash(e_hash).hypothesis_id == entry.hypothesis_id


def test_missing_sidecar_after_commit_is_loud(tmp_path: Path) -> None:
    """A committed row whose sidecar is gone raises EntryNotFound, not silent bad data."""
    with Ledger(db_path=tmp_path / "miss.db", artifact_root=tmp_path) as ledger:
        entry = EvidenceLedgerEntry.from_fixture("typical")
        e_hash = ledger.insert_entry(entry)

        canonical = tmp_path / str(ledger._cycle_id) / "artifacts" / f"{e_hash}.json"
        canonical.unlink()

        with pytest.raises(EntryNotFound):
            ledger.get_by_hash(e_hash)
