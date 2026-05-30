# test_triggers.py — relitigation trigger behavior (Phase B Lap 2).
#
# These tests exercise the OBSERVABLE behavior of the relitigation trigger functions
# against real on-disk signals (a persisted entry artifact + a persisted
# domain_scope.json), NOT mocks: a trigger answers "has the world moved since this
# finding was recorded?" and must return False on no-change and True on positive
# evidence of the specific change it watches.
#
# The headline coverage is the Lap-2 SCOPE-EXPANSION REVIVAL LOOP: a G1.5 hypothesis
# parked because its metric was simulable only OUT of the DomainScope (provenance
# simulator_id is None) must be revived by ``domain_scope_expanded`` once C5 WIDENS the
# persisted scope — i.e. the trigger is False right after parking and True after the
# scope's ``created_at`` watermark advances. The simulator-pinned cross-validation branch
# (an entry that DID run a simulator) must keep its allowed_simulator_ids membership
# behavior, and ``catalog_simulator_added`` must be unaffected.

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.artifacts import (
    EvidenceLedgerEntry,
    EvidenceResult,
    HypothesisId,
    ProvenanceBlock,
    RelitigationTrigger,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.ledger import Ledger
from factory.ledger.triggers import catalog_simulator_added, domain_scope_expanded
from factory.state_machine.domain import (
    parse_domain_scope_config,
    persist_domain_scope,
    update_domain_scope,
)

_PARK_TS = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)
_METRIC = "force_balance_residual"


def _hashed[T: _ArtifactBase](artifact: T) -> T:
    """Return ``artifact`` with its provenance_hash recomputed (test builder)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _parked_entry(*, simulator_id: SimulatorId | None) -> EvidenceLedgerEntry:
    """A terminal ledger entry; ``simulator_id=None`` models a G1.5 scope-park.

    A G1.5 scope-parked cycle ran NO simulator (it parked before G2.5), so its
    ProvenanceBlock pins ``simulator_id=None`` exactly as the state machine's
    ``_terminal_provenance_uncertainty`` does. A simulator-pinned entry models a
    cross-validation finding that DID run a simulator.
    """
    trigger = RelitigationTrigger(
        condition="the domain scope was expanded to cover this hypothesis",
        check_fn="factory.ledger.triggers.domain_scope_expanded",
        last_evaluated_at=None,
        currently_satisfied=False,
    )
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=_PARK_TS,
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("HYP-001"),
        result=EvidenceResult.INCONCLUSIVE,
        terminal_state="terminate_parked_for_scope_expansion",
        provenance=ProvenanceBlock(
            code_hash="1" * 64,
            env_hash="2" * 64,
            input_hash="3" * 64,
            seed=None,
            simulator_id=simulator_id,
            simulator_version=None if simulator_id is None else "v1.0",
            container_sha=None,
        ),
        uncertainty=UncertaintyBlock(
            metric_name=_METRIC,
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        ),
        relitigate_if=(trigger,),
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return _hashed(entry)


def _persist_scope_at(
    path: Path, *, created_at: datetime, allowed_simulator_ids: tuple[str, ...]
) -> None:
    """Persist a domain_scope.json with the given watermark + allowed simulators."""
    scope = parse_domain_scope_config(
        {
            "created_at": created_at.isoformat(),
            "allowed_domains": ["stellarator-mhd"],
            "allowed_simulator_ids": list(allowed_simulator_ids),
            "expansion_criteria": [],
        }
    )
    persist_domain_scope(scope, path)


def test_scope_park_revives_only_after_the_scope_is_mutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A G1.5 scope-parked entry: False before any scope change, True after C5 widens it.

    This is the Lap-2 acceptance criterion. The parked entry pinned no simulator, so the
    trigger keys on the scope's ``created_at`` watermark: it stays False while the scope
    was last written at/before the entry parked, and flips True once a C5 mutation
    advances the persisted scope's watermark past the entry's ``created_at``.
    """
    scope_path = tmp_path / "domain_scope.json"
    monkeypatch.setenv("FACTORY_DOMAIN_SCOPE", str(scope_path))

    with Ledger(db_path=tmp_path / "park.db", artifact_root=tmp_path) as ledger:
        entry_hash = ledger.insert_entry(_parked_entry(simulator_id=None))

        # The scope persisted AS OF the park (same instant) has not moved since: no revival.
        scope = parse_domain_scope_config(
            {
                "created_at": _PARK_TS.isoformat(),
                "allowed_domains": ["stellarator-mhd"],
                "allowed_simulator_ids": [],
                "expansion_criteria": [],
            }
        )
        persist_domain_scope(scope, scope_path)
        assert domain_scope_expanded(entry_hash, str(ledger._cycle_id), tmp_path) is False

        # C5 WIDENS the scope: update_domain_scope advances created_at to write-time
        # (a fixed clock STRICTLY after the park) and persists the new scope.
        after_park = _PARK_TS + timedelta(days=1)
        widened = update_domain_scope(scope, {"add_domains": ["dft"]}, clock=lambda: after_park)
        persist_domain_scope(widened, scope_path)

        assert domain_scope_expanded(entry_hash, str(ledger._cycle_id), tmp_path) is True


