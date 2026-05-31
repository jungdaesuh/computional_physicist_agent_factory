"""C5 program-direction scheduler: cadence + the four chairman decisions (spec 003 §5.5, §7 #6).

``C5Scheduler.tick()`` runs the slow-cadence program-direction council only when its
cadence has elapsed, then applies the chairman decision to the ``DomainScope``:
  - ``approve`` / ``qualified`` -> apply the council's recommended domain shifts;
  - ``reject`` -> record only, no scope change;
  - ``no_consensus`` -> NO scope change AND emit ``factory.state_machine.c5_no_consensus``.

The live council call is injected as a ``council_runner`` (the same seam philosophy
as the gate dispatchers), so this runs with NO live LLM call. The clock is injected
for deterministic cadence. Assertions are on observable state: the scheduler's
resulting ``domain_scope``, whether a due tick returned a verdict, and the emitted
telemetry event on disk. One behavior per test (DAMP).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.artifacts import (
    CouncilId,
    CouncilVerdict,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    HypothesisId,
    ProvenanceBlock,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.budget import BudgetTracker
from factory.catalog.api import DomainName, ObservableName
from factory.ledger import Ledger, LedgerQuery
from factory.state_machine.api import (
    QUALIFIED_TRACK_CRITERION,
    C5Context,
    C5CouncilRunner,
    C5Scheduler,
    CrossSimCoverageReader,
)
from factory.state_machine.c5 import StrategyArchiveSummary
from factory.state_machine.domain import load_domain_scope
from factory.state_machine.expansion_criteria import CriterionEvaluation


@pytest.fixture(autouse=True)
def _isolate_c5_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every C5 scheduler test from an isolated cwd so its on-disk writes stay in tmp.

    The scheduler persists a measurable decision record (under a mock ledger's default
    ``runs/_c5/decisions``) and emits C5 telemetry to ``runs/_c5/cycle.jsonl`` — both
    cwd-relative for a mock/default ledger. Chdir-ing into the test's ``tmp_path`` keeps
    those side effects out of the repo tree. Tests using an absolute ``artifact_root=
    tmp_path`` ledger are unaffected (absolute paths ignore the cwd).
    """
    monkeypatch.chdir(tmp_path)


_CADENCE = timedelta(days=7)
# A strategy summary carrying an approved domain shift; parse_c5_cadence turns the
# "Allowed-domain-shift:" line into the DomainShift that approve/qualified apply.
_SHIFT_SUMMARIES = (
    StrategyArchiveSummary(
        strategy_sha="s1",
        summary_md="Allowed-domain-shift: new_domain | a productive lineage saturated",
    ),
)


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _base_scope() -> DomainScope:
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            allowed_domains=("base_domain",),
            allowed_simulator_ids=(SimulatorId("sim_mock"),),
            expansion_criteria=(),
        )
    )


def _verdict(decision: str) -> CouncilVerdict:
    """A C5 CouncilVerdict carrying ``decision`` as its chairman decision."""
    # The Literal field accepts these four values; the call sites pass valid ones.
    return _finalize(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            council_id=CouncilId.C5_PROGRAM_DIRECTION,
            question="Should the domain scope change?",
            model_lineup=("mock-model",),
            persona_assignment={},
            chairman_model="mock-model",
            majority_view="...",
            preserved_dissents=(),
            chairman_decision=decision,  # type: ignore[arg-type]  # tests pass valid literals
            total_cost_usd=0.0,
            wall_clock_seconds=0.0,
            session_id="c5-session",
        )
    )


def _runner(decision: str) -> C5CouncilRunner:
    """A council_runner that ignores the context and returns a fixed-decision verdict."""

    def _run(context: C5Context) -> CouncilVerdict:
        del context  # the fixed-decision runner ignores the C5 context document
        return _verdict(decision)

    return _run


