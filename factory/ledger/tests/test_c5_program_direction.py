# test_c5_program_direction.py — C5 program-direction ledger signals (Phase B Lap 2).
#
# Covers the two C5 signals computed from the existing `entries` columns (no schema
# migration): gap-cluster saturation (GC.3 — "retire saturated gap-clusters", SPEC.md
# §3.3 C5) and dissent-heavy entries (GC.6 — the preserved-dissent shortlist for the C5
# context document, spec 003 §5.5 step 3). Tests assert OBSERVABLE classification: which
# hypothesis clusters the saturation query promotes and excludes (with a distinct case
# per exclusion reason), and that the dissent shortlist returns only flagged entries,
# dissent-first by uncertainty.

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factory.artifacts.api import (
    ArtifactHash,
    ArtifactProvenanceMismatch,
    CouncilId,
    CouncilVerdict,
    DissentEntry,
    EvidenceLedgerEntry,
    EvidenceResult,
    HypothesisId,
    PersonaName,
    ProvenanceBlock,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.artifacts.persist import write_artifact_atomic
from factory.ledger import Ledger
from factory.state_machine.c5_decision import C5DecisionRecord, C5SaturatedClusterDecision

_TS = datetime(2026, 5, 29, 12, 0, 0, tzinfo=UTC)
_OBS = "force_balance_residual"

# Calibration-pending thresholds (docs/specs/003-state-machine.md §9). Chosen here only
# to make the four fixture clusters land on distinct sides of each condition; the SSOT
# default lives with the C5 scheduler config, not in the query.
_MIN_ATTEMPTS = 3
_NEGATIVE_FRACTION_THRESHOLD = 0.75
_MAX_MEAN_SURPRISE_BITS = 1.0


def _hashed[T: _ArtifactBase](artifact: T) -> T:
    """Return ``artifact`` with its provenance_hash recomputed (test builder)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _entry(
    *,
    hypothesis_id: str,
    result: EvidenceResult,
    point_estimate: float,
    verdict_hashes: tuple[ArtifactHash, ...] = (),
) -> EvidenceLedgerEntry:
    """Build a content-addressed EvidenceLedgerEntry.

    ``point_estimate`` doubles as the per-entry discriminator: it feeds the uncertainty
    block (so distinct values yield distinct provenance hashes, i.e. distinct rows) AND,
    via ci_lower/ci_upper below, fixes ``primary_uncertainty = 0.1 * point_estimate`` so
    the dissent-shortlist ordering is predictable.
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
        council_verdict_hashes=verdict_hashes,
        run_report_hash=None,
    )
    return _hashed(entry)


def _dissent_verdict(council: CouncilId) -> CouncilVerdict:
    """A CouncilVerdict carrying one preserved dissent (sets has_dissent_flag on insert)."""
    verdict = CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=_TS,
        provenance_hash="0" * 64,
        council_id=council,
        question="Is the finding worthy?",
        model_lineup=("openai/gpt-5.5",),
        persona_assignment={"openai/gpt-5.5": PersonaName.VISIONARY},
        chairman_model="openai/gpt-5.5",
        majority_view="worthy",
        preserved_dissents=(
            DissentEntry(
                model_id="anthropic/claude-opus-4.7",
                persona=PersonaName.PESSIMIST,
                view="charge-sloshing risk",
                rationale="VMEC near rational surfaces",
            ),
        ),
        chairman_decision="approve",
        total_cost_usd=1.0,
        wall_clock_seconds=2.0,
        session_id="sess-1",
    )
    return _hashed(verdict)


def _cycle_artifacts_dir(ledger: Ledger) -> Path:
    return ledger._artifact_root / str(ledger._cycle_id) / "artifacts"


# --------------------------------------------------------------------------
# GC.3 — gap-cluster saturation: promote the saturated cluster, exclude the rest
# --------------------------------------------------------------------------


