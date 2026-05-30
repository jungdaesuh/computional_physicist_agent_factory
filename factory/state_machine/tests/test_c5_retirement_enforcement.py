"""C5 retirement ENFORCEMENT at G0 (SPEC §3.3 / T7 — follow-up to mistake-book Pattern 64).

Today a ``Retire-cluster:`` C5 directive is no longer recorded-only: the scheduler persists
each retired cluster's ``hypothesis_id`` into the ledger's ``retired_clusters`` suppression
set, and the G0 dedup pre-check PARKS a re-entering hypothesis whose
``gap_hypothesis_fingerprint`` is in that set — UNLESS a ``relitigate_if`` trigger is
satisfied (revival).

Key-equality (verified, no Pattern-64 wrong-axis bug): the G0 dedup key
``gap_hypothesis_fingerprint(gap)`` IS the same identifier that

  - G1 mints as ``HypothesisSpec.hypothesis_id``,
  - every EvidenceLedgerEntry is keyed on (``entries.hypothesis_id``),
  - ``Ledger.saturated_hypothesis_clusters`` groups ``SaturatedCluster.hypothesis_id`` on,

so a ``Retire-cluster`` naming that id and a later G0 re-entry of the same gap match on a real
identity. For the canonical ``seed_gap`` fixture that concrete value is
``hyp-ebdc3d83d22ed1158d25f25413ad798f`` (asserted below so the equality is pinned, not
assumed).

Assertions are on OBSERVABLE cycle outcomes: did the cycle short-circuit (zero gates), what
terminal it reached, whether the loud ``c5_retire_suppressed`` event was written, and — for
the revive branch — that a satisfied relitigation trigger lets the retired cluster proceed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import factory.ledger.queries as ledger_queries
from factory.artifacts import (
    ArtifactHash,
    Budget,
    CouncilId,
    CouncilVerdict,
    DomainScope,
    EvidenceLedgerEntry,
    EvidenceResult,
    GapCandidate,
    ProvenanceBlock,
    RelitigationTrigger,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.ledger import Ledger
from factory.state_machine.api import (
    C5Context,
    C5Scheduler,
    StateMachine,
    TerminalState,
    gap_hypothesis_fingerprint,
)
from factory.state_machine.c5 import StrategyArchiveSummary

# The concrete fingerprint of the canonical ``seed_gap`` fixture — the SAME value on the
# dedup key axis, the ledger entry axis, and the retired_clusters axis (key-equality proof).
_SEED_GAP_FINGERPRINT = "hyp-ebdc3d83d22ed1158d25f25413ad798f"


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _prior_entry(gap: GapCandidate, *, check_fn: str | None) -> EvidenceLedgerEntry:
    """A prior terminal EvidenceLedgerEntry keyed by the gap's fingerprint.

    A retired cluster has prior attempts (it was saturated), so the realistic re-entry has a
    prior entry. ``check_fn`` (when given) is the entry's single relitigation trigger whose
    satisfaction decides the revive branch; None means no trigger (pure suppression).
    """
    fingerprint = gap_hypothesis_fingerprint(gap)
    triggers = (
        ()
        if check_fn is None
        else (
            RelitigationTrigger(
                condition="an external signal that would revive this retired cluster is met",
                check_fn=check_fn,
                last_evaluated_at=None,
                currently_satisfied=False,
            ),
        )
    )
    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(gap.provenance_hash,),
        hypothesis_id=fingerprint,
        result=EvidenceResult.FALSIFIED,
        terminal_state=TerminalState.FALSIFIED.value,
        provenance=ProvenanceBlock(
            code_hash="0" * 64,
            env_hash="0" * 64,
            input_hash=gap.provenance_hash,
            seed=None,
            simulator_id=None,
            simulator_version=None,
            container_sha=None,
        ),
        uncertainty=UncertaintyBlock(
            metric_name="terminal",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        ),
        relitigate_if=triggers,
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return _finalize(entry)


def _manifest(run_dir: Path) -> dict[str, object]:
    raw = json.loads((run_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return {str(key): value for key, value in raw.items()}


def _suppressed_hypothesis_ids(run_dir: Path) -> list[str]:
    """The hypothesis_ids the cycle's ``c5_retire_suppressed`` events name (audit witness).

    Reads this cycle's cycle.jsonl, keeps only the loud retire-suppression events, and returns
    each event's payload ``hypothesis_id``. An empty list means no suppression fired — the
    witness that a cycle was NOT parked by C5 retirement.
    """
    path = run_dir / "cycle.jsonl"
    if not path.exists():
        return []
    ids: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        record = json.loads(line)
        if record["event"] == "factory.state_machine.c5_retire_suppressed":
            ids.append(str(record["payload"]["hypothesis_id"]))
    return ids


def test_key_equality_fingerprint_is_the_saturated_cluster_axis(
    seed_gap: GapCandidate, ledger: Ledger
) -> None:
    """The G0 dedup key == the SaturatedCluster.hypothesis_id axis retirement keys on.

    Pins the key-equality the whole T7 enforcement rests on (no Pattern-64 wrong-axis):
    ``gap_hypothesis_fingerprint(gap)`` equals the ``hypothesis_id`` every ledger entry is
    written with, which is exactly what ``saturated_hypothesis_clusters`` groups on — so a
    ``Retire-cluster`` directive naming a SaturatedCluster id later matches this gap at G0.
    """
    fingerprint = gap_hypothesis_fingerprint(seed_gap)
    assert str(fingerprint) == _SEED_GAP_FINGERPRINT

    for i in range(3):
        ledger.insert_entry(
            _finalize(
                EvidenceLedgerEntry(
                    artifact_type="EvidenceLedgerEntry",
                    created_at=datetime.now(UTC),
                    provenance_hash="0" * 64,
                    parent_hashes=(),
                    hypothesis_id=fingerprint,
                    result=EvidenceResult.FALSIFIED,
                    terminal_state=TerminalState.FALSIFIED.value,
                    provenance=ProvenanceBlock(
                        code_hash="1" * 64,
                        env_hash="2" * 64,
                        input_hash="3" * 64,
                        seed=i,
                        simulator_id=None,
                        simulator_version=None,
                        container_sha=None,
                    ),
                    uncertainty=UncertaintyBlock(
                        metric_name="m",
                        point_estimate=float(i),
                        ci_lower=0.0,
                        ci_upper=1.0,
                        ci_method="bootstrap",
                        n_seeds=3,
                    ),
                    relitigate_if=(),
                    council_verdict_hashes=(),
                    run_report_hash=None,
                )
            )
        )
    clusters = ledger.saturated_hypothesis_clusters(
        min_attempts=3, negative_fraction_threshold=0.75, max_mean_surprise_bits=1.0
    )
    assert [c.hypothesis_id for c in clusters] == [fingerprint]


def test_retired_cluster_is_parked_at_g0(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """A gap whose fingerprint is in the C5 retired set (no satisfied trigger) is PARKED at G0.

    Records the retirement via the typed ledger API (the same surface the C5 scheduler uses),
    then runs the cycle: it short-circuits to a terminal with ZERO gates run and writes the
    loud, auditable ``c5_retire_suppressed`` event naming the suppressed fingerprint.
    """
    # The retired cluster has prior attempts but NO satisfied relitigation trigger.
    ledger.insert_entry(_prior_entry(seed_gap, check_fn=None))
    ledger.record_retired_clusters(
        [gap_hypothesis_fingerprint(seed_gap)],
        decision_record_hash=ArtifactHash("a" * 64),
        retired_at=datetime.now(UTC),
    )

    run_dir = tmp_path / "cycle-retired"
    machine = StateMachine(
        cycle_id="cycle-retired",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(seed_gap)

    # Suppressed before any gate ran (the retire pre-check fired in run_cycle).
    assert entry.terminal_state == TerminalState.DEDUP_SKIP.value
    assert entry.result is EvidenceResult.INCONCLUSIVE
    assert _manifest(run_dir)["gate_sequence"] == []

    # The suppression is LOUD and auditable — never silent.
    assert _suppressed_hypothesis_ids(run_dir) == [_SEED_GAP_FINGERPRINT]


def test_retired_cluster_is_not_parked_when_not_retired(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
) -> None:
    """Control: with the SAME prior entry but NO retirement recorded, the cycle is not parked.

    Proves the park in ``test_retired_cluster_is_parked_at_g0`` is caused by the retirement
    record specifically — not by the prior entry alone (which dedup-skips silently, with NO
    ``c5_retire_suppressed`` event). This is the failure-against-old-code witness: without the
    T7 ``record_retired_clusters`` call the retire enforcement does not fire.
    """
    ledger.insert_entry(_prior_entry(seed_gap, check_fn=None))
    # NO record_retired_clusters call here.

    run_dir = tmp_path / "cycle-not-retired"
    machine = StateMachine(
        cycle_id="cycle-not-retired",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(seed_gap)

    # A plain dedup-skip (prior with no satisfied trigger) — same terminal, but NO retire event.
    assert entry.terminal_state == TerminalState.DEDUP_SKIP.value
    assert _suppressed_hypothesis_ids(run_dir) == []


def test_retired_cluster_revives_on_relitigate_trigger(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired cluster with a SATISFIED relitigate_if trigger is REVIVED, not suppressed.

    Suppression is gated behind the existing relitigation machinery: a satisfied
    ``relitigate_if`` trigger on the prior entry WINS over C5 retirement, so the cycle runs
    the full gate sequence (does NOT dedup-skip) and emits NO ``c5_retire_suppressed`` event.
    This is the over-firing mitigation — a retired cluster is never permanently dead.
    """
    satisfied_check = "factory.ledger.triggers.test_retire_revive_signal_met"

    def _always_satisfied(_entry_hash: str, _cycle_id: str, _artifact_root: Path) -> bool:
        """Stand-in for the external signal that revives a retired cluster (now met)."""
        return True

    # Register the True-returning check in the ledger's audited registry so the REAL
    # evaluate_triggers reports it satisfied (auto-reverted by monkeypatch).
    monkeypatch.setitem(ledger_queries._TRIGGER_CHECKS, satisfied_check, _always_satisfied)  # noqa: SLF001

    ledger.insert_entry(_prior_entry(seed_gap, check_fn=satisfied_check))
    # The cluster IS retired — but the trigger revival must override the suppression.
    ledger.record_retired_clusters(
        [gap_hypothesis_fingerprint(seed_gap)],
        decision_record_hash=ArtifactHash("b" * 64),
        retired_at=datetime.now(UTC),
    )

    run_dir = tmp_path / "cycle-revive"
    machine = StateMachine(
        cycle_id="cycle-revive",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )

    entry = machine.run_cycle(seed_gap)

    # The relitigation trigger revived the retired cluster: the cycle ran end-to-end.
    assert entry.terminal_state != TerminalState.DEDUP_SKIP.value
    assert len(_manifest(run_dir)["gate_sequence"]) == 9  # type: ignore[arg-type]
    assert _suppressed_hypothesis_ids(run_dir) == []