class _FixedClock:
    """A deterministic clock the scheduler reads; the test advances ``now``."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def test_first_tick_runs_and_then_is_a_noop_until_cadence_elapses() -> None:
    """The first tick runs the council; a second tick before the cadence elapses is a
    no-op (returns None); advancing past the cadence lets it run again."""
    clock = _FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("reject"),
        strategy_summaries=_SHIFT_SUMMARIES,
        clock=clock,
    )

    assert scheduler.tick() is not None  # first tick always runs
    assert scheduler.tick() is None  # same instant: cadence not elapsed -> no-op

    clock.now = clock.now + timedelta(days=8)
    assert scheduler.tick() is not None  # cadence elapsed -> runs again


def test_approve_applies_the_recommended_domain_shift() -> None:
    """An ``approve`` decision folds the council's domain shift into the scope."""
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("approve"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert "new_domain" in scheduler.domain_scope.allowed_domains
    assert "base_domain" in scheduler.domain_scope.allowed_domains


def test_qualified_applies_the_recommended_domain_shift() -> None:
    """A ``qualified`` decision applies the recommendation (like approve, with the
    qualified caveat carried downstream) — the scope gains the shifted domain."""
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=_base_scope(),
        council_runner=_runner("qualified"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert "new_domain" in scheduler.domain_scope.allowed_domains


def test_reject_makes_no_scope_change() -> None:
    """A ``reject`` decision records the verdict but does not mutate the scope."""
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        council_runner=_runner("reject"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains


def test_no_consensus_makes_no_scope_change_and_emits_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``no_consensus`` decision leaves the scope unchanged AND emits the
    factory.state_machine.c5_no_consensus telemetry event (spec §5.5)."""
    # The scheduler writes the no-consensus event under ./runs/_c5/cycle.jsonl; chdir
    # into the tmp dir so the emitted log lands there, not in the repo's runs/.
    monkeypatch.chdir(tmp_path)
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        council_runner=_runner("no_consensus"),
        strategy_summaries=_SHIFT_SUMMARIES,
    )

    scheduler.tick()

    # No scope change.
    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains
    # Every tick now persists a measurable decision record (emitting c5_decision); the
    # no_consensus branch additionally emits c5_no_consensus. Both land in the C5 log.
    log_path = tmp_path / "runs" / "_c5" / "cycle.jsonl"
    assert log_path.exists()
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    assert [event["event"] for event in events] == [
        "factory.state_machine.c5_decision",
        "factory.state_machine.c5_no_consensus",
    ]
    no_consensus = next(
        e for e in events if e["event"] == "factory.state_machine.c5_no_consensus"
    )
    assert no_consensus["payload"]["session_id"] == "c5-session"


def test_no_runner_tick_is_a_cadence_advancing_noop() -> None:
    """With no council_runner injected, a due tick is a no-op (returns None) but still
    advances the cadence — mirroring the StateMachine dispatch seam (no dispatcher =>
    no work)."""
    clock = _FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    scope = _base_scope()
    scheduler = C5Scheduler(
        cadence=_CADENCE,
        ledger=Ledger(cycle_id=None, mock_mode=True),
        domain_scope=scope,
        strategy_summaries=_SHIFT_SUMMARIES,
        clock=clock,
    )

    assert scheduler.tick() is None  # no runner -> no-op
    assert scheduler.domain_scope.allowed_domains == scope.allowed_domains
    # Cadence advanced: an immediate second tick is still a no-op (not "always runs").
    assert scheduler.tick() is None


# ==========================================================================
# Lap 2: enriched C5 context, expand+contract decisions, persistence + lineage,
# and the integrity spot-check (all over a REAL populated ledger).
# ==========================================================================

_TS = datetime(2026, 5, 29, 12, 0, 0, tzinfo=UTC)
_OBS = "force_balance_residual"

# Add a new domain AND retire an existing one in one decision (GC.5/GE.5).
_EXPAND_AND_CONTRACT_SUMMARIES = (
    StrategyArchiveSummary(
        strategy_sha="s-grow",
        summary_md="Allowed-domain-shift: new_domain | adjacent regime opened up",
    ),
    StrategyArchiveSummary(
        strategy_sha="s-retire",
        summary_md="Retire-domain: base_domain | this lineage saturated",
    ),
)


def _entry(
    *,
    hypothesis_id: str,
    result: EvidenceResult,
    point_estimate: float,
) -> EvidenceLedgerEntry:
    """Build a content-addressed EvidenceLedgerEntry for the ledger fixtures.

    ``point_estimate`` discriminates entries (distinct hashes -> distinct rows).
    """
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=_TS,
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId(hypothesis_id),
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
            metric_name=_OBS,
            point_estimate=point_estimate,
            ci_lower=point_estimate * 0.9,
            ci_upper=point_estimate * 1.1,
            ci_method="bootstrap",
            n_seeds=3,
        ),
        relitigate_if=(),
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return _finalize(entry)


class _CapturingRunner:
    """A council_runner that records the C5Context it was handed and returns a verdict."""

    def __init__(self, decision: str) -> None:
        self._decision = decision
        self.context: C5Context | None = None

    def __call__(self, context: C5Context) -> CouncilVerdict:
        self.context = context
        return _verdict(self._decision)


def test_tick_context_carries_the_ledger_audit_signals_and_criteria_evaluations(
    tmp_path: Path,
) -> None:
    """A due tick hands the council a context with the ledger audit rows AND the
    expansion-criteria evaluation built from the live ledger signals (GC.6)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        # A saturated cluster (3 negatives) so saturated_clusters is non-empty, plus a
        # surprising/cited entry so high_surprise has a row.
        for i, res in enumerate(
            (EvidenceResult.FALSIFIED, EvidenceResult.INCONCLUSIVE, EvidenceResult.FALSIFIED)
        ):
            ledger.insert_entry(
                _entry(hypothesis_id="HYP-SAT", result=res, point_estimate=1.0 + i)
            )
        surprising = ledger.insert_entry(
            _entry(hypothesis_id="HYP-SURP", result=EvidenceResult.PASSED, point_estimate=9.0)
        )
        ledger.update_surprise(surprising, 4.0)

        # The scope's expansion_criteria carry one structured predicate; the evaluation
        # must reflect the live saturated-cluster count (1).
        scope = _finalize(
            DomainScope(
                artifact_type="DomainScope",
                created_at=datetime.now(UTC),
                provenance_hash="0" * 64,
                parent_hashes=(),
                allowed_domains=("base_domain",),
                allowed_simulator_ids=(SimulatorId("sim_mock"),),
                expansion_criteria=("max_saturated_clusters:<=0", "a free-text note"),
            )
        )
        runner = _CapturingRunner("reject")
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=scope,
            council_runner=runner,
            strategy_summaries=_SHIFT_SUMMARIES,
            saturation_min_attempts=3,
        )

        scheduler.tick()

    context = runner.context
    assert context is not None
    # The ledger audit signals reached the council.
    assert len(context.saturated_clusters) == 1
    assert context.saturated_clusters[0].hypothesis_id == HypothesisId("HYP-SAT")
    assert len(context.high_surprise) >= 1
    assert any(row.hypothesis_id == HypothesisId("HYP-SURP") for row in context.high_surprise)
    # The expansion-criteria evaluation reflects the LIVE signal: 1 saturated cluster
    # violates "<=0" (not met); the free-text note is met=None.
    by_kind = {e.criterion.kind: e for e in context.criteria_evaluations}
    assert by_kind["max_saturated_clusters"].observed == 1.0
    assert by_kind["max_saturated_clusters"].met is False
    assert by_kind["note"].met is None


def test_approve_expands_and_contracts_the_scope_in_one_decision(tmp_path: Path) -> None:
    """An ``approve`` with an add+remove directive set adds the new domain AND removes the
    retired one (GE.5) — the mutated scope shows both effects."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=_EXPAND_AND_CONTRACT_SUMMARIES,
        )

        scheduler.tick()

        assert "new_domain" in scheduler.domain_scope.allowed_domains  # expanded
        assert "base_domain" not in scheduler.domain_scope.allowed_domains  # contracted


def test_qualified_persists_scope_with_a_chained_parent_hash_and_stamps_qualified(
    tmp_path: Path,
) -> None:
    """A ``qualified`` decision persists domain_scope.json whose parent_hash chains the
    prior scope (GE.4 lineage) AND stamps the qualified_track marker on the persisted
    scope's expansion_criteria (the durable, observable qualified record; no schema change)."""
    scope_path = tmp_path / "domain_scope.json"
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        base = _base_scope()
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=base,
            council_runner=_runner("qualified"),
            strategy_summaries=_SHIFT_SUMMARIES,
            scope_path=scope_path,
        )

        scheduler.tick()

        # GE.4: the mutated scope was persisted to the fixed path.
        assert scope_path.exists()
        persisted = load_domain_scope(scope_path)
        assert persisted is not None
        assert "new_domain" in persisted.allowed_domains  # the shift was applied
        # Lineage chained: the persisted scope's parent is the base scope's hash.
        assert persisted.parent_hashes == (base.provenance_hash,)
        assert persisted.provenance_hash == scheduler.domain_scope.provenance_hash
        # The qualified track is stamped (durably + observably) on the persisted scope
        # as an expansion-criteria note (no schema change).
        assert QUALIFIED_TRACK_CRITERION in persisted.expansion_criteria


def test_approve_stamps_the_scheduler_clock_as_the_persisted_scope_watermark(
    tmp_path: Path,
) -> None:
    """The persisted scope's ``created_at`` is the scheduler's write-time clock, not the
    pre-mutation stamp.

    This is the live half of the scope-expansion revival loop: the ledger's
    ``domain_scope_expanded`` trigger compares a scope-parked entry's ``created_at``
    against the persisted scope's, so a C5 expansion must stamp a write-time watermark
    that post-dates the parked entry. The scheduler threads its own (injected) clock into
    the mutation, so the persisted watermark equals that clock and is strictly later than
    the base scope it descended from.
    """
    scope_path = tmp_path / "domain_scope.json"
    clock = _FixedClock(datetime(2026, 8, 1, tzinfo=UTC))
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        base = _base_scope()
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=base,
            council_runner=_runner("approve"),
            strategy_summaries=_SHIFT_SUMMARIES,
            clock=clock,
            scope_path=scope_path,
        )

        scheduler.tick()

        persisted = load_domain_scope(scope_path)
        assert persisted is not None
        assert persisted.created_at == clock.now  # write-time watermark, not base.created_at
        assert persisted.created_at > base.created_at  # strictly later than the prior scope


