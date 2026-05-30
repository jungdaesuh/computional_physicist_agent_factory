-- schema.sql — Evidence Ledger SQLite DDL (spec 012 §4.1, Phase A — pinned, no migrations).
--
-- This file is the SINGLE SOURCE OF TRUTH for the ledger's SQLite projection. The
-- Ledger loads it on first open (executescript) and seeds schema_meta. The canonical
-- artifact content is the JSON sidecar; these tables are a denormalized index for the
-- query + audit paths (§4.2). NO budget_ledger table (FIX_PLAN §4 — Phase A budget is
-- JSON-only). Every CREATE is IF NOT EXISTS so re-opening an existing DB is a no-op.

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    entry_hash         TEXT PRIMARY KEY,
    hypothesis_id      TEXT NOT NULL,
    result             TEXT NOT NULL CHECK (
        result IN ('passed','falsified','intractable','inconclusive')
    ),
    simulator_id       TEXT,
    cycle_id           TEXT NOT NULL,
    has_dissent_flag   INTEGER NOT NULL DEFAULT 0,
    primary_uncertainty REAL,
    surprise_bits      REAL,
    run_report_hash    TEXT,
    is_stale           INTEGER NOT NULL DEFAULT 0,
    stale_reason       TEXT,
    stale_marked_by    TEXT,
    stale_marked_at    TEXT,
    created_at         TEXT NOT NULL,
    json_path          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entries_hypothesis ON entries (hypothesis_id);
CREATE INDEX IF NOT EXISTS idx_entries_result     ON entries (result);
CREATE INDEX IF NOT EXISTS idx_entries_simulator  ON entries (simulator_id);
CREATE INDEX IF NOT EXISTS idx_entries_created    ON entries (created_at);
CREATE INDEX IF NOT EXISTS idx_entries_dissent    ON entries (has_dissent_flag);
CREATE INDEX IF NOT EXISTS idx_entries_stale      ON entries (is_stale);
CREATE INDEX IF NOT EXISTS idx_entries_surprise   ON entries (surprise_bits);

CREATE TABLE IF NOT EXISTS provenance_blocks (
    entry_hash         TEXT PRIMARY KEY REFERENCES entries(entry_hash) ON DELETE CASCADE,
    code_hash          TEXT NOT NULL,
    env_hash           TEXT NOT NULL,
    input_hash         TEXT NOT NULL,
    seed               INTEGER,
    simulator_version  TEXT,
    container_sha      TEXT
);

CREATE TABLE IF NOT EXISTS relitigate_triggers (
    entry_hash             TEXT NOT NULL REFERENCES entries(entry_hash) ON DELETE CASCADE,
    trigger_index          INTEGER NOT NULL,
    condition              TEXT NOT NULL,
    check_fn               TEXT NOT NULL,
    last_evaluated_at      TEXT,
    currently_satisfied    INTEGER NOT NULL DEFAULT 0,
    last_error             TEXT,
    PRIMARY KEY (entry_hash, trigger_index)
);

CREATE INDEX IF NOT EXISTS idx_triggers_satisfied
    ON relitigate_triggers (currently_satisfied);

CREATE TABLE IF NOT EXISTS council_verdict_refs (
    entry_hash       TEXT NOT NULL REFERENCES entries(entry_hash) ON DELETE CASCADE,
    verdict_hash     TEXT NOT NULL,
    council_id       TEXT NOT NULL,
    PRIMARY KEY (entry_hash, verdict_hash)
);

CREATE INDEX IF NOT EXISTS idx_verdict_refs_verdict
    ON council_verdict_refs (verdict_hash);

CREATE TABLE IF NOT EXISTS run_report_refs (
    entry_hash       TEXT PRIMARY KEY REFERENCES entries(entry_hash) ON DELETE CASCADE,
    run_report_hash  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_report_refs_report
    ON run_report_refs (run_report_hash);

CREATE TABLE IF NOT EXISTS entry_citations (
    cited_hash       TEXT NOT NULL,
    citing_hash      TEXT NOT NULL REFERENCES entries(entry_hash) ON DELETE CASCADE,
    PRIMARY KEY (cited_hash, citing_hash)
);

CREATE INDEX IF NOT EXISTS idx_citations_cited  ON entry_citations (cited_hash);
CREATE INDEX IF NOT EXISTS idx_citations_citing ON entry_citations (citing_hash);

-- Retired gap-clusters (SPEC §3.3 C5 — "retire saturated gap-clusters"; T7 enforcement).
-- A C5 ``Retire-cluster:`` directive names a saturated cluster's hypothesis_id (the SAME
-- axis the G0 dedup pre-check keys on via ``gap_hypothesis_fingerprint`` — entries.
-- hypothesis_id). This table makes retirement CONSEQUENTIAL rather than recorded-only: the
-- G0 pre-check parks a hypothesis whose fingerprint is in this set unless one of its
-- relitigate_if triggers is satisfied. ``hypothesis_id`` is the PRIMARY KEY so the same
-- cluster retired across two C5 decisions is one durable row (idempotent re-retire);
-- ``decision_record_hash`` links the row to the C5DecisionRecord that retired it (audit
-- provenance), and ``retired_at`` is that decision's timestamp. NOT an FK to entries: a
-- cluster id is a hypothesis fingerprint, which may have no entries yet (a future re-entry)
-- and must still be suppressible.
CREATE TABLE IF NOT EXISTS retired_clusters (
    hypothesis_id         TEXT PRIMARY KEY,
    decision_record_hash  TEXT NOT NULL,
    retired_at            TEXT NOT NULL
);