def _seed_saturation_fixture(ledger: Ledger) -> None:
    """Insert four hypothesis clusters that straddle each saturation condition.

    HYP-SAT     — SATURATED: 3 negatives (frac 1.0), mean surprise 0.0 (all NULL).
    HYP-FEW     — excluded by too-few-attempts: 1 negative (frac 1.0) but only 1 attempt.
    HYP-PASS    — excluded by negative_fraction: 1 passed + 2 falsified (frac 0.667<0.75).
    HYP-SURP    — excluded by high surprise: 3 negatives (frac 1.0) but mean surprise 5.0.
    """
    # HYP-SAT: three distinct negative entries, never scored (surprise stays NULL -> 0.0).
    for i, res in enumerate(
        (EvidenceResult.FALSIFIED, EvidenceResult.INCONCLUSIVE, EvidenceResult.FALSIFIED)
    ):
        ledger.insert_entry(_entry(hypothesis_id="HYP-SAT", result=res, point_estimate=1.0 + i))

    # HYP-FEW: a single negative attempt — below min_attempts.
    ledger.insert_entry(
        _entry(hypothesis_id="HYP-FEW", result=EvidenceResult.INCONCLUSIVE, point_estimate=10.0)
    )

    # HYP-PASS: a 'passed' drags the negative fraction to 2/3 (< 0.75).
    for i, res in enumerate(
        (EvidenceResult.PASSED, EvidenceResult.FALSIFIED, EvidenceResult.FALSIFIED)
    ):
        ledger.insert_entry(_entry(hypothesis_id="HYP-PASS", result=res, point_estimate=20.0 + i))

    # HYP-SURP: three negatives, but each scored with high surprise -> mean 5.0 (> cap 1.0).
    for i in range(3):
        e_hash = ledger.insert_entry(
            _entry(
                hypothesis_id="HYP-SURP", result=EvidenceResult.FALSIFIED, point_estimate=30.0 + i
            )
        )
        ledger.update_surprise(e_hash, 5.0)


def test_saturation_promotes_only_the_saturated_cluster(tmp_path: Path) -> None:
    """saturated_hypothesis_clusters returns exactly the saturated hypothesis, with counts."""
    with Ledger(db_path=tmp_path / "sat.db", artifact_root=tmp_path) as ledger:
        _seed_saturation_fixture(ledger)

        clusters = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )

        # Exactly one cluster is saturated: HYP-SAT. The three exclusion cases are absent.
        assert [c.hypothesis_id for c in clusters] == [HypothesisId("HYP-SAT")]
        sat = clusters[0]
        assert sat.attempt_count == 3
        assert sat.negative_fraction == 1.0
        # All three HYP-SAT entries were never scored -> NULL surprise counted as 0.0.
        assert sat.mean_surprise_bits == 0.0


def test_saturation_excludes_too_few_attempts(tmp_path: Path) -> None:
    """A single-attempt all-negative cluster is NOT saturated (attempt_count < min_attempts)."""
    with Ledger(db_path=tmp_path / "few.db", artifact_root=tmp_path) as ledger:
        _seed_saturation_fixture(ledger)
        clusters = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert HypothesisId("HYP-FEW") not in {c.hypothesis_id for c in clusters}

        # Drop min_attempts to 1 and it now qualifies — proving the count is the only
        # reason it was excluded above (negative_fraction 1.0, surprise 0.0 already pass).
        relaxed = ledger.saturated_hypothesis_clusters(
            min_attempts=1,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        few = next(c for c in relaxed if c.hypothesis_id == HypothesisId("HYP-FEW"))
        assert few.attempt_count == 1
        assert few.negative_fraction == 1.0


def test_saturation_excludes_cluster_with_a_passed_entry(tmp_path: Path) -> None:
    """A cluster with a 'passed' entry falls below the negative-fraction threshold."""
    with Ledger(db_path=tmp_path / "pass.db", artifact_root=tmp_path) as ledger:
        _seed_saturation_fixture(ledger)
        clusters = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert HypothesisId("HYP-PASS") not in {c.hypothesis_id for c in clusters}

        # Lower the threshold below 2/3 and the cluster qualifies — proving the passed
        # entry's effect on negative_fraction was the sole exclusion reason.
        relaxed = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=0.6,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        passed_cluster = next(c for c in relaxed if c.hypothesis_id == HypothesisId("HYP-PASS"))
        assert passed_cluster.attempt_count == 3
        # 2 of 3 negative -> exactly 2/3.
        assert abs(passed_cluster.negative_fraction - (2.0 / 3.0)) < 1e-9


def test_saturation_excludes_high_surprise_cluster(tmp_path: Path) -> None:
    """An all-negative cluster with high mean surprise is NOT saturated (still informative)."""
    with Ledger(db_path=tmp_path / "surp.db", artifact_root=tmp_path) as ledger:
        _seed_saturation_fixture(ledger)
        clusters = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert HypothesisId("HYP-SURP") not in {c.hypothesis_id for c in clusters}

        # Raise the surprise cap above the cluster's mean (5.0) and it qualifies — proving
        # mean_surprise_bits was the sole exclusion reason (frac 1.0, 3 attempts pass).
        relaxed = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=6.0,
        )
        surp = next(c for c in relaxed if c.hypothesis_id == HypothesisId("HYP-SURP"))
        assert surp.attempt_count == 3
        assert surp.negative_fraction == 1.0
        assert surp.mean_surprise_bits == 5.0