def test_no_consensus_does_not_write_the_scope_file(tmp_path: Path) -> None:
    """A ``no_consensus`` decision makes NO scope mutation and never writes domain_scope.json."""
    import os

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        scope_path = tmp_path / "domain_scope.json"
        with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
            scope = _base_scope()
            scheduler = C5Scheduler(
                cadence=_CADENCE,
                ledger=ledger,
                domain_scope=scope,
                council_runner=_runner("no_consensus"),
                strategy_summaries=_SHIFT_SUMMARIES,
                scope_path=scope_path,
            )

            scheduler.tick()

            assert scheduler.domain_scope.allowed_domains == scope.allowed_domains
            assert not scope_path.exists()  # no mutation -> no persistence
    finally:
        os.chdir(cwd)

    # The decision record is persisted (c5_decision) before the no_consensus signal.
    assert _read_c5_event_names(tmp_path) == [
        "factory.state_machine.c5_decision",
        "factory.state_machine.c5_no_consensus",
    ]


def test_spot_check_marks_a_tampered_shortlisted_entry_stale_but_not_a_clean_one(
    tmp_path: Path,
) -> None:
    """The integrity spot-check quarantines a TAMPERED shortlisted finding (mark_stale) and
    leaves a clean one untouched (GC.4)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        # Two PASSED findings; both will be shortlisted via top_cited. Give them surprise
        # so they also appear in top_high_surprise.
        clean = ledger.insert_entry(
            _entry(hypothesis_id="HYP-CLEAN", result=EvidenceResult.PASSED, point_estimate=5.0)
        )
        tampered = ledger.insert_entry(
            _entry(hypothesis_id="HYP-TAMPER", result=EvidenceResult.PASSED, point_estimate=7.0)
        )
        ledger.update_surprise(clean, 3.0)
        ledger.update_surprise(tampered, 4.0)

        # Tamper the on-disk artifact of one entry: overwrite its persisted JSON so the
        # recomputed hash no longer matches the stored provenance_hash.
        artifacts_dir = tmp_path / str(ledger._cycle_id) / "artifacts"
        tampered_path = artifacts_dir / f"{tampered}.json"
        corrupted = json.loads(tampered_path.read_text(encoding="utf-8"))
        corrupted["terminal_state"] = "terminate_published_internal_only"  # mutate content
        tampered_path.write_text(json.dumps(corrupted, indent=2), encoding="utf-8")

        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("reject"),
            strategy_summaries=_SHIFT_SUMMARIES,
        )

        scheduler.tick()

        # Observable: the spot-check quarantined the tampered entry, so a default
        # (non-stale) query of the PASSED findings now returns ONLY the clean one — the
        # tampered entry was marked stale and is excluded. (We assert via the query rather
        # than re-loading the corrupt artifact, which by design re-raises on tamper.)
        passed = ledger.query(
            LedgerQuery(result=EvidenceResult.PASSED, include_stale=False, limit=100)
        )
        passed_hashes = {entry.provenance_hash for entry in passed}
        assert clean in passed_hashes  # the clean finding survived the spot-check
        assert tampered not in passed_hashes  # the tampered finding was quarantined


def _read_c5_event_names(root: Path) -> list[str]:
    """The ordered C5 event names written to ``root``/runs/_c5/cycle.jsonl."""
    return [str(event["event"]) for event in _read_c5_events(root)]


def _read_c5_events(root: Path) -> list[dict[str, object]]:
    """Read the C5 scheduler's runs/_c5/cycle.jsonl events written under ``root``."""
    log_path = root / "runs" / "_c5" / "cycle.jsonl"
    if not log_path.exists():
        return []
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    events: list[dict[str, object]] = []
    for line in lines:
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        events.append(parsed)
    return events


