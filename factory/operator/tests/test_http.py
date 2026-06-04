"""Unit and integration tests for the operator HTTP server."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from factory.literature.api import OpenAlexGraphStore, OpenAlexWork, TraversalPolicy
from factory.operator.cli import main
from factory.operator.http import app


def test_fastapi_endpoints() -> None:
    """Verify that all read endpoints return 200 with required staleness tags."""
    # Force mock mode for HTTP endpoints via env var
    with patch.dict(os.environ, {"FACTORY_MOCK": "1"}):
        client = TestClient(app)

        endpoints = [
            "/api/mission_control",
            "/api/cycles/mock-cycle-1",
            "/api/cycles/mock-cycle-1/gates",
            "/api/verdicts/C1",
            "/api/catalog",
            "/api/catalog/sim_a",
            "/api/ledger/search",
            "/api/ledger/H-STELLA-001",
            "/api/reports/0000000000000000000000000000000000000000000000000000000000000000",
            "/api/approval_queue",
            "/api/literature/mock-run",
            "/api/settings",
        ]

        for path in endpoints:
            response = client.get(path)
            assert response.status_code == 200, f"Failed at {path}: {response.text}"
            data = response.json()
            assert "stale" in data
            assert "served_at" in data


def test_mock_operator_projections_match_canonical_phase_and_lineup() -> None:
    """Mock UI/API fixtures must preserve the gate and council contracts."""
    with patch.dict(os.environ, {"FACTORY_MOCK": "1"}):
        client = TestClient(app)

        gates = client.get("/api/cycles/mock-cycle-1/gates")
        assert gates.status_code == 200
        statuses = {gate["name"]: gate["status"] for gate in gates.json()["gates"]}
        assert statuses["G3 — Surrogate"] == "qualified"
        assert statuses["G4 — Validation"] == "running"

        execution = client.get("/api/cycles/mock-cycle-1/execution")
        assert execution.status_code == 200
        execution_body = execution.json()
        assert execution_body["surrogate_probe"]["pass_vs_baseline"] == "escalate"
        assert execution_body["validation"] is None

        settings = client.get("/api/settings")
        assert settings.status_code == 200
        active_lineup = settings.json()["active_lineup"]
        assert [model["model_id"] for model in active_lineup] == [
            "openai/gpt-5.5",
            "anthropic/claude-opus-4.7",
            "google/gemini-3.1-pro-preview",
            "x-ai/grok-4.3",
        ]

        verdict = client.get("/api/verdicts/session_mock0001")
        assert verdict.status_code == 200
        assert verdict.json()["verdict"]["model_lineup"] == [
            "openai/gpt-5.5",
            "anthropic/claude-opus-4.7",
            "google/gemini-3.1-pro-preview",
            "x-ai/grok-4.3",
        ]


def test_mock_literature_graph_endpoint_serves_screen_ten() -> None:
    """The specified Literature/OpenAlex graph endpoint is reachable in mock mode."""
    with patch.dict(os.environ, {"FACTORY_MOCK": "1"}):
        client = TestClient(app)
        response = client.get("/api/literature/mock-run")
        assert response.status_code == 200
        body = response.json()
        assert body["run_id"] == "mock-run"
        assert body["nodes"]
        assert body["edges"]
        assert body["promoted_work_ids"]


def test_live_literature_graph_endpoint_honors_promote_top_k_and_latest_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live literature projection must reflect the stored traversal policy."""
    monkeypatch.delenv("FACTORY_MOCK", raising=False)
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))
    run_dir = runs_dir / "cycle-lit"
    run_dir.mkdir(parents=True)
    store = OpenAlexGraphStore(run_dir / "graph.sqlite")
    works = tuple(
        OpenAlexWork(
            work_id=f"W{i}",
            title=f"Paper {i}",
            abstract="stellarator coil optimization",
            referenced_work_ids=(),
            related_work_ids=(),
            is_open_access=True,
            doi=None,
            citation_count=10 - i,
        )
        for i in range(4)
    )
    policy = TraversalPolicy(1, 2, True, promote_top_k_to_paper_store=1).to_json_object()
    run_id = store.start_run(("W0",), policy)
    for work in works:
        store.upsert_work(work)
    store.store_ranking(run_id, works)
    store.finish_run(run_id, visited_count=len(works), accepted_count=len(works))
    store.close()

    client = TestClient(app)
    response = client.get("/api/literature/cycle-lit")
    assert response.status_code == 200
    body = response.json()
    assert body["policy"]["promote_top_k_to_paper_store"] == 1
    assert body["promoted_work_ids"] == ["W0"]

    latest_response = client.get("/api/literature/latest")
    assert latest_response.status_code == 200
    assert latest_response.json()["run_id"] == body["run_id"]


def test_g6_approvals() -> None:
    """Verify post routes for human G6 approval/rejection gates."""
    with patch.dict(os.environ, {"FACTORY_MOCK": "1"}):
        client = TestClient(app)

        report_hash = "0000000000000000000000000000000000000000000000000000000000000000"

        # Approve
        resp = client.post(
            f"/api/approve/{report_hash}",
            json={"operator": "ada", "signature": "ada@example.com sha256:abc"},
        )
        assert resp.status_code == 200
        approve_body = resp.json()
        assert approve_body["decision"] == "approve"
        assert approve_body["target_id"] == report_hash
        assert approve_body["operator"] == "ada"
        assert approve_body["recorded"] is True

        # Approve - empty signature validation
        resp_empty = client.post(
            f"/api/approve/{report_hash}",
            json={"operator": "ada", "signature": " "},
        )
        assert resp_empty.status_code == 400

        # Reject
        resp_reject = client.post(
            f"/api/reject/{report_hash}",
            json={"operator": "ada", "reason": "poor accuracy"},
        )
        assert resp_reject.status_code == 200
        reject_body = resp_reject.json()
        assert reject_body["decision"] == "reject"
        assert reject_body["target_id"] == report_hash
        assert reject_body["recorded"] is True

        # Reject - empty reason validation
        resp_reject_empty = client.post(
            f"/api/reject/{report_hash}",
            json={"operator": "ada", "reason": ""},
        )
        assert resp_reject_empty.status_code == 400


def test_non_loopback_bind_maps_to_spec_exit_code_and_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A rejected non-loopback bind exits 6 without leaking a traceback.

    The Wave-4 relaxation permits a non-loopback bind ONLY when FACTORY_HOST is
    explicitly set; a bare ``--host 0.0.0.0`` keeps the loud guard so the default
    posture stays loopback-only. The CLI must still map that documented operator
    failure to the stable exit-code taxonomy.
    """
    monkeypatch.delenv("FACTORY_HOST", raising=False)
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))

    assert main(("status", "--mock-mode", "--format", "json")) == 0
    capsys.readouterr()
    assert os.environ.get("FACTORY_MOCK") is None

    assert main(("serve", "--host", "0.0.0.0", "--port", "8765")) == 6
    stderr = capsys.readouterr().err
    assert "Non-loopback bind address '0.0.0.0'" in stderr
    assert "Traceback" not in stderr

    audit_path = tmp_path / "runs" / "_operator" / "operator.jsonl"
    audit_events = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert audit_events[-1]["event"] == "serve_bind_rejected"
    assert audit_events[-1]["outcome"] == "error"
    assert audit_events[-1]["command"] == "serve"