def test_saturation_excludes_stale_entries_from_the_cluster(tmp_path: Path) -> None:
    """Marking entries stale shrinks the cluster; a once-saturated cluster can drop out."""
    with Ledger(db_path=tmp_path / "stale.db", artifact_root=tmp_path) as ledger:
        h0 = ledger.insert_entry(
            _entry(hypothesis_id="HYP-SAT", result=EvidenceResult.FALSIFIED, point_estimate=1.0)
        )
        ledger.insert_entry(
            _entry(hypothesis_id="HYP-SAT", result=EvidenceResult.INCONCLUSIVE, point_estimate=2.0)
        )
        ledger.insert_entry(
            _entry(hypothesis_id="HYP-SAT", result=EvidenceResult.FALSIFIED, point_estimate=3.0)
        )

        # All three non-stale -> saturated.
        before = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert [c.hypothesis_id for c in before] == [HypothesisId("HYP-SAT")]

        # Quarantine one entry: the non-stale cluster is now 2 attempts (< min_attempts).
        ledger.mark_stale(h0, "C5 spot-check found a flaw", "operator")
        after = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert after == ()


def test_saturation_orders_by_attempt_count_desc(tmp_path: Path) -> None:
    """Multiple saturated clusters are returned most-attempts-first."""
    with Ledger(db_path=tmp_path / "order.db", artifact_root=tmp_path) as ledger:
        # HYP-A: 4 negatives. HYP-B: 3 negatives. Both saturated; A must come first.
        for i in range(4):
            ledger.insert_entry(
                _entry(
                    hypothesis_id="HYP-A", result=EvidenceResult.FALSIFIED, point_estimate=1.0 + i
                )
            )
        for i in range(3):
            ledger.insert_entry(
                _entry(
                    hypothesis_id="HYP-B",
                    result=EvidenceResult.INCONCLUSIVE,
                    point_estimate=50.0 + i,
                )
            )

        clusters = ledger.saturated_hypothesis_clusters(
            min_attempts=_MIN_ATTEMPTS,
            negative_fraction_threshold=_NEGATIVE_FRACTION_THRESHOLD,
            max_mean_surprise_bits=_MAX_MEAN_SURPRISE_BITS,
        )
        assert [c.hypothesis_id for c in clusters] == [
            HypothesisId("HYP-A"),
            HypothesisId("HYP-B"),
        ]
        assert [c.attempt_count for c in clusters] == [4, 3]


# --------------------------------------------------------------------------
# GC.6 — dissent-heavy entries: only flagged entries, dissent-first by uncertainty
# --------------------------------------------------------------------------


def test_dissent_heavy_returns_only_flagged_entries_uncertainty_first(tmp_path: Path) -> None:
    """dissent_heavy_entries returns only has_dissent entries, ordered by uncertainty desc."""
    with Ledger(db_path=tmp_path / "dissent.db", artifact_root=tmp_path) as ledger:
        artifacts_dir = _cycle_artifacts_dir(ledger)
        v1 = _dissent_verdict(CouncilId.C4_PEER_REVIEW)
        v2 = _dissent_verdict(CouncilId.C2_DESIGN)
        write_artifact_atomic(artifacts_dir, v1)
        write_artifact_atomic(artifacts_dir, v2)

        # Two dissent-carrying entries with different primary_uncertainty
        # (= 0.1 * point_estimate): the higher-uncertainty one must rank first.
        low_dissent = ledger.insert_entry(
            _entry(
                hypothesis_id="HYP-D1",
                result=EvidenceResult.PASSED,
                point_estimate=2.0,  # primary_uncertainty 0.2
                verdict_hashes=(v1.provenance_hash,),
            )
        )
        high_dissent = ledger.insert_entry(
            _entry(
                hypothesis_id="HYP-D2",
                result=EvidenceResult.PASSED,
                point_estimate=8.0,  # primary_uncertainty 0.8
                verdict_hashes=(v2.provenance_hash,),
            )
        )
        # A no-dissent entry (no verdict ref) must NOT appear.
        ledger.insert_entry(
            _entry(hypothesis_id="HYP-ND", result=EvidenceResult.PASSED, point_estimate=99.0)
        )

        rows = ledger.dissent_heavy_entries(k=10)

        assert [r.entry_hash for r in rows] == [high_dissent, low_dissent]
        assert {r.entry_hash for r in rows} == {high_dissent, low_dissent}
        # Ordered strictly by primary_uncertainty descending.
        assert rows[0].primary_uncertainty > rows[1].primary_uncertainty
        assert abs(rows[0].primary_uncertainty - 0.8) < 1e-9
        assert abs(rows[1].primary_uncertainty - 0.2) < 1e-9


