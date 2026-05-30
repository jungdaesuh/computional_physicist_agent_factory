"""Retired-cluster persistence surface (SPEC §3.3 enforcement — T7 typed Ledger API).

The C5 scheduler persists each ``Retire-cluster`` retirement through this typed surface so
the G0 dedup pre-check can suppress a re-entering hypothesis on the SAME ``hypothesis_id``
axis it keys on. The state machine NEVER opens the SQLite file itself (spec 012 §5.4 rule 4)
— retirement persistence stays inside the ledger's integrity boundary.

Tests assert OBSERVABLE store behavior: an empty set initially; what ``retired_cluster_ids``
returns after a record; idempotent (PK-on-hypothesis_id) re-retire refreshes provenance
without duplicating; the empty-input no-op; the immutable frozenset view; and that a
query_only connection still reads the set.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.artifacts import ArtifactHash, HypothesisId
from factory.ledger import Ledger, LedgerWriteFailed, RetiredCluster

_TS = datetime(2026, 5, 29, 12, 0, 0, tzinfo=UTC)
_REC_HASH = ArtifactHash("d" * 64)


def test_retired_cluster_ids_is_empty_on_a_fresh_ledger() -> None:
    """A ledger with no retirement recorded returns the empty (immutable) suppression set."""
    ledger = Ledger(cycle_id=None, mock_mode=True)
    result = ledger.retired_cluster_ids()
    assert result == frozenset()
    assert isinstance(result, frozenset)


def test_record_then_query_returns_the_retired_ids() -> None:
    """Recording retirements makes their ids appear in the suppression set."""
    ledger = Ledger(cycle_id=None, mock_mode=True)
    ledger.record_retired_clusters(
        [HypothesisId("hyp-aaa"), HypothesisId("hyp-bbb")],
        decision_record_hash=_REC_HASH,
        retired_at=_TS,
    )
    assert ledger.retired_cluster_ids() == {
        HypothesisId("hyp-aaa"),
        HypothesisId("hyp-bbb"),
    }


def test_record_empty_is_a_no_op() -> None:
    """A decision that retired nothing records nothing (the suppression set stays empty)."""
    ledger = Ledger(cycle_id=None, mock_mode=True)
    ledger.record_retired_clusters([], decision_record_hash=_REC_HASH, retired_at=_TS)
    assert ledger.retired_cluster_ids() == frozenset()
    assert ledger.list_retired_clusters() == ()


def test_re_retire_is_idempotent_and_refreshes_provenance() -> None:
    """Re-retiring an already-retired cluster refreshes its deciding record, not a duplicate.

    The ``hypothesis_id`` primary key collapses the same cluster retired across two C5
    decisions into ONE durable row whose ``decision_record_hash`` / ``retired_at`` track the
    LATEST deciding record (freshest provenance).
    """
    ledger = Ledger(cycle_id=None, mock_mode=True)
    first_hash = ArtifactHash("1" * 64)
    second_hash = ArtifactHash("2" * 64)
    later = _TS + timedelta(days=14)

    ledger.record_retired_clusters(
        [HypothesisId("hyp-ccc")], decision_record_hash=first_hash, retired_at=_TS
    )
    ledger.record_retired_clusters(
        [HypothesisId("hyp-ccc")], decision_record_hash=second_hash, retired_at=later
    )

    rows = ledger.list_retired_clusters()
    assert rows == (
        RetiredCluster(
            hypothesis_id=HypothesisId("hyp-ccc"),
            decision_record_hash=second_hash,
            retired_at=later,
        ),
    )


def test_list_retired_clusters_is_newest_first() -> None:
    """The audit listing orders retirements newest-first by ``retired_at``."""
    ledger = Ledger(cycle_id=None, mock_mode=True)
    older = _TS
    newer = _TS + timedelta(days=30)
    ledger.record_retired_clusters(
        [HypothesisId("hyp-old")], decision_record_hash=_REC_HASH, retired_at=older
    )
    ledger.record_retired_clusters(
        [HypothesisId("hyp-new")], decision_record_hash=_REC_HASH, retired_at=newer
    )

    rows = ledger.list_retired_clusters()
    assert [r.hypothesis_id for r in rows] == [
        HypothesisId("hyp-new"),
        HypothesisId("hyp-old"),
    ]


def test_record_retired_clusters_refused_on_query_only_connection(tmp_path: Path) -> None:
    """A read-only ledger refuses the write at the typed boundary (spec 012 §5.4 rule 2)."""
    db_path = tmp_path / "ledger.db"
    # Bootstrap the schema with a writer, then re-open read-only.
    writer = Ledger(db_path=db_path, cycle_id=None, artifact_root=tmp_path)
    writer.record_retired_clusters(
        [HypothesisId("hyp-rw")], decision_record_hash=_REC_HASH, retired_at=_TS
    )

    reader = Ledger(db_path=db_path, cycle_id=None, artifact_root=tmp_path, query_only=True)
    # The read path still works on a query_only connection.
    assert reader.retired_cluster_ids() == {HypothesisId("hyp-rw")}
    # The write path is refused LOUDLY.
    with pytest.raises(LedgerWriteFailed):
        reader.record_retired_clusters(
            [HypothesisId("hyp-blocked")], decision_record_hash=_REC_HASH, retired_at=_TS
        )
