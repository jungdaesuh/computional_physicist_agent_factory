"""Unit and integration tests for the operator HTTP server."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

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
            "/api/settings",
        ]

        for path in endpoints:
            response = client.get(path)
            assert response.status_code == 200, f"Failed at {path}: {response.text}"
            data = response.json()
            assert "stale" in data
            assert "served_at" in data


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

    assert main(("serve", "--host", "0.0.0.0", "--port", "8765")) == 6
    stderr = capsys.readouterr().err
    assert "Non-loopback bind address '0.0.0.0'" in stderr
    assert "Traceback" not in stderr

    audit_path = tmp_path / "runs" / "_operator" / "operator.jsonl"
    audit_events = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert audit_events[-1]["event"] == "serve_bind_rejected"
    assert audit_events[-1]["outcome"] == "error"
    assert audit_events[-1]["command"] == "serve"
