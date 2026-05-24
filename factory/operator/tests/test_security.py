"""Security regression tests for the operator control-plane trust boundary.

These lock in the Wave 1 hardening of `factory/operator/`: bearer-token auth on
mutations (fail-closed when unconfigured), a CORS allowlist instead of `*`,
input bounds on `/api/start`, and path-traversal containment on id segments.

Every test is side-effect-safe by construction: the auth dependency and the
cycles-cap check both run BEFORE the route handler body, so no real run is ever
spawned and no real `runs/` state is written. Mock-mode writes are redirected to
a tmp workspace.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.operator.errors import PathTraversalRejected
from factory.operator.http import app
from factory.operator.live import safe_path_segment

_VALID_CONTROL = {"action": "pause", "operator": "ada"}


def test_mutation_without_token_is_rejected_401() -> None:
    """A configured control plane refuses an unauthenticated mutation."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.delenv("FACTORY_MOCK", raising=False)
        mp.setenv("FACTORY_OPERATOR_TOKEN", "s3cret-token")
        resp = client.post("/api/control", json=_VALID_CONTROL)
    assert resp.status_code == 401
    # The expected token must never be disclosed in the rejection.
    assert "s3cret-token" not in resp.text


def test_mutation_with_wrong_token_is_rejected_401() -> None:
    """A presented-but-incorrect bearer token is rejected."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.delenv("FACTORY_MOCK", raising=False)
        mp.setenv("FACTORY_OPERATOR_TOKEN", "s3cret-token")
        resp = client.post(
            "/api/control",
            json=_VALID_CONTROL,
            headers={"Authorization": "Bearer not-the-token"},
        )
    assert resp.status_code == 401


def test_mutation_with_correct_token_passes_auth() -> None:
    """The matching bearer token is accepted (auth layer lets the request through)."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.delenv("FACTORY_MOCK", raising=False)
        mp.setenv("FACTORY_OPERATOR_TOKEN", "s3cret-token")
        resp = client.post(
            "/api/control",
            json=_VALID_CONTROL,
            headers={"Authorization": "Bearer s3cret-token"},
        )
    # Auth passed: we get the handler's outcome, never an auth status.
    assert resp.status_code not in (401, 503)


def test_unconfigured_token_fails_closed_503() -> None:
    """With no token configured and not in mock mode, mutations are refused (fail-closed)."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.delenv("FACTORY_MOCK", raising=False)
        mp.delenv("FACTORY_OPERATOR_TOKEN", raising=False)
        resp = client.post("/api/control", json=_VALID_CONTROL)
    assert resp.status_code == 503


def test_mock_mode_allows_mutation_without_token(tmp_path: Path) -> None:
    """Mock mode runs mutations without a token, isolated to a mock workspace."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.setenv("FACTORY_MOCK", "1")
        mp.setenv("FACTORY_RUNS_DIR", str(tmp_path))
        mp.delenv("FACTORY_OPERATOR_TOKEN", raising=False)
        resp = client.post("/api/control", json=_VALID_CONTROL)
    assert resp.status_code == 200
    assert resp.json()["action"] == "pause"


def test_cors_uses_allowlist_not_wildcard() -> None:
    """CORS echoes only an allowlisted origin and never `*` (no credentialed-wildcard)."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.setenv("FACTORY_MOCK", "1")
        disallowed = client.get(
            "/api/mission_control", headers={"Origin": "http://evil.example"}
        )
        allowed = client.get(
            "/api/mission_control", headers={"Origin": "http://localhost:3000"}
        )
    assert disallowed.headers.get("access-control-allow-origin") not in (
        "http://evil.example",
        "*",
    )
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_start_rejects_cycles_over_cap_422(tmp_path: Path) -> None:
    """`/api/start` enforces the FACTORY_MAX_CYCLES ceiling before launching anything."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.setenv("FACTORY_MOCK", "1")
        mp.setenv("FACTORY_RUNS_DIR", str(tmp_path))
        mp.setenv("FACTORY_MAX_CYCLES", "3")
        resp = client.post(
            "/api/start", json={"seed": "stellarator coil optimization", "cycles": 999}
        )
    assert resp.status_code == 422
    assert "3" in resp.json()["detail"]


@pytest.mark.parametrize(
    "hostile",
    ["..", "../etc/passwd", "/etc/passwd", "a/b", "a\\b", "x\x00y", "", ".", "   "],
)
def test_safe_path_segment_rejects_traversal(hostile: str) -> None:
    """The id-segment validator refuses any value that could escape the runs/ workspace."""
    with pytest.raises(PathTraversalRejected):
        safe_path_segment(hostile, kind="cycle_id")


def test_safe_path_segment_accepts_a_normal_id() -> None:
    """A well-formed cycle id passes through unchanged (SSOT for callers composing paths)."""
    assert safe_path_segment("live-cycle-1", kind="cycle_id") == "live-cycle-1"