# ==========================================================================
# Phase B/C: persisted measurable C5 decision record (B3-G1/G2), the second scope
# axis (B5-G1: allowed_simulator_ids), and the C5 -> budget set-cap wiring (C3-G3).
# ==========================================================================

# A retire-cluster directive naming a saturated cluster's hypothesis_id (the checkable
# end-to-end retire-saturated tie: the cluster row is tagged retired iff its id is named in a
# Retire-cluster directive — on the hypothesis_id axis, NOT a domain-name match).
_RETIRE_HYP_SAT_SUMMARIES = (
    StrategyArchiveSummary(
        strategy_sha="s-retire",
        summary_md="Retire-cluster: HYP-SAT | this gap-cluster saturated",
    ),
)
# A second-axis directive: admit a new simulator id and retire the base one.
_SIMULATOR_SHIFT_SUMMARIES = (
    StrategyArchiveSummary(
        strategy_sha="s-sim",
        summary_md="Allowed-simulator-shift: +sim_new -sim_mock | broaden the toolchain",
    ),
)


def _seed_one_saturated_cluster(ledger: Ledger, hypothesis_id: str = "HYP-SAT") -> None:
    """Insert one saturated cluster (3 all-negative, never-scored attempts) into ``ledger``."""
    for i, res in enumerate(
        (EvidenceResult.FALSIFIED, EvidenceResult.INCONCLUSIVE, EvidenceResult.FALSIFIED)
    ):
        ledger.insert_entry(_entry(hypothesis_id=hypothesis_id, result=res, point_estimate=1.0 + i))