def _retire_runner(context: C5Context) -> CouncilVerdict:
    """A C5 council_runner that approves the (retire-cluster-carrying) strategy summaries."""
    del context  # the fixed-decision runner ignores the C5 context document
    return _finalize(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            council_id=CouncilId.C5_PROGRAM_DIRECTION,
            question="Should this saturated gap-cluster be retired?",
            model_lineup=("mock-model",),
            persona_assignment={},
            chairman_model="mock-model",
            majority_view="retire it",
            preserved_dissents=(),
            chairman_decision="approve",
            total_cost_usd=0.0,
            wall_clock_seconds=0.0,
            session_id="c5-retire-session",
        )
    )


def test_c5_tick_retire_directive_suppresses_the_gap_at_g0_end_to_end(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full loop: a C5 ``Retire-cluster`` tick later PARKS the same gap at G0 (SPEC §3.3).

    Closes the seam between the two sides built in T7: the real ``C5Scheduler.tick()`` persists
    the retirement via ``record_retired_clusters``, and a subsequent ``StateMachine.run_cycle``
    on the SAME ledger reads it back through ``retired_cluster_ids`` and suppresses the gap —
    proving the directive→persist→G0 axis is genuinely the gap's ``gap_hypothesis_fingerprint``
    end-to-end (not a Pattern-64 wrong-axis coincidence).
    """
    monkeypatch.chdir(tmp_path)  # keep the scheduler's runs/_c5 side effects in tmp
    fingerprint = gap_hypothesis_fingerprint(seed_gap)

    ledger = Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path)
    # Seed the saturated cluster on the gap's OWN fingerprint axis (3 all-negative attempts).
    for i, res in enumerate(
        (EvidenceResult.FALSIFIED, EvidenceResult.INCONCLUSIVE, EvidenceResult.FALSIFIED)
    ):
        ledger.insert_entry(
            _finalize(
                EvidenceLedgerEntry(
                    artifact_type="EvidenceLedgerEntry",
                    created_at=datetime.now(UTC),
                    provenance_hash="0" * 64,
                    parent_hashes=(),
                    hypothesis_id=fingerprint,
                    result=res,
                    terminal_state=TerminalState.FALSIFIED.value,
                    provenance=ProvenanceBlock(
                        code_hash="1" * 64,
                        env_hash="2" * 64,
                        input_hash="3" * 64,
                        seed=i,
                        simulator_id=None,
                        simulator_version=None,
                        container_sha=None,
                    ),
                    uncertainty=UncertaintyBlock(
                        metric_name="m",
                        point_estimate=1.0 + i,
                        ci_lower=0.0,
                        ci_upper=1.0,
                        ci_method="bootstrap",
                        n_seeds=3,
                    ),
                    relitigate_if=(),
                    council_verdict_hashes=(),
                    run_report_hash=None,
                )
            )
        )

    base_scope = _finalize(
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
    scheduler = C5Scheduler(
        cadence=timedelta(days=7),
        ledger=ledger,
        domain_scope=base_scope,
        council_runner=_retire_runner,
        strategy_summaries=(
            StrategyArchiveSummary(
                strategy_sha="s-retire",
                summary_md=f"Retire-cluster: {fingerprint} | this gap-cluster saturated",
            ),
        ),
        saturation_min_attempts=3,
    )

    scheduler.tick()

    # The tick persisted the retirement into the durable suppression set.
    assert fingerprint in ledger.retired_cluster_ids()

    # Re-entering the SAME gap at G0 is now suppressed (parked, zero gates, loud event).
    run_dir = tmp_path / "cycle-after-retire"
    machine = StateMachine(
        cycle_id="cycle-after-retire",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=run_dir,
        ledger=ledger,
        mock_mode=True,
    )
    entry = machine.run_cycle(seed_gap)

    assert entry.terminal_state == TerminalState.DEDUP_SKIP.value
    assert _manifest(run_dir)["gate_sequence"] == []
    assert _suppressed_hypothesis_ids(run_dir) == [str(fingerprint)]

    ledger.close()
