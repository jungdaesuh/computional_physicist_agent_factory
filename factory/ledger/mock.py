# mock.py — In-memory Evidence Ledger pre-seeded from fixtures (spec 012 §32/§10).
#
# `Ledger(mock_mode=True)` opens an EMPTY in-memory SQLite DB. For local debugging,
# tests, and the `python -m factory.ledger ... --mock-mode` CLI path, the documented
# contract is a ledger PRE-SEEDED with the fixture entries in
# `factory/ledger/fixtures/seed_entries.jsonl` (≥6 entries spanning all four results,
# with/without dissent, with/without relitigate_if). This module builds exactly that:
# an in-memory Ledger whose artifact sidecars live under a throwaway temp directory so
# the canonical JSON-is-source-of-truth read path (get_by_hash verifies on read) works
# identically to a live ledger.

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path

from factory.artifacts.api import EvidenceLedgerEntry
from factory.ledger.api import Ledger

logger = logging.getLogger("factory.ledger.mock")

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "seed_entries.jsonl"


def load_seed_entries() -> list[EvidenceLedgerEntry]:
    """Parse + verify every fixture entry from seed_entries.jsonl (newest definition wins).

    Each line is a full EvidenceLedgerEntry; `from_json` validates the schema and the
    entry's own `verify_self` confirms its provenance hash, so a drifted fixture fails
    loudly here rather than seeding a corrupt mock.
    """
    logger.info("load_seed_entries() from %s", _FIXTURES)
    if not _FIXTURES.exists():
        raise FileNotFoundError(f"Ledger seed fixtures not found at {_FIXTURES}")
    entries: list[EvidenceLedgerEntry] = []
    with _FIXTURES.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            entry = EvidenceLedgerEntry.from_json(json.loads(line))
            entry.verify_self()
            entries.append(entry)
    return entries


def build_mock_ledger(artifact_root: Path | None = None) -> Ledger:
    """Return an in-memory Ledger pre-seeded from the fixtures (spec §32).

    The artifact sidecars are written under ``artifact_root`` (a fresh temp directory
    by default) so the standard verify-on-read path is exercised. Callers that want an
    empty in-memory ledger should construct ``Ledger(mock_mode=True)`` directly.
    """
    root = artifact_root or Path(tempfile.mkdtemp(prefix="ledger-mock-"))
    ledger = Ledger(mock_mode=True, artifact_root=root)
    for entry in load_seed_entries():
        ledger.insert_entry(entry)
    logger.info("build_mock_ledger seeded %s artifact_root=%s", _FIXTURES.name, root)
    return ledger


__all__ = ["build_mock_ledger", "load_seed_entries"]
