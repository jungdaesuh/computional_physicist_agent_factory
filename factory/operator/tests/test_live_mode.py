"""Tests for the live-mode operator read projections and the mock cycle driver.

These exercise the operator AFTER the Wave-2 rewrite: the read endpoints project the
StateMachine's on-disk cycle layout (content-addressed artifacts/<hash>.json verified
on read, cycle.jsonl gate events, MANIFEST.json), and ``run_mock_cycle`` drives the
real spec-003 StateMachine in mock mode (no network/LLM). The fixture writes artifacts
the same way the StateMachine does (``write_artifact_atomic``), so a tampered byte
would be caught by the verified read — proving the UI never serves unverified bytes.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from factory.artifacts import (
    CouncilId,
    CouncilVerdict,
    CycleId,
    DomainScope,
    EvidenceLedgerEntry,
    HypothesisId,
    PersonaName,
    RunReport,
    write_artifact_atomic,
)
from factory.catalog.api import Catalog
from factory.catalog.build import MockContainerRuntime
from factory.catalog.tests._manifest_helpers import make_valid_manifest_dict, write_manifest_tree
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.ledger.api import Ledger
from factory.operator.http import app
from factory.operator.live import (
    _domain_scope_path,
    _resolve_cycle_domain_scope,
    build_c5_scheduler,
    run_mock_cycle,
)
from factory.operator.responses import (
    CatalogDetailResponse,
    CatalogListResponse,
    CycleDetailResponse,
    G6QueueResponse,
    GatePipelineResponse,
    LedgerDetailResponse,
    LedgerSearchResponse,
    MissionControlResponse,
    ReportDetailResponse,
    SettingsResponse,
    VerdictDetailResponse,
)
from factory.state_machine.domain import load_domain_scope, persist_domain_scope


@pytest.fixture
def temp_runs_dir(tmp_path: Path) -> Path:
    """A runs/ workspace shaped like the StateMachine writes it (W2-A §4 layout)."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True)

    # 1. Initialize catalog database via Catalog API
    registry_path = runs_dir / "catalog" / "registry.sqlite"
    manifest_root = runs_dir / "catalog" / "manifests"
    license_db = runs_dir / "catalog" / "data"
    license_db.mkdir(parents=True, exist_ok=True)

    with open(license_db / "licenses-osi.json", "w") as f:
        json.dump({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}, f)
    with open(license_db / "redistributable-carveouts.json", "w") as f:
        json.dump({"carve_outs": []}, f)

    catalog = Catalog(
        registry_path=registry_path,
        manifest_root=manifest_root,
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )

    # Onboard sim_live_a (full tree: hash + Dockerfile + smoke fixtures; smoke
    # runs the echo reference solver and matches the reference for real).
    manifest_dict = make_valid_manifest_dict("sim_live_a")
    manifest_dict["capabilities"]["computed_observables"] = ["iota"]
    manifest_path = write_manifest_tree(
        runs_dir / "source_manifests" / "sim_live_a", manifest_dict
    )
    catalog.onboard(manifest_path)

    # 2. Initialize ledger database with one passed entry
    ledger_db = runs_dir / "ledger.db"
    payload = {
        "artifact_type": "EvidenceLedgerEntry",
        "created_at": "2026-05-23T16:00:00Z",
        "provenance_hash": "a" * 64,
        "parent_hashes": [],
        "hypothesis_id": "H-STELLA-TEST",
        "result": "passed",
        "terminal_state": "terminate_published_external",
        "provenance": {
            "code_hash": "0" * 64,
            "env_hash": "0" * 64,
            "input_hash": "0" * 64,
            "seed": 42,
            "simulator_id": "sim_live_a",
            "simulator_version": "1.0.0",
            "container_sha": "sha256:live-sim-a-sha",
        },
        "uncertainty": {
            "metric_name": "force_balance_residual",
            "point_estimate": 0.15,
            "ci_lower": 0.12,
            "ci_upper": 0.18,
            "ci_method": "t_interval",
            "n_seeds": 5,
        },
        "relitigate_if": [],
        "council_verdict_hashes": [],
        "run_report_hash": "b" * 64,
        "surprise_bits": 2.4,
    }
    ledger = Ledger(db_path=ledger_db, cycle_id=CycleId("live-cycle-test"), artifact_root=runs_dir)
    entry_temp = EvidenceLedgerEntry.model_validate(payload)
    payload["provenance_hash"] = entry_temp.compute_hash()
    ledger.insert_entry(EvidenceLedgerEntry.model_validate(payload))
    ledger.close()

    # 3. Create the cycle directory + a cycle.jsonl in the StateMachine event shape
    cycle_dir = runs_dir / "live-cycle-test"
    art_dir = cycle_dir / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    log_file = cycle_dir / "cycle.jsonl"
    log_file.write_text(
        json.dumps(
            {
                "ts": "2026-05-23T17:00:00Z",
                "module": "factory.state_machine",
                "level": "info",
                "event": "factory.state_machine.gate_enter",
                "payload": {"gate": "G0", "cycle_id": "live-cycle-test"},
            }
        )
        + "\n"
        + json.dumps(
            {
                "ts": "2026-05-23T17:01:00Z",
                "module": "factory.state_machine",
                "level": "info",
                "event": "factory.state_machine.gate_exit",
                "payload": {
                    "gate": "G0",
                    "cycle_id": "live-cycle-test",
                    "outcome": "pass",
                    "next_step": "G1",
                    "output_artifact_hash": "",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 4. Persist a CouncilVerdict + RunReport as the StateMachine does: content-
    #    addressed <hash>.json via write_artifact_atomic (so they verify on read).
    verdict = CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=datetime(2026, 5, 23, 17, 5, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        council_id=CouncilId.C1_WORTHINESS,
        question="Is the hypothesis falsifiable?",
        model_lineup=("model_a",),
        persona_assignment={"model_a": PersonaName.VISIONARY},
        chairman_model="model_a",
        majority_view="Majority approves the worthiness.",
        preserved_dissents=(),
        chairman_decision="approve",
        total_cost_usd=0.15,
        wall_clock_seconds=15.0,
        session_id="session-live-verdict",
    )
    write_artifact_atomic(
        art_dir, verdict.model_copy(update={"provenance_hash": verdict.compute_hash()})
    )

    report = RunReport(
        artifact_type="RunReport",
        created_at=datetime(2026, 5, 23, 17, 10, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("H-STELLA-TEST"),
        title="Stellarator Evolvement Study",
        abstract="We study live stellarator evolves...",
        latex_source="\\documentclass{article}",
        figure_paths=(),
        bibtex="@article{stella2026}",
        embedded_council_verdict_hashes=(),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    report_hash = write_artifact_atomic(
        art_dir, report.model_copy(update={"provenance_hash": report.compute_hash()})
    )
    # Stash the report hash where the test can read it back.
    (cycle_dir / "report_hash.txt").write_text(report_hash, encoding="utf-8")

    return runs_dir


def test_live_operator_endpoints(temp_runs_dir: Path) -> None:
    """Live read endpoints project the StateMachine on-disk layout (verified reads)."""
    report_hash = (temp_runs_dir / "live-cycle-test" / "report_hash.txt").read_text().strip()
    with patch.dict(os.environ, {"FACTORY_MOCK": "0", "FACTORY_RUNS_DIR": str(temp_runs_dir)}):
        client = TestClient(app)

        resp = client.get("/api/mission_control")
        assert resp.status_code == 200
        data = resp.json()
        MissionControlResponse.model_validate(data)
        assert data["factory_state"] == "running"
        assert len(data["active_cycles"]) == 1
        assert data["active_cycles"][0]["cycle_id"] == "live-cycle-test"

        resp = client.get("/api/cycles/live-cycle-test")
        assert resp.status_code == 200
        CycleDetailResponse.model_validate(resp.json())

        resp = client.get("/api/cycles/live-cycle-test/gates")
        assert resp.status_code == 200
        pipeline = GatePipelineResponse.model_validate(resp.json())
        # G0 emitted outcome "pass" -> the projection marks it passed.
        assert pipeline.gates[0]["status"] == "passed"

        resp = client.get("/api/verdicts/session-live-verdict")
        assert resp.status_code == 200
        VerdictDetailResponse.model_validate(resp.json())

        resp = client.get("/api/catalog")
        assert resp.status_code == 200
        CatalogListResponse.model_validate(resp.json())

        resp = client.get("/api/catalog/sim_live_a")
        assert resp.status_code == 200
        CatalogDetailResponse.model_validate(resp.json())

        resp = client.get("/api/ledger/search")
        assert resp.status_code == 200
        LedgerSearchResponse.model_validate(resp.json())

        import sqlite3

        conn = sqlite3.connect(temp_runs_dir / "ledger.db")
        entry_hash = conn.execute("SELECT entry_hash FROM entries").fetchone()[0]
        conn.close()
        resp = client.get(f"/api/ledger/{entry_hash}")
        assert resp.status_code == 200
        LedgerDetailResponse.model_validate(resp.json())

        # The RunReport is addressed by its content hash (verified on read).
        resp = client.get(f"/api/reports/{report_hash}")
        assert resp.status_code == 200
        ReportDetailResponse.model_validate(resp.json())

        resp = client.get("/api/approval_queue")
        assert resp.status_code == 200
        queue = G6QueueResponse.model_validate(resp.json())
        assert len(queue.pending_reports) == 1

        resp = client.get("/api/settings")
        assert resp.status_code == 200
        SettingsResponse.model_validate(resp.json())


def test_run_mock_cycle_drives_state_machine(tmp_path: Path) -> None:
    """run_mock_cycle drives the real StateMachine in mock mode to a terminal entry.

    Asserts observable state (the returned EvidenceLedgerEntry + the on-disk MANIFEST
    and cycle.jsonl the read projections consume), not mock interactions. No network
    or LLM call happens — the StateMachine builds its mock dispatchers from
    mock_outcomes.yaml. The cycle lands in the isolated mock workspace.
    """
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        cycle_id = CycleId("mock-cycle-under-test")
        entry = run_mock_cycle(cycle_id)

        # Terminal outcome (default mock scenario publishes externally).
        assert isinstance(entry, EvidenceLedgerEntry)
        assert entry.result.value == "passed"
        assert entry.terminal_state == "terminate_published_external"
        assert entry.hypothesis_id.startswith("hyp-")

        # On-disk layout the operator read projections depend on (W2-A §4).
        cycle_dir = tmp_path / "_mock" / "mock-cycle-under-test"
        manifest = json.loads((cycle_dir / "MANIFEST.json").read_text())
        assert manifest["terminal_state"] == "terminate_published_external"
        assert manifest["result"] == "passed"
        assert manifest["ledger_entry_hash"] == entry.provenance_hash
        # cycle.jsonl walked the full gate sequence to a cycle_complete event.
        events = [
            json.loads(line)["event"].rsplit(".", 1)[-1]
            for line in (cycle_dir / "cycle.jsonl").read_text().splitlines()
            if line.strip()
        ]
        assert events[0] == "gate_enter"
        assert events[-1] == "cycle_complete"


def test_c5_scheduler_uses_fortnightly_cadence(tmp_path: Path) -> None:
    """The operator wires the 14-day fortnightly C5 cadence (lock vs. a silent weekly revert).

    Phase B Lap 2 set the C5 program-direction cadence to fortnightly (spec §11). This
    asserts BOTH the operator's cadence SSOT constant AND the cadence actually handed to
    the C5Scheduler the operator builds, so a regression back to weekly (or any other
    value) fails here rather than silently halving the human-spot-check interval.
    """
    from datetime import timedelta

    from factory.operator.live import _C5_CADENCE, build_c5_scheduler

    # The operator's cadence SSOT is fortnightly.
    assert timedelta(days=14) == _C5_CADENCE

    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        scheduler = build_c5_scheduler(mock_mode=True)
    # The scheduler the operator built honors that fortnightly cadence (the value passed
    # as its first positional arg — the cadence it gates ticks on).
    assert scheduler._cadence == timedelta(days=14)


def test_c5_scheduler_is_wired_with_the_operator_budget_tracker(tmp_path: Path) -> None:
    """C3-G3: the operator hands its BudgetTracker to the C5Scheduler (budget directives apply).

    Without a wired tracker a C5 ``Set-hypothesis-budget`` directive is a silent no-op
    (recorded but never applied). This asserts the scheduler the operator builds carries
    a tracker rooted at the operator's runs workspace (the SAME state file ``budget set``
    and the cycles use — one SSOT tracker per run), so an approve/qualified budget
    directive actually calls ``set_cap``.
    """
    from factory.operator.live import build_c5_scheduler

    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        scheduler = build_c5_scheduler(mock_mode=True)
        assert scheduler._budget_tracker is not None
        # The tracker is rooted at the operator's mock workspace budget state (SSOT), not
        # a CWD-relative default — proving it is the operator's tracker, not a fresh one.
        assert scheduler._budget_tracker._state_path == (
            tmp_path / "_mock" / "_budget" / "state.json"
        )


def test_record_g6_decision_targets_owning_cycle_not_report_hash(tmp_path: Path) -> None:
    """A G6 decision's event ``target_id`` is the OWNING CYCLE id, not the report hash.

    The G6 dispatcher matches ``FactoryControlEvent.target_id == cycle_id``; if the
    decision recorded the report HASH there, the gate would stay forever PARKED. This
    pins the seam: lay down a RunReport under a known cycle, record a real approve via
    the operator, and assert the persisted control event's target_id equals the cycle id
    (NOT the report hash). Fails if the seam regresses to writing the hash.
    """
    cycle_id = "g6-seam-cycle"
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        from factory.operator.live import record_g6_decision

        art_dir = tmp_path / cycle_id / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        report = RunReport(
            artifact_type="RunReport",
            created_at=datetime(2026, 5, 23, 17, 10, tzinfo=UTC),
            provenance_hash="0" * 64,
            parent_hashes=(),
            hypothesis_id=HypothesisId("H-G6-SEAM"),
            title="G6 Seam Study",
            abstract="Pin the approve target_id seam...",
            latex_source="\\documentclass{article}",
            figure_paths=(),
            bibtex="@article{seam2026}",
            embedded_council_verdict_hashes=(),
            g6_approved=False,
            g6_approver=None,
            g6_approved_at=None,
        )
        report_hash = write_artifact_atomic(
            art_dir, report.model_copy(update={"provenance_hash": report.compute_hash()})
        )

        response = record_g6_decision(
            decision="approve",
            report_hash=report_hash,
            operator="dr-operator",
            reason="signed-off",
            mock_mode=False,
        )

        # Read back the persisted control event and assert its discoverable key.
        events_dir = tmp_path / "_control" / "events"
        event_files = sorted(events_dir.glob("*.json"))
        assert len(event_files) == 1
        event = json.loads(event_files[0].read_text(encoding="utf-8"))
        assert event["event_type"] == "approve"
        # The seam: target_id is the OWNING CYCLE id, never the report hash.
        assert event["target_id"] == cycle_id
        assert event["target_id"] != report_hash
        # The report hash is preserved in the audit reason (traceability) + the response.
        assert report_hash in event["reason"]
        assert response.target_id == report_hash


def _scope_with_domain(domain: str) -> DomainScope:
    """A content-addressed DomainScope whose allowed_domains include ``domain``."""
    scope = DomainScope(
        artifact_type="DomainScope",
        created_at=datetime(2026, 5, 29, 12, 0, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        allowed_domains=(domain,),
        allowed_simulator_ids=(),
        expansion_criteria=(),
    )
    return scope.model_copy(update={"provenance_hash": scope.compute_hash()})


def test_persisted_domain_scope_feeds_forward_into_the_next_cycle(tmp_path: Path) -> None:
    """A scope C5 persisted to domain_scope.json is the scope the NEXT cycle's gates use.

    GE.4 feed-forward: persist a DomainScope carrying an extra allowed domain to the
    fixed domain_scope.json, then the per-cycle scope resolver — the exact function
    run_live_cycle and build_c5_scheduler call to obtain the scope handed to the
    StateMachine/selector gates — returns THAT scope (persisted wins over the seed
    default). The C5 scheduler built through the real entry point also exposes it,
    proving the mutation feeds forward rather than being overwritten by a fresh default.
    """
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        scope_path = _domain_scope_path(mock_mode=True)
        scope_path.parent.mkdir(parents=True, exist_ok=True)
        persist_domain_scope(_scope_with_domain("c5_expanded_domain"), scope_path)

        # The resolver the cycle uses reads the persisted scope (persisted wins).
        resolved = _resolve_cycle_domain_scope(scope_path)
        assert "c5_expanded_domain" in resolved.allowed_domains

        # The real C5 scheduler entry point starts from that SAME persisted scope, so a
        # subsequent C5 decision mutates the expanded scope (not a fresh default).
        scheduler = build_c5_scheduler(mock_mode=True)
        assert "c5_expanded_domain" in scheduler.domain_scope.allowed_domains


def test_first_run_persists_the_seed_scope_for_the_trigger_and_next_cycle(
    tmp_path: Path,
) -> None:
    """On the first run (no domain_scope.json yet) the seed default is persisted.

    The ledger's domain_scope_expanded relitigation trigger and the next cycle both
    read the persisted file, so the resolver must WRITE the seed default when the file
    is absent — otherwise the trigger would have no baseline scope to compare against.
    """
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path)}):
        scope_path = _domain_scope_path(mock_mode=True)
        assert not scope_path.exists()  # fresh workspace: no scope persisted yet

        resolved = _resolve_cycle_domain_scope(scope_path)

        # The seed default was persisted so the trigger + next cycle observe it, and the
        # persisted file round-trips to the resolved scope's content identity (the
        # provenance hash; created_at is excluded from the content hash).
        assert scope_path.exists()
        reloaded = load_domain_scope(scope_path)
        assert reloaded is not None
        assert reloaded.provenance_hash == resolved.provenance_hash
        assert reloaded.allowed_domains == resolved.allowed_domains


class _UncoveredCatalog:
    """A minimal Catalog stand-in whose cross-simulator coverage is empty.

    The audit reads exactly three methods off the catalog (`cross_simulator_coverage`,
    `active_domains`, `version_hash`); returning empty coverage makes every allowed
    domain uncovered, so `verify_domain_coverage` emits one `domain_coverage_missing`
    event per allowed domain. It hosts no active domain, so each gap reads as
    ``absent_from_catalog``.
    """

    def cross_simulator_coverage(self) -> dict[str, tuple[str, ...]]:
        return {}

    def active_domains(self) -> frozenset[str]:
        return frozenset()

    def version_hash(self) -> str:
        return "test-catalog-version-hash"


def test_run_live_cycle_audits_coverage_and_lands_the_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_live_cycle runs the scope-coverage audit on the resolved scope AND the event lands.

    L1+L3 behavior proof. The heavy live collaborators (the live DecisionClient, the
    live dispatchers, the strategy feedback, and the StateMachine's network/LLM gate
    run) are stubbed so no network/LLM call happens; `_build_catalog` returns a catalog
    with NO cross-simulator coverage, so the audit's `verify_domain_coverage` flags
    every allowed domain. We assert BOTH:

    * the audit ran on the cycle's REAL resolved domain_scope (the precondition: the
      same scope object run_live_cycle hands the StateMachine), captured via a spy that
      delegates to the real implementation (so the real emission happens); and
    * the structured `factory.validation.domain_coverage_missing` event was actually
      written to runs/<cycle>/cycle.jsonl — read back through ``AuditQuery.by_cycle``,
      which verifies the tamper-evidence hash chain first, so a corrupt chain (a second
      emitter on the sink) would raise here. One emitter, one intact chain (L1 SSOT).
    """
    from factory.operator import live as live_mod
    from factory.state_machine.api import StateMachine
    from factory.telemetry import AuditQuery
    from factory.validation import verify_domain_coverage

    captured: dict[str, object] = {}

    def spy_verify(catalog: Catalog, domain_scope: DomainScope) -> object:
        captured["domain_scope"] = domain_scope
        return verify_domain_coverage(catalog, domain_scope)

    sentinel = object()

    def stub_run_cycle(_self: object, _gap: object) -> object:
        return sentinel

    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(live_mod, "verify_domain_coverage", spy_verify)
    monkeypatch.setattr(live_mod, "_build_catalog", lambda: _UncoveredCatalog())
    monkeypatch.setattr(live_mod, "_build_live_decision_client", lambda: object())
    monkeypatch.setattr(live_mod, "build_live_dispatchers", lambda _deps: {})
    monkeypatch.setattr(
        live_mod, "_build_strategy_feedback", lambda _ledger, _tracker, _cycle_id: None
    )
    monkeypatch.setattr(live_mod, "_live_gate_deps", lambda **_kwargs: object())
    monkeypatch.setattr(StateMachine, "run_cycle", stub_run_cycle)

    cycle_id = CycleId("live-coverage-audit-cycle")
    result = live_mod.run_live_cycle("seed query for coverage audit", cycle_id)

    # The StateMachine ran (stubbed) — run_live_cycle returns its terminal result.
    assert result is sentinel

    # Precondition: the audit ran on the cycle's REAL resolved scope (the seed default
    # persisted on a fresh workspace), NOT some other scope.
    expected_scope = _resolve_cycle_domain_scope(_domain_scope_path(mock_mode=False))
    assert "domain_scope" in captured, "verify_domain_coverage was never invoked"
    audited_scope = captured["domain_scope"]
    assert isinstance(audited_scope, DomainScope)
    assert audited_scope.allowed_domains == expected_scope.allowed_domains

    # Behavior: the structured event actually landed in the cycle log (chain-verified read).
    audit = AuditQuery(runs_dir=tmp_path, ledger_db_path=tmp_path / "ledger.db")
    coverage_events = [
        record
        for record in audit.by_cycle(str(cycle_id))
        if record["event"] == "factory.validation.domain_coverage_missing"
    ]
    # One event per uncovered allowed domain (the empty-coverage catalog flags them all).
    emitted_domains = {record["payload"]["domain"] for record in coverage_events}
    assert emitted_domains == set(expected_scope.allowed_domains)
    # The event carries the absent-from-catalog reason and the catalog version hash.
    for record in coverage_events:
        assert record["level"] == "warn"
        assert record["payload"]["reason"] == "absent_from_catalog"
        assert record["payload"]["catalog_version_hash"] == "test-catalog-version-hash"