def test_dissent_heavy_excludes_stale_and_honors_k(tmp_path: Path) -> None:
    """Stale dissent entries are excluded and k caps the result length."""
    with Ledger(db_path=tmp_path / "dk.db", artifact_root=tmp_path) as ledger:
        artifacts_dir = _cycle_artifacts_dir(ledger)
        verdicts = [_dissent_verdict(CouncilId.C4_PEER_REVIEW) for _ in range(3)]
        for v in verdicts:
            write_artifact_atomic(artifacts_dir, v)

        hashes = [
            ledger.insert_entry(
                _entry(
                    hypothesis_id=f"HYP-{i}",
                    result=EvidenceResult.PASSED,
                    point_estimate=float(i + 1),
                    verdict_hashes=(verdicts[i].provenance_hash,),
                )
            )
            for i in range(3)
        ]

        # k caps the result.
        assert len(ledger.dissent_heavy_entries(k=2)) == 2

        # Quarantine the highest-uncertainty dissent entry (point_estimate 3.0); it drops out.
        ledger.mark_stale(hashes[2], "stale", "operator")
        rows = ledger.dissent_heavy_entries(k=10)
        assert hashes[2] not in {r.entry_hash for r in rows}
        assert {r.entry_hash for r in rows} == {hashes[0], hashes[1]}


# --------------------------------------------------------------------------
# B3-G1: list_c5_decisions — the human spot-check audit surface for C5 decision records
# --------------------------------------------------------------------------


def _decision_record(*, created_at: datetime, retired_id: str) -> C5DecisionRecord:
    """A minimal content-addressed C5DecisionRecord carrying one (retired) saturated cluster."""
    record = C5DecisionRecord(
        artifact_type="C5DecisionRecord",
        created_at=created_at,
        provenance_hash="0" * 64,
        parent_hashes=(),
        chairman_decision="approve",
        session_id="sess-audit",
        verdict_hash="",
        qualified_track=False,
        domain_shifts=(),
        simulator_shifts=(),
        saturated_clusters=(
            C5SaturatedClusterDecision(
                hypothesis_id=HypothesisId(retired_id),
                attempt_count=3,
                negative_fraction=1.0,
                mean_surprise_bits=0.0,
                retired=True,
            ),
        ),
        criteria_evaluations=(),
        budget_directives=(),
    )
    return _hashed(record)


def test_list_c5_decisions_returns_persisted_records_newest_first(tmp_path: Path) -> None:
    """list_c5_decisions surfaces every persisted C5 decision record, ordered newest-first,
    honoring the limit (the slow-cadence human spot-check audit surface, B3-G1)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        decisions_dir = ledger.c5_decisions_dir()
        base = datetime(2026, 5, 29, 12, 0, 0, tzinfo=UTC)
        older = _decision_record(created_at=base, retired_id="HYP-OLD")
        newer = _decision_record(created_at=base + timedelta(days=14), retired_id="HYP-NEW")
        write_artifact_atomic(decisions_dir, older)
        write_artifact_atomic(decisions_dir, newer)

        records = ledger.list_c5_decisions()

        # Newest-first.
        assert [r.provenance_hash for r in records] == [
            newer.provenance_hash,
            older.provenance_hash,
        ]
        # The measurable retire signal round-trips on the audited record.
        assert records[0].saturated_clusters[0].hypothesis_id == HypothesisId("HYP-NEW")
        assert records[0].saturated_clusters[0].retired is True
        # limit caps the result to the newest.
        assert [r.provenance_hash for r in ledger.list_c5_decisions(limit=1)] == [
            newer.provenance_hash
        ]


def test_list_c5_decisions_is_empty_when_none_persisted(tmp_path: Path) -> None:
    """With no decision records written, the audit surface returns an empty list (no crash)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        assert ledger.list_c5_decisions() == []


def test_list_c5_decisions_raises_loud_on_a_tampered_record(tmp_path: Path) -> None:
    """A tampered decision record is caught LOUDLY on the audit read (verify-on-read), never
    served as authentic (integrity boundary)."""
    with Ledger(db_path=tmp_path / "c5.db", artifact_root=tmp_path) as ledger:
        decisions_dir = ledger.c5_decisions_dir()
        record = _decision_record(
            created_at=datetime(2026, 5, 29, tzinfo=UTC), retired_id="HYP-X"
        )
        write_artifact_atomic(decisions_dir, record)

        # Tamper the on-disk content so the recomputed hash no longer matches.
        path = decisions_dir / f"{record.provenance_hash}.json"
        corrupted = json.loads(path.read_text(encoding="utf-8"))
        corrupted["session_id"] = "tampered-session"
        path.write_text(json.dumps(corrupted, indent=2), encoding="utf-8")

        with pytest.raises(ArtifactProvenanceMismatch):
            ledger.list_c5_decisions()
