# Evidence Ledger (Spec 012)

The factory's durable memory of outcomes. Every `EvidenceLedgerEntry` (passed /
falsified / intractable / inconclusive) lands here as an immutable, content-addressed
record with provenance, uncertainty, and relitigation triggers. Implements
`docs/specs/012-evidence-ledger.md`; operator workflows live in
`docs/runbooks/ledger-audit.md`.

## Source of truth vs. index

```
runs/<cycle-id>/artifacts/<hash>.json   <-- CANONICAL, hashed artifact (source of truth)
runs/ledger.db (SQLite, WAL)            <-- INDEX + denormalized projection for queries/audit
```

`get_by_hash` re-reads the JSON and recomputes its `provenance_hash` on every read
(`verify_on_read=True`); a mismatch raises `LedgerCorruption`. Mutable state that is
*not* part of the immutable artifact — trigger evaluation state, the stale flag, and
`surprise_bits` — lives SQLite-only and never perturbs the content hash.

## Quick start (mock mode)

The mock ledger is an in-memory SQLite DB pre-seeded from
`fixtures/seed_entries.jsonl` (6 entries spanning all four results):

```bash
python -m factory.ledger query --result falsified --limit 5 --mock-mode
python -m factory.ledger audit --top-cited 20 --high-surprise 20 --mock-mode
```

In a REPL:

```python
from factory.ledger import build_mock_ledger, LedgerQuery
ledger = build_mock_ledger()
ledger.query(LedgerQuery(result=None, limit=10))
```

## CLI subcommands

`insert`, `get`, `query`, `audit`, `verify`, `export`, `restore`,
`evaluate-triggers`, `mark-stale` (spec §ENTRY POINTS). Inspection commands open the
DB read-only (`query_only`, §5.4); mutations open a writer connection.

## Surrogate training seam

`EvidenceLedgerReader.query_observable(TrainingDataQuery(observable=...))` returns
`LedgerTrainingRow`s whose `feature_vector` is built from each row's originating
`ExperimentSpec` via the SSOT extractor `factory.surrogate.features.extract_features`
(dim-4, `FEATURE_SCHEMA`) and filtered to the requested observable. Stale entries are
excluded by default; provenance is re-verified on read (fail loud, never train on
poisoned data).

## Typical usage

See `tests/test_ledger_typical_usage.py` for a complete integration example.