def test_scope_park_revival_round_trips_through_evaluate_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: the parked entry's persisted trigger flips False->True via the ledger.

    Exercises the production resolution path (``Ledger.evaluate_triggers`` resolves the
    entry's recorded ``check_fn`` through the audited registry) so the revival the G0
    re-entry depends on is proven, not just the bare function.
    """
    scope_path = tmp_path / "domain_scope.json"
    monkeypatch.setenv("FACTORY_DOMAIN_SCOPE", str(scope_path))

    with Ledger(db_path=tmp_path / "rt.db", artifact_root=tmp_path) as ledger:
        entry_hash = ledger.insert_entry(_parked_entry(simulator_id=None))
        _persist_scope_at(scope_path, created_at=_PARK_TS, allowed_simulator_ids=())

        before = ledger.evaluate_triggers([entry_hash])
        assert before[0].error is None
        assert before[0].new_state is False

        _persist_scope_at(
            scope_path, created_at=_PARK_TS + timedelta(days=3), allowed_simulator_ids=()
        )
        after = ledger.evaluate_triggers([entry_hash])
        assert after[0].new_state is True  # the parked hypothesis is now revivable at G0


def test_scope_park_not_revived_when_scope_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No persisted scope -> no revival (a trigger fires only on positive evidence)."""
    scope_path = tmp_path / "domain_scope.json"
    monkeypatch.setenv("FACTORY_DOMAIN_SCOPE", str(scope_path))
    with Ledger(db_path=tmp_path / "absent.db", artifact_root=tmp_path) as ledger:
        entry_hash = ledger.insert_entry(_parked_entry(simulator_id=None))
        assert domain_scope_expanded(entry_hash, str(ledger._cycle_id), tmp_path) is False


def test_simulator_pinned_branch_fires_on_new_allowed_simulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry that DID run a simulator keeps the allowed_simulator_ids membership rule.

    The cross-validation revival path is unchanged: the trigger ignores the watermark for
    a simulator-pinned entry and fires iff the scope admits a simulator the entry did not
    use. A scope listing only the entry's own simulator does NOT fire; adding a second one
    does — even though the scope's watermark predates the entry (proving the pinned branch
    does not consult created_at).
    """
    scope_path = tmp_path / "domain_scope.json"
    monkeypatch.setenv("FACTORY_DOMAIN_SCOPE", str(scope_path))
    pinned = SimulatorId("vmecpp")

    with Ledger(db_path=tmp_path / "pinned.db", artifact_root=tmp_path) as ledger:
        entry_hash = ledger.insert_entry(_parked_entry(simulator_id=pinned))

        # Scope written BEFORE the entry parked, listing only the entry's own simulator.
        _persist_scope_at(
            scope_path,
            created_at=_PARK_TS - timedelta(days=5),
            allowed_simulator_ids=(str(pinned),),
        )
        assert domain_scope_expanded(entry_hash, str(ledger._cycle_id), tmp_path) is False

        # The scope now admits a DIFFERENT simulator -> a cross-validation re-attempt is
        # possible, so the trigger fires (independent of the stale watermark).
        _persist_scope_at(
            scope_path,
            created_at=_PARK_TS - timedelta(days=5),
            allowed_simulator_ids=(str(pinned), "su2"),
        )
        assert domain_scope_expanded(entry_hash, str(ledger._cycle_id), tmp_path) is True


def test_catalog_simulator_added_unaffected_by_scope_trigger_change(tmp_path: Path) -> None:
    """``catalog_simulator_added`` still fires on a real catalog signal (no regression).

    A lack-of-tooling park (simulator_id None) is revived by a NEW catalog simulator
    computing its observable — orthogonal to the scope trigger. Proven against a real
    read-only catalog registry at the conventional ``<artifact_root>/catalog`` path.
    """
    import sqlite3

    with Ledger(db_path=tmp_path / "cat.db", artifact_root=tmp_path) as ledger:
        entry_hash = ledger.insert_entry(_parked_entry(simulator_id=None))

        # No catalog yet -> not revived.
        assert catalog_simulator_added(entry_hash, str(ledger._cycle_id), tmp_path) is False

        catalog_dir = tmp_path / "catalog"
        catalog_dir.mkdir(parents=True, exist_ok=True)
        registry = catalog_dir / "registry.sqlite"
        conn = sqlite3.connect(registry)
        conn.execute(
            "CREATE TABLE catalog_entries (simulator_id TEXT PRIMARY KEY, "
            "manifest_path TEXT, status TEXT)"
        )
        conn.execute("CREATE TABLE catalog_observables (simulator_id TEXT, observable TEXT)")
        conn.execute("INSERT INTO catalog_entries VALUES ('vmecpp', 'vmecpp.json', 'active')")
        conn.execute("INSERT INTO catalog_observables VALUES ('vmecpp', ?)", (_METRIC,))
        conn.commit()
        conn.close()

        assert catalog_simulator_added(entry_hash, str(ledger._cycle_id), tmp_path) is True