def test_approve_persists_a_c5_decision_record_with_saturated_clusters(tmp_path: Path) -> None:
    """An approve tick persists a measurable C5 decision record; the ledger audit surface
    returns it, carrying the saturated-cluster retire signal the council was shown (B3-G1/G2)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        _seed_one_saturated_cluster(ledger)
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=_SHIFT_SUMMARIES,
            saturation_min_attempts=3,
        )

        result = scheduler.tick()

        # The tick returns the decision record + hash for the operator hub to sink.
        assert result is not None
        assert result.decision_record is not None
        assert result.decision_record_hash == result.decision_record.provenance_hash

        # The ledger audit surface returns the persisted record (verify-on-read).
        records = ledger.list_c5_decisions()
        assert len(records) == 1
        record = records[0]
        assert record.provenance_hash == result.decision_record_hash
        assert record.chairman_decision == "approve"
        assert record.session_id == "c5-session"
        # The MEASURED saturated cluster the council saw is on the record (G2); approve here
        # added a domain (new_domain) but did not retire HYP-SAT, so it is retained.
        assert [c.hypothesis_id for c in record.saturated_clusters] == [HypothesisId("HYP-SAT")]
        assert record.saturated_clusters[0].retired is False
        assert [s.domain for s in record.domain_shifts] == ["new_domain"]


def test_retire_directive_records_the_saturated_cluster_it_retired(tmp_path: Path) -> None:
    """A Retire-cluster directive naming a saturated cluster's hypothesis_id tags THAT cluster
    retired on the decision record (matched on the hypothesis_id axis), retains the others, and
    does NOT touch allowed_domains — retire-saturated is measurable and DISTINCT from
    contracting a domain (SPEC §3.3 / B3-G2)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        _seed_one_saturated_cluster(ledger, hypothesis_id="HYP-SAT")
        _seed_one_saturated_cluster(ledger, hypothesis_id="HYP-OTHER")
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=_RETIRE_HYP_SAT_SUMMARIES,
            saturation_min_attempts=3,
        )

        scheduler.tick()

        record = ledger.list_c5_decisions()[0]
        by_id = {c.hypothesis_id: c for c in record.saturated_clusters}
        assert by_id[HypothesisId("HYP-SAT")].retired is True  # named in Retire-cluster
        assert by_id[HypothesisId("HYP-OTHER")].retired is False  # not named -> retained
        # Retire-cluster is on the hypothesis_id axis, NOT a domain match: allowed_domains is
        # untouched (HYP-SAT was never a domain — the two identifier spaces are disjoint).
        assert scheduler.domain_scope.allowed_domains == ("base_domain",)
        assert record.domain_shifts == ()

    # The retire is independently observable as a c5_retire telemetry event (the autouse
    # fixture chdir'd into tmp_path, so the C5 log lands under tmp_path/runs/_c5).
    retire_events = [
        e for e in _read_c5_events(tmp_path) if e["event"] == "factory.state_machine.c5_retire"
    ]
    assert len(retire_events) == 1
    retire_payload = retire_events[0]["payload"]
    assert isinstance(retire_payload, dict)
    assert retire_payload["hypothesis_id"] == "HYP-SAT"


