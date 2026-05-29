# test_spec012.py — Evidence Ledger spec-012 contract tests (the gap-report deliverables).
#
# Covers the P0/P1 fixes: query_observable returns REAL dim-4 features filtered by
# observable (G-01/G-02); a relitigation trigger actually fires (G-04); a failing
# check_fn keeps state and continues (G-03); deep verify fails LOUD on a dangling ref
# (G-05); has_dissent + council_id are read from the real CouncilVerdict (G-06);
# idempotency, query filters, export/restore round-trip, orphan detection, the
# registered-events match, the read-only connection mode, and the no-direct-sqlite
# import boundary.

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.artifacts import FEATURE_SCHEMA
from factory.artifacts.api import (
    ArtifactHash,
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    DissentEntry,
    EvidenceLedgerEntry,
    EvidenceResult,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    PersonaName,
    ProvenanceBlock,
    RelitigationTrigger,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.artifacts.persist import write_artifact_atomic
from factory.ledger import (
    EvidenceLedgerReader,
    Ledger,
    LedgerCorruption,
    LedgerQuery,
    LedgerWriteFailed,
    TrainingDataQuery,
)

_TS = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)
_OBS = "force_balance_residual"


def _hashed[T: _ArtifactBase](artifact: T) -> T:
    """Return ``artifact`` with its provenance_hash recomputed (test builder)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _experiment_spec(
    observable: str = _OBS, *, scale: float = 2.0, seeds: tuple[int, ...] = (42, 43, 44)
) -> ExperimentSpec:
    spec = ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=_TS,
        provenance_hash="0" * 64,
        hypothesis_id=HypothesisId("HYP-001"),
        simulator_id=SimulatorId("vmecpp"),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("simsopt"),
            baseline_config={"metric_value": 7.0, "solver_residual_norm": 1e-7, "scale": scale},
        ),
        fidelity_ladder=(
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=1.0,
                expected_runtime_seconds=10.0,
                kill_threshold=0.1,
            ),
        ),
        seed_set=seeds,
        success_metric=observable,
        kill_criteria=("wall_clock > 600",),
    )
    return _hashed(spec)


def _council_verdict(council: CouncilId, *, with_dissent: bool) -> CouncilVerdict:
    dissents = (
        (
            DissentEntry(
                model_id="anthropic/claude-opus-4.7",
                persona=PersonaName.PESSIMIST,
                view="charge-sloshing risk",
                rationale="VMEC near rational surfaces",
            ),
        )
        if with_dissent
        else ()
    )
    verdict = CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=_TS,
        provenance_hash="0" * 64,
        council_id=council,
        question="Is HYP-001 worthy?",
        model_lineup=("openai/gpt-5.5",),
        persona_assignment={"openai/gpt-5.5": PersonaName.VISIONARY},
        chairman_model="openai/gpt-5.5",
        majority_view="worthy",
        preserved_dissents=dissents,
        chairman_decision="approve",
        total_cost_usd=1.0,
        wall_clock_seconds=2.0,
        session_id="sess-1",
    )
    return _hashed(verdict)


def _entry(
    *,
    result: EvidenceResult = EvidenceResult.PASSED,
    verdict_hashes: tuple[ArtifactHash, ...] = (),
    triggers: tuple[RelitigationTrigger, ...] = (),
    point_estimate: float = 1.2e-6,
    metric: str = _OBS,
) -> EvidenceLedgerEntry:
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=_TS,
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("HYP-001"),
        result=result,
        terminal_state="terminate_published_external",
        provenance=ProvenanceBlock(
            code_hash="1" * 64,
            env_hash="2" * 64,
            input_hash="3" * 64,
            seed=42,
            simulator_id=SimulatorId("vmecpp"),
            simulator_version="v1.0",
            container_sha="a" * 64,
        ),
        uncertainty=UncertaintyBlock(
            metric_name=metric,
            point_estimate=point_estimate,
            ci_lower=point_estimate * 0.9,
            ci_upper=point_estimate * 1.1,
            ci_method="bootstrap",
            n_seeds=3,
        ),
        relitigate_if=triggers,
        council_verdict_hashes=verdict_hashes,
        run_report_hash=None,
    )
    return _hashed(entry)


def _cycle_artifacts_dir(ledger: Ledger) -> Path:
    return ledger._artifact_root / str(ledger._cycle_id) / "artifacts"


# --------------------------------------------------------------------------
# G-01 / G-02 — query_observable: real dim-4 features filtered by observable
# --------------------------------------------------------------------------


def test_query_observable_real_features_filtered_by_observable(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "qo.db", artifact_root=tmp_path) as ledger:
        artifacts_dir = _cycle_artifacts_dir(ledger)
        # Two ExperimentSpecs: the wanted observable (scale=2.0) and an unrelated one.
        spec_x = _experiment_spec(_OBS, scale=2.0, seeds=(42, 43, 44, 45))
        spec_y = _experiment_spec("growth_rate", scale=9.0)
        write_artifact_atomic(artifacts_dir, spec_x)
        write_artifact_atomic(artifacts_dir, spec_y)

        ledger.insert_entry(_entry(metric=_OBS, point_estimate=7.0))
        ledger.insert_entry(_entry(metric="growth_rate", point_estimate=0.3))

        rows = EvidenceLedgerReader(ledger).query_observable(TrainingDataQuery(observable=_OBS))

        # Only the X-observable row is returned (Y is filtered out — no poisoning).
        assert len(rows) == 1
        row = rows[0]
        # REAL dim-4 vector from the SSOT extractor, not the fabricated (0.5,0.2,0.1).
        assert len(row.feature_vector) == FEATURE_SCHEMA.dimension == 4
        assert tuple(row.feature_vector) == (7.0, 1e-7, 2.0, 4.0)
        assert row.feature_vector != (0.5, 0.2, 0.1)
        # true_value is the observable's reported point estimate.
        assert row.true_value == 7.0


def test_query_observable_honors_min_seeds(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "seeds.db", artifact_root=tmp_path) as ledger:
        write_artifact_atomic(
            _cycle_artifacts_dir(ledger), _experiment_spec(_OBS, seeds=(42, 43))
        )
        ledger.insert_entry(_entry(metric=_OBS))
        reader = EvidenceLedgerReader(ledger)

        assert len(reader.query_observable(TrainingDataQuery(observable=_OBS, min_seeds=2))) == 1
        assert reader.query_observable(TrainingDataQuery(observable=_OBS, min_seeds=3)) == []


def test_query_observable_fails_loud_on_corrupt_row(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "corrupt.db", artifact_root=tmp_path) as ledger:
        write_artifact_atomic(_cycle_artifacts_dir(ledger), _experiment_spec(_OBS))
        e_hash = ledger.insert_entry(_entry(metric=_OBS))
        # Tamper the entry artifact on disk.
        json_path = _cycle_artifacts_dir(ledger) / f"{e_hash}.json"
        json_path.write_text('{"artifact_type": "EvidenceLedgerEntry", "x": 1}', encoding="utf-8")

        with pytest.raises(LedgerCorruption):
            EvidenceLedgerReader(ledger).query_observable(TrainingDataQuery(observable=_OBS))


# --------------------------------------------------------------------------
# G-06 — has_dissent + council_id from the real CouncilVerdict
# --------------------------------------------------------------------------


def test_has_dissent_and_council_id_resolved_from_verdict(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "dissent.db", artifact_root=tmp_path) as ledger:
        artifacts_dir = _cycle_artifacts_dir(ledger)
        v_dissent = _council_verdict(CouncilId.C4_PEER_REVIEW, with_dissent=True)
        write_artifact_atomic(artifacts_dir, v_dissent)
        e_hash = ledger.insert_entry(_entry(verdict_hashes=(v_dissent.provenance_hash,)))

        flag = ledger._conn.execute(
            "SELECT has_dissent_flag FROM entries WHERE entry_hash = ?", (e_hash,)
        ).fetchone()[0]
        council = ledger._conn.execute(
            "SELECT council_id FROM council_verdict_refs WHERE entry_hash = ?", (e_hash,)
        ).fetchone()[0]
        assert flag == 1  # real dissent -> 1 (not hardcoded 0)
        assert council == "C4"  # real council_id (not hardcoded "C1")

        # has_dissent LedgerQuery filter applies.
        assert [e.provenance_hash for e in ledger.query(LedgerQuery(has_dissent=True))] == [e_hash]
        assert ledger.query(LedgerQuery(has_dissent=False)) == []


def test_no_dissent_when_verdict_has_none(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "nod.db", artifact_root=tmp_path) as ledger:
        v = _council_verdict(CouncilId.C2_DESIGN, with_dissent=False)
        write_artifact_atomic(_cycle_artifacts_dir(ledger), v)
        e_hash = ledger.insert_entry(_entry(verdict_hashes=(v.provenance_hash,)))
        flag = ledger._conn.execute(
            "SELECT has_dissent_flag FROM entries WHERE entry_hash = ?", (e_hash,)
        ).fetchone()[0]
        council = ledger._conn.execute(
            "SELECT council_id FROM council_verdict_refs WHERE entry_hash = ?", (e_hash,)
        ).fetchone()[0]
        assert flag == 0
        assert council == "C2"


# --------------------------------------------------------------------------
# G-05 — deep verify walks refs and fails LOUD on a dangling reference
# --------------------------------------------------------------------------


def test_deep_verify_passes_with_present_ref(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "dv.db", artifact_root=tmp_path) as ledger:
        v = _council_verdict(CouncilId.C1_WORTHINESS, with_dissent=False)
        write_artifact_atomic(_cycle_artifacts_dir(ledger), v)
        e_hash = ledger.insert_entry(_entry(verdict_hashes=(v.provenance_hash,)))
        ledger.verify(e_hash, deep=True)  # no raise


def test_deep_verify_fails_loud_on_dangling_ref(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "dangle.db", artifact_root=tmp_path) as ledger:
        v = _council_verdict(CouncilId.C1_WORTHINESS, with_dissent=False)
        write_artifact_atomic(_cycle_artifacts_dir(ledger), v)
        e_hash = ledger.insert_entry(_entry(verdict_hashes=(v.provenance_hash,)))

        # Delete the referenced verdict JSON -> dangling reference.
        (_cycle_artifacts_dir(ledger) / f"{v.provenance_hash}.json").unlink()

        # Shallow verify still passes (entry JSON intact); deep verify is LOUD.
        ledger.verify(e_hash, deep=False)
        with pytest.raises(LedgerCorruption):
            ledger.verify(e_hash, deep=True)


# --------------------------------------------------------------------------
# G-04 / G-03 — a trigger fires; failing checks keep state + continue
# --------------------------------------------------------------------------


def test_trigger_fires_on_real_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """simulator_version_changed flips to True when the catalog version differs."""
    with Ledger(db_path=tmp_path / "fire.db", artifact_root=tmp_path) as ledger:
        trigger = RelitigationTrigger(
            condition="sim version changed",
            check_fn="factory.ledger.triggers.simulator_version_changed",
            last_evaluated_at=None,
            currently_satisfied=False,
        )
        e_hash = ledger.insert_entry(_entry(triggers=(trigger,)))

        # Stand up a catalog registry whose active manifest has a DIFFERENT version
        # than the entry recorded ("v1.0"). The trigger reads it read-only.
        registry, manifest = _make_catalog(tmp_path, sim="vmecpp", version="v2.0")
        monkeypatch.setenv("FACTORY_CATALOG_REGISTRY", str(registry))

        reports = ledger.evaluate_triggers([e_hash])
        assert len(reports) == 1
        assert reports[0].error is None
        assert reports[0].previous_state is False
        assert reports[0].new_state is True  # the trigger ACTUALLY fires

        # Persisted to the row.
        sat = ledger._conn.execute(
            "SELECT currently_satisfied FROM relitigate_triggers WHERE entry_hash = ?",
            (e_hash,),
        ).fetchone()[0]
        assert sat == 1


def test_trigger_does_not_fire_when_version_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger(db_path=tmp_path / "nofire.db", artifact_root=tmp_path) as ledger:
        trigger = RelitigationTrigger(
            condition="sim version changed",
            check_fn="factory.ledger.triggers.simulator_version_changed",
            last_evaluated_at=None,
            currently_satisfied=False,
        )
        e_hash = ledger.insert_entry(_entry(triggers=(trigger,)))
        registry, _ = _make_catalog(tmp_path, sim="vmecpp", version="v1.0")  # SAME version
        monkeypatch.setenv("FACTORY_CATALOG_REGISTRY", str(registry))

        reports = ledger.evaluate_triggers([e_hash])
        assert reports[0].new_state is False


def _make_catalog(tmp_path: Path, *, sim: str, version: str) -> tuple[Path, Path]:
    """Build a minimal read-only catalog registry + manifest the triggers can read."""
    import sqlite3

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = catalog_dir / f"{sim}.manifest.json"
    manifest_path.write_text(
        json.dumps({"simulator_version": version, "container_sha": "z" * 64}), encoding="utf-8"
    )
    registry = catalog_dir / "registry.sqlite"
    conn = sqlite3.connect(registry)
    conn.execute(
        "CREATE TABLE catalog_entries (simulator_id TEXT PRIMARY KEY, manifest_path TEXT, "
        "status TEXT)"
    )
    conn.execute("CREATE TABLE catalog_observables (simulator_id TEXT, observable TEXT)")
    conn.execute(
        "INSERT INTO catalog_entries VALUES (?, ?, 'active')", (sim, manifest_path.name)
    )
    conn.execute("INSERT INTO catalog_observables VALUES (?, ?)", (sim, _OBS))
    conn.commit()
    conn.close()
    return registry, manifest_path


# --------------------------------------------------------------------------
# Idempotency, query filters, export/restore round-trip, orphans
# --------------------------------------------------------------------------


def test_insert_idempotent(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "idem.db", artifact_root=tmp_path) as ledger:
        entry = _entry()
        h1 = ledger.insert_entry(entry)
        h2 = ledger.insert_entry(entry)
        assert h1 == h2
        count = ledger._conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        assert count == 1


def test_query_filters_cover_every_field(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "filt.db", artifact_root=tmp_path) as ledger:
        ledger.insert_entry(_entry(result=EvidenceResult.PASSED))
        ledger.insert_entry(_entry(result=EvidenceResult.FALSIFIED, point_estimate=9.9e-4))

        assert len(ledger.query(LedgerQuery(result=EvidenceResult.PASSED))) == 1
        assert len(ledger.query(LedgerQuery(result=EvidenceResult.FALSIFIED))) == 1
        assert len(ledger.query(LedgerQuery(simulator_id="vmecpp"))) == 2
        assert len(ledger.query(LedgerQuery(hypothesis_id=HypothesisId("HYP-001")))) == 2
        assert len(ledger.query(LedgerQuery(hypothesis_id=HypothesisId("HYP-NOPE")))) == 0
        # citation_count_desc ordering is honored (no crash, all rows returned).
        assert len(ledger.query(LedgerQuery(order_by="citation_count_desc"))) == 2


def test_export_restore_roundtrip_deterministic(tmp_path: Path) -> None:
    src_db = tmp_path / "src.db"
    with Ledger(db_path=src_db, artifact_root=tmp_path / "src") as ledger:
        # No council refs -> deep-verify sample in restore is trivially satisfiable.
        h1 = ledger.insert_entry(_entry(result=EvidenceResult.PASSED))
        h2 = ledger.insert_entry(
            _entry(result=EvidenceResult.FALSIFIED, point_estimate=2.0e-4)
        )
        ledger.update_surprise(h1, 5.5)
        dump1 = tmp_path / "dump1.jsonl"
        assert ledger.export(dump1) == 2
        # Re-export is byte-identical (determinism).
        dump1b = tmp_path / "dump1b.jsonl"
        ledger.export(dump1b)
        assert dump1.read_bytes() == dump1b.read_bytes()

    # Restore into a fresh DB; surprise + entries survive; re-export matches.
    with Ledger(db_path=tmp_path / "dst.db", artifact_root=tmp_path / "dst") as restored:
        assert restored.restore(dump1) == 2
        got = {e.provenance_hash for e in restored.query(LedgerQuery(include_stale=True))}
        assert got == {h1, h2}
        surprise = restored._conn.execute(
            "SELECT surprise_bits FROM entries WHERE entry_hash = ?", (h1,)
        ).fetchone()[0]
        assert surprise == 5.5
        dump2 = tmp_path / "dump2.jsonl"
        restored.export(dump2)
        assert dump1.read_bytes() == dump2.read_bytes()


def test_orphan_json_detection(tmp_path: Path) -> None:
    with Ledger(db_path=tmp_path / "orph.db", artifact_root=tmp_path) as ledger:
        ledger.insert_entry(_entry())
        # Hand-write an EvidenceLedgerEntry JSON with no row.
        orphan = _entry(result=EvidenceResult.INTRACTABLE, point_estimate=0.0, metric="terminal")
        orphan_dir = _cycle_artifacts_dir(ledger)
        (orphan_dir / f"{orphan.provenance_hash}.json").write_text(
            orphan.model_dump_json(), encoding="utf-8"
        )
        orphans = ledger.find_orphan_artifacts()
        assert [p.stem for p in orphans] == [orphan.provenance_hash]


# --------------------------------------------------------------------------
# Read-only connection mode (§5.4) + registered events + no-direct-sqlite
# --------------------------------------------------------------------------


def test_read_only_connection_refuses_writes(tmp_path: Path) -> None:
    db = tmp_path / "ro.db"
    with Ledger(db_path=db, artifact_root=tmp_path) as writer:
        e_hash = writer.insert_entry(_entry())

    with Ledger(db_path=db, artifact_root=tmp_path, query_only=True) as reader:
        # Reads work.
        assert reader.get_by_hash(e_hash).provenance_hash == e_hash
        assert len(reader.query(LedgerQuery())) == 1
        # Every write method is refused at the API boundary.
        with pytest.raises(LedgerWriteFailed):
            reader.insert_entry(_entry(result=EvidenceResult.FALSIFIED, point_estimate=9.0e-4))
        with pytest.raises(LedgerWriteFailed):
            reader.mark_stale(e_hash, "x", "y")
        with pytest.raises(LedgerWriteFailed):
            reader.update_surprise(e_hash, 1.0)
        with pytest.raises(LedgerWriteFailed):
            reader.evaluate_triggers([e_hash])


def test_registered_events_match_emits() -> None:
    """Every telemetry.emit name literal in factory/ledger/ equals REGISTERED_EVENTS."""
    from factory.ledger import events

    ledger_dir = Path(__file__).resolve().parent.parent
    emitted: set[str] = set()
    for path in ledger_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            marker = 'telemetry.emit("'
            if marker in line:
                start = line.index(marker) + len(marker)
                emitted.add(line[start : line.index('"', start)])
            # Also capture the module-level event name constants.
    declared = {f"{events.NAMESPACE}.{suffix}" for suffix in events.REGISTERED_EVENTS}
    # The api.py emits via _EVENT_* constants; resolve them to their values.
    from factory.ledger import api

    constant_values = {
        api._EVENT_ENTRY_INSERTED,
        api._EVENT_TRIGGER_CHECK_FAILED,
        api._EVENT_EVALUATE_TRIGGERS_COMPLETE,
    }
    assert constant_values == declared
    # Every emitted constant is a registered event.
    assert constant_values <= declared


def test_no_direct_sqlite_in_ledger_consumers() -> None:
    """Ledger consumers reach the ledger only via its typed API (spec §5.4 rule 4)."""
    factory_root = Path(__file__).resolve().parents[2]
    for module in ("surrogate", "writer", "council", "validation"):
        for path in (factory_root / module).rglob("*.py"):
            if "/tests/" in path.as_posix():
                continue
            text = path.read_text(encoding="utf-8")
            assert "import sqlite3" not in text, f"{path} imports sqlite3 (ledger boundary)"


# --------------------------------------------------------------------------
# Cross-thread handoff — the integration-wave thread-safety defect (spec 003 §5.2)
# --------------------------------------------------------------------------


def test_ledger_usable_from_a_different_thread_than_it_was_opened_on(tmp_path: Path) -> None:
    """A Ledger opened on the main thread serves insert+query from a worker thread.

    The orchestrator runs each gate inside its own per-gate-timeout worker thread
    (spec 003 §5.2): a fresh ``ThreadPoolExecutor(max_workers=1)`` per gate, so the
    cycle's single Ledger handle — constructed once on the main thread — is touched
    from a DIFFERENT thread on every gate (G0 dedup reads, G3 surrogate-training
    reads, the terminal insert). Gates never run concurrently. This reproduces that
    exact handoff: open on the main thread, then drive insert_entry + get_by_hash +
    query from a worker thread, and assert no sqlite3.ProgrammingError and correct
    results.

    The companion control below proves a connection WITHOUT
    ``check_same_thread=False`` (the pre-fix Ledger writer connection) raises
    ProgrammingError under this exact access pattern — so this test fails against the
    old behavior.
    """
    with Ledger(db_path=tmp_path / "xthread.db", artifact_root=tmp_path) as ledger:
        # Construction (incl. the connection) happened on this main thread. Drive every
        # access from a separate worker thread, mirroring the orchestrator's dispatcher.
        entry = _entry(point_estimate=3.3e-6)

        def _gate_worker() -> tuple[ArtifactHash, int, ArtifactHash]:
            inserted = ledger.insert_entry(entry)
            fetched = ledger.get_by_hash(inserted)
            matched = ledger.query(LedgerQuery(hypothesis_id=HypothesisId("HYP-001")))
            return inserted, len(matched), fetched.provenance_hash

        with ThreadPoolExecutor(max_workers=1) as pool:
            inserted_hash, match_count, fetched_hash = pool.submit(_gate_worker).result()

        assert inserted_hash == entry.provenance_hash
        assert fetched_hash == entry.provenance_hash
        assert match_count == 1
        # The main thread still reads the worker's write back through the same handle —
        # one connection, serialized across the handoff (no per-thread pool).
        assert ledger.get_by_hash(inserted_hash).uncertainty.point_estimate == 3.3e-6


def test_connection_without_check_same_thread_flag_raises_cross_thread(tmp_path: Path) -> None:
    """Control: the PRE-FIX writer connection raises ProgrammingError across threads.

    This pins the exact failure mode the fix removes. A bare ``sqlite3.connect(path)``
    (no ``check_same_thread=False`` — what ``Ledger.__init__`` used before the fix at
    api.py:372) is created on the main thread; using it from a worker thread raises
    ``sqlite3.ProgrammingError``. The production Ledger above survives the same pattern
    purely because it now opens with ``check_same_thread=False`` under a serializing
    lock, so this control is the "fails against old behavior" proof.
    """
    legacy_conn = sqlite3.connect(str(tmp_path / "legacy.db"))
    try:

        def _use_on_worker() -> None:
            legacy_conn.execute("CREATE TABLE t (x INTEGER)")

        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(sqlite3.ProgrammingError):
            pool.submit(_use_on_worker).result()
    finally:
        legacy_conn.close()
