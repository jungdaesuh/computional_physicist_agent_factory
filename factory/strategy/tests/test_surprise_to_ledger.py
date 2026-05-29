# test_surprise_to_ledger.py — P0-1 seam: attribute_surprise -> ledger surprise_bits
#
# Proves the module's headline output reaches the ledger: the surprise returned by
# attribute_surprise is written to the cycle's EvidenceLedgerEntry via the STABLE
# Ledger.update_surprise seam (spec 016 §1 / §5.3 step 6 / FIX_PLAN §26.2). A real
# Ledger (mock_mode in-memory) is used as the sink — it structurally satisfies the
# LedgerSurpriseSink Protocol — so this asserts on observable ledger state, not a mock.

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from datetime import UTC, datetime

import pytest

from factory.artifacts.core import CycleId
from factory.artifacts.results import EvidenceLedgerEntry
from factory.artifacts.strategies import StrategyCycleEvidence, StrategyKind
from factory.ledger.api import EntryNotFound, Ledger
from factory.strategy.archive import MockGuideLLM, StrategyArchive
from factory.strategy.strategy_config import StrategyArchiveConfig

_ZERO_HASH = "0" * 64


@pytest.fixture
def archive() -> Generator[StrategyArchive, None, None]:
    conn = sqlite3.connect(":memory:")
    yield StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=MockGuideLLM(bool_responses=[False] * 5 + [True] * 5),
        experiment_id=1,
        problem_id="stellarator",
    )
    conn.close()


def _evidence(strategy_sha: str) -> StrategyCycleEvidence:
    evidence = StrategyCycleEvidence(
        artifact_type="strategy_cycle_evidence",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        strategy_sha=strategy_sha,
        cycle_id=CycleId("cycle-ledger"),
        best_objective=-1.5,
        best_feasibility_distance=0.1,
        feasible_count=2,
        constraint_overshoots={},
    )
    return evidence.model_copy(update={"provenance_hash": evidence.compute_hash()})


@pytest.mark.anyio
async def test_attribute_surprise_writes_surprise_bits_to_ledger_entry(
    archive: StrategyArchive,
) -> None:
    """The cycle's surprise lands on the ledger entry's surprise index via update_surprise.

    `update_surprise` populates the entries.surprise_bits index column (the same surface
    the ledger's own typical-usage test verifies via top_high_surprise_with_dependents);
    surprise_bits is hash-excluded post-hoc metadata, so the immutable JSON sidecar keeps
    its original value while the index reflects the attributed surprise.
    """
    ledger = Ledger(mock_mode=True)
    entry = EvidenceLedgerEntry.from_fixture("typical").model_copy(
        update={"surprise_bits": None}
    )
    entry_hash = ledger.insert_entry(entry)
    assert ledger.top_high_surprise_with_dependents(k=5)[0].surprise_bits is None

    sha = archive.add_strategy("# Strategy\nrefine grid.", (), StrategyKind.NOVEL)
    returned = await archive.attribute_surprise(
        sha, _evidence(sha), ledger_sink=ledger, entry_hash=entry_hash
    )

    # The attributed surprise (> 0) is now the entry's indexed surprise_bits.
    assert returned > 0.0
    indexed = ledger.top_high_surprise_with_dependents(k=5)
    assert indexed[0].entry_hash == entry_hash
    assert indexed[0].surprise_bits == pytest.approx(returned)
    ledger.close()


@pytest.mark.anyio
async def test_attribute_surprise_without_sink_does_not_touch_ledger(
    archive: StrategyArchive,
) -> None:
    """Omitting the sink keeps the legacy behavior: a float is returned, no write occurs."""
    sha = archive.add_strategy("# Strategy\nrefine grid.", (), StrategyKind.NOVEL)
    returned = await archive.attribute_surprise(sha, _evidence(sha))
    assert returned > 0.0


@pytest.mark.anyio
async def test_unknown_entry_hash_raises_loud_via_sink(archive: StrategyArchive) -> None:
    """An unknown entry_hash surfaces the ledger's loud EntryNotFound, not a swallow."""
    ledger = Ledger(mock_mode=True)
    sha = archive.add_strategy("# Strategy\nrefine grid.", (), StrategyKind.NOVEL)
    with pytest.raises(EntryNotFound):
        await archive.attribute_surprise(
            sha, _evidence(sha), ledger_sink=ledger, entry_hash="0" * 64
        )
    ledger.close()