@pytest.mark.parametrize("decision", ["approve", "qualified", "reject"])
def test_c5_decision_event_is_emitted_for_approve_qualified_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Every applied decision (approve/qualified/reject) emits one c5_decision telemetry event
    carrying the decision + persisted record hash (the audit signal, B3-G1)."""
    monkeypatch.chdir(tmp_path)
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner(decision),
            strategy_summaries=_SHIFT_SUMMARIES,
        )

        result = scheduler.tick()

    assert result is not None and result.decision_record is not None
    decision_events = [
        e for e in _read_c5_events(tmp_path) if e["event"] == "factory.state_machine.c5_decision"
    ]
    assert len(decision_events) == 1
    payload = decision_events[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["decision"] == decision
    assert payload["decision_record_hash"] == result.decision_record.provenance_hash


def test_approve_adds_and_removes_allowed_simulator_ids(tmp_path: Path) -> None:
    """An approve with an Allowed-simulator-shift directive mutates the SECOND scope axis:
    the new simulator id is admitted and the named one retired (B5-G1, SPEC §2)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),  # allowed_simulator_ids == ("sim_mock",)
            council_runner=_runner("approve"),
            strategy_summaries=_SIMULATOR_SHIFT_SUMMARIES,
        )

        scheduler.tick()

        sim_ids = {str(s) for s in scheduler.domain_scope.allowed_simulator_ids}
        assert "sim_new" in sim_ids  # admitted (+sim_new)
        assert "sim_mock" not in sim_ids  # retired (-sim_mock)

        # The applied simulator shifts are on the persisted decision record (auditable).
        record = ledger.list_c5_decisions()[0]
        applied = {(s.simulator_id, s.action) for s in record.simulator_shifts}
        assert (SimulatorId("sim_new"), "add") in applied
        assert (SimulatorId("sim_mock"), "remove") in applied


def test_c5_set_hypothesis_budget_applies_via_set_cap(tmp_path: Path) -> None:
    """An approve with a Set-hypothesis-budget directive and an injected tracker raises the
    per-hypothesis cap via BudgetTracker.set_cap (C3-G3, SPEC §11)."""
    tracker = BudgetTracker(mock_mode=True)
    summaries = (
        StrategyArchiveSummary(
            strategy_sha="s-budget",
            summary_md="Set-hypothesis-budget: 250 | a >$1k-class run needs headroom",
        ),
    )
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=summaries,
            budget_tracker=tracker,
        )

        scheduler.tick()

        # Observable set_cap effect: the per-hypothesis dollar cap is now 250 (the directive).
        remaining = tracker.remaining(HypothesisId("any-hyp"))
        assert remaining.hypothesis.dollars == 250.0
        # And the directive is recorded applied on the decision record.
        record = ledger.list_c5_decisions()[0]
        assert len(record.budget_directives) == 1
        assert record.budget_directives[0].per_hypothesis_usd == 250.0
        assert record.budget_directives[0].applied is True
        assert record.budget_directives[0].rejection_reason is None


def test_c5_budget_directive_offline_noop_without_tracker(tmp_path: Path) -> None:
    """With NO budget tracker injected, a Set-hypothesis-budget directive is a recorded no-op
    (mirrors the council_runner-None offline seam) — never a crash (C3-G3)."""
    summaries = (
        StrategyArchiveSummary(
            strategy_sha="s-budget",
            summary_md="Set-hypothesis-budget: 300 | offline tick has no tracker",
        ),
    )
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=summaries,
            # budget_tracker omitted -> offline no-op
        )

        result = scheduler.tick()  # must not raise

        assert result is not None
        record = ledger.list_c5_decisions()[0]
        assert len(record.budget_directives) == 1
        assert record.budget_directives[0].per_hypothesis_usd == 300.0
        assert record.budget_directives[0].applied is False  # no tracker -> not applied
        assert record.budget_directives[0].rejection_reason is None  # not a rejection


def test_c5_budget_directive_exceeding_aggregate_is_recorded_rejected(tmp_path: Path) -> None:
    """A per-hypothesis budget above the aggregate cap is REJECTED by set_cap
    (BudgetConfigError); the scheduler records the rejection on the decision record and does
    NOT crash the tick nor suppress the signal (C3-G3, spec 013 §4.1)."""
    tracker = BudgetTracker(mock_mode=True)  # default aggregate cap is $500
    summaries = (
        StrategyArchiveSummary(
            strategy_sha="s-budget",
            summary_md="Set-hypothesis-budget: 1500 | exceeds the $500 aggregate",
        ),
    )
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_base_scope(),
            council_runner=_runner("approve"),
            strategy_summaries=summaries,
            budget_tracker=tracker,
        )

        result = scheduler.tick()  # must not raise despite the rejected directive

        assert result is not None
        record = ledger.list_c5_decisions()[0]
        assert len(record.budget_directives) == 1
        rejected = record.budget_directives[0]
        assert rejected.per_hypothesis_usd == 1500.0
        assert rejected.applied is False
        assert rejected.rejection_reason is not None  # the loud BudgetConfigError message
        assert "aggregate" in rejected.rejection_reason
        # The aggregate guard fired: the per-hypothesis cap was NOT silently raised.
        assert tracker.remaining(HypothesisId("any-hyp")).hypothesis.dollars != 1500.0


# ==========================================================================
# T3: the cross-simulator coverage floor (min_cross_sim_observables) — the
# scheduler-level assembly of the SPEC §11 Phase B signal from the injected
# catalog seam, observed at tick time via the criterion evaluation the council
# is handed. (test_expansion_criteria.py covers the criterion GRAMMAR; these
# cover the tick-time RECONCILIATION of catalog coverage ∩ live scope.)
# ==========================================================================

# The expansion criterion bound to the cross-sim floor signal; met iff every
# operationally-active domain has cross-sim enabled for >=1 observable.
_CROSS_SIM_CRITERION = "min_cross_sim_observables:>=1"


class _StubCrossSimCoverage:
    """An in-test double of the ``CrossSimCoverageReader`` structural Protocol.

    Stands in for the live ``factory.catalog.Catalog`` so the scheduler-level assembly
    of the cross-sim floor is driven from fixed registry projections (no catalog build).
    ``cross_simulator_coverage`` maps a domain to its sorted cross-validatable observables
    (a domain with none is OMITTED, matching the catalog SSOT); ``active_domains`` is the
    set of domains the catalog hosts active entries for.
    """

    def __init__(
        self,
        *,
        coverage: dict[DomainName, tuple[ObservableName, ...]],
        active: frozenset[DomainName],
    ) -> None:
        self._coverage = coverage
        self._active = active

    def cross_simulator_coverage(self) -> dict[DomainName, tuple[ObservableName, ...]]:
        return self._coverage

    def active_domains(self) -> frozenset[DomainName]:
        return self._active


def _scope_with_cross_sim_criterion(allowed_domains: tuple[DomainName, ...]) -> DomainScope:
    """A DomainScope over ``allowed_domains`` carrying the min_cross_sim_observables gate."""
    return _finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            allowed_domains=allowed_domains,
            allowed_simulator_ids=(SimulatorId("sim_mock"),),
            expansion_criteria=(_CROSS_SIM_CRITERION,),
        )
    )


def _cross_sim_eval(
    *,
    allowed_domains: tuple[DomainName, ...],
    catalog_coverage: CrossSimCoverageReader | None,
    tmp_path: Path,
) -> CriterionEvaluation:
    """Tick the scheduler over the given scope + catalog seam; return the criterion's
    evaluation as the council saw it (the observable surface for the assembled floor).

    The floor is not a public scheduler attribute: the scheduler assembles it into
    ``ExpansionSignals.cross_sim_observable_floor`` and surfaces it ONLY as the
    ``min_cross_sim_observables`` ``CriterionEvaluation`` on the ``C5Context`` it hands the
    council. A capturing runner records that context; ``evaluation.observed`` is the
    assembled floor and ``evaluation.met`` the gate verdict (tri-state).
    """
    runner = _CapturingRunner("reject")
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        scheduler = C5Scheduler(
            cadence=_CADENCE,
            ledger=ledger,
            domain_scope=_scope_with_cross_sim_criterion(allowed_domains),
            council_runner=runner,
            strategy_summaries=_SHIFT_SUMMARIES,
            catalog_coverage=catalog_coverage,
        )
        scheduler.tick()
    context = runner.context
    assert context is not None
    by_kind = {e.criterion.kind: e for e in context.criteria_evaluations}
    return by_kind["min_cross_sim_observables"]


def test_cross_sim_floor_is_zero_when_an_active_domain_has_no_cross_validatable_observable(
    tmp_path: Path,
) -> None:
    """An active domain with 0 cross-validatable observables pulls the min-over-domains
    floor to 0, so ``min_cross_sim_observables:>=1`` is NOT met (the SPEC §11 fail signal:
    one uncovered domain must not be masked by a rich sibling)."""
    coverage = _StubCrossSimCoverage(
        # rich_domain has 2 cross-sim observables; bare_domain is OMITTED (has none).
        coverage={"rich_domain": ("obs_a", "obs_b")},
        active=frozenset({"rich_domain", "bare_domain"}),
    )

    evaluation = _cross_sim_eval(
        allowed_domains=("rich_domain", "bare_domain"),
        catalog_coverage=coverage,
        tmp_path=tmp_path,
    )

    # min(2, 0) == 0 -> floor 0, below the >=1 threshold.
    assert evaluation.observed == 0.0
    assert evaluation.met is False


def test_cross_sim_floor_is_at_least_one_when_every_active_domain_is_covered(
    tmp_path: Path,
) -> None:
    """When every active domain has >=1 cross-validatable observable the floor is >=1 and
    ``min_cross_sim_observables:>=1`` is met (the SPEC §11 Phase B acceptance predicate)."""
    coverage = _StubCrossSimCoverage(
        coverage={"d_one": ("obs_a", "obs_b"), "d_two": ("obs_c",)},
        active=frozenset({"d_one", "d_two"}),
    )

    evaluation = _cross_sim_eval(
        allowed_domains=("d_one", "d_two"),
        catalog_coverage=coverage,
        tmp_path=tmp_path,
    )

    # min(2, 1) == 1 -> floor 1, meets >=1.
    assert evaluation.observed == 1.0
    assert evaluation.met is True


def test_cross_sim_floor_reconciles_out_scope_domains_absent_from_active_domains(
    tmp_path: Path,
) -> None:
    """A ``DomainScope.allowed_domains`` entry that the catalog does NOT list as active is
    reconciled OUT of the floor: it is an onboarding gap (measured elsewhere), not a
    cross-sim floor of 0. Here the scope names an extra ``ghost_domain`` the catalog has no
    active entries for; the floor is the min over the IN-CATALOG active domains only, so the
    ghost does not spuriously drag the floor to 0 and the gate stays met."""
    coverage = _StubCrossSimCoverage(
        coverage={"live_domain": ("obs_a",)},
        # ghost_domain is in scope but NOT active in the catalog.
        active=frozenset({"live_domain"}),
    )

    evaluation = _cross_sim_eval(
        allowed_domains=("live_domain", "ghost_domain"),
        catalog_coverage=coverage,
        tmp_path=tmp_path,
    )

    # active ∩ scope == {live_domain}; min over {1} == 1 (ghost reconciled out, not a 0).
    assert evaluation.observed == 1.0
    assert evaluation.met is True


def test_cross_sim_criterion_is_unevaluable_when_no_catalog_seam_is_wired(
    tmp_path: Path,
) -> None:
    """With NO catalog coverage seam (``catalog_coverage=None``) the floor is unmeasured,
    so the criterion evaluates ``met=None`` — never silently True/False. This is the
    against-old-behavior witness: the SAME scope+criterion that yields ``met is False`` /
    ``met is True`` with a seam yields ``met is None`` (unevaluable) without one, proving the
    None case is a distinct tri-state and not a coerced pass/fail."""
    evaluation = _cross_sim_eval(
        allowed_domains=("rich_domain", "bare_domain"),
        catalog_coverage=None,
        tmp_path=tmp_path,
    )

    # No bound signal this tick -> observed None, met None (tri-state unevaluable).
    assert evaluation.observed is None
    assert evaluation.met is None
    # Witness that None is genuinely distinct from the met/not-met verdicts: the
    # identical scope under a wired seam gives a boolean met (not None).
    with_seam = _cross_sim_eval(
        allowed_domains=("rich_domain", "bare_domain"),
        catalog_coverage=_StubCrossSimCoverage(
            coverage={"rich_domain": ("obs_a", "obs_b")},
            active=frozenset({"rich_domain", "bare_domain"}),
        ),
        tmp_path=tmp_path,
    )
    assert with_seam.met is False  # boolean, NOT None — the floor WAS measured
