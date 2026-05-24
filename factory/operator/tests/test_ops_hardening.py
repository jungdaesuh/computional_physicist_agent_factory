"""Tests for the Wave-4 operational hardening of ``factory/operator/``.

Covers the W4-D additions layered on top of the Wave-1 security work and the
Wave-2 StateMachine-driver wiring (both of which keep their own green suites):

* liveness/readiness probes (``/api/health`` + ``/api/ready``) shape + status;
* env-driven, container-bindable serve (``FACTORY_HOST``/``FACTORY_PORT``) with a
  relaxed guard that allows a non-loopback bind ONLY when ``FACTORY_HOST`` is set
  (and warns loudly when it does);
* single-flight subprocess launch (a concurrent second ``POST /api/start`` is
  rejected) and the run-process registry (a launched run is recorded + reaped).

No live calls and no real budget-spending run: the launch path is exercised in
mock mode (no spawn) and the registry's spawn seam is stubbed everywhere else.
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory.operator.api import NonLoopbackBindRejected
from factory.operator.cli import (
    _resolve_bind_host,
    _resolve_bind_port,
    _warn_public_bind,
)
from factory.operator.http import app
from factory.operator.process_registry import (
    ProcessRegistry,
    RunAlreadyActive,
    build_run_command,
)
from factory.operator.responses import HealthResponse, ReadinessResponse

# ---------------------------------------------------------------------------
# Health / readiness probes
# ---------------------------------------------------------------------------


def test_health_is_cheap_and_open(tmp_path: Path) -> None:
    """GET /api/health is a 200 liveness probe (no auth) with the right shape."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.delenv("FACTORY_MOCK", raising=False)
        mp.delenv("FACTORY_OPERATOR_TOKEN", raising=False)
        mp.setenv("FACTORY_RUNS_DIR", str(tmp_path))
        resp = client.get("/api/health")
    assert resp.status_code == 200
    body = HealthResponse.model_validate(resp.json())
    assert body.status == "ok"


def test_ready_returns_200_and_checks_when_dependencies_ok(tmp_path: Path) -> None:
    """GET /api/ready is 200 with one passing ReadinessCheck per dependency."""
    with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
        mp.setenv("FACTORY_MOCK", "1")
        mp.setenv("FACTORY_RUNS_DIR", str(tmp_path))
        resp = client.get("/api/ready")
    assert resp.status_code == 200
    body = ReadinessResponse.model_validate(resp.json())
    assert body.ready is True
    names = {check.name for check in body.checks}
    assert names == {"config", "runs_dir", "ledger"}
    assert all(check.ok for check in body.checks)


def test_ready_returns_503_when_a_dependency_fails(tmp_path: Path) -> None:
    """A broken dependency (unresolvable config dir) makes /api/ready 503, not 500."""
    from factory import paths

    paths.config_dir.cache_clear()
    try:
        with TestClient(app) as client, pytest.MonkeyPatch.context() as mp:
            mp.setenv("FACTORY_MOCK", "1")
            mp.setenv("FACTORY_RUNS_DIR", str(tmp_path))
            mp.setenv("FACTORY_CONFIG_DIR", str(tmp_path / "does-not-exist"))
            resp = client.get("/api/ready")
    finally:
        paths.config_dir.cache_clear()
    assert resp.status_code == 503
    body = ReadinessResponse.model_validate(resp.json())
    assert body.ready is False
    config_check = next(c for c in body.checks if c.name == "config")
    assert config_check.ok is False
    # The detail must stay client-safe (no stack trace / absolute path leak).
    assert "Traceback" not in config_check.detail


# ---------------------------------------------------------------------------
# Env-driven bind + relaxed non-loopback guard
# ---------------------------------------------------------------------------


def test_bind_defaults_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing set, the server binds the loopback default on the default port."""
    monkeypatch.delenv("FACTORY_HOST", raising=False)
    monkeypatch.delenv("FACTORY_PORT", raising=False)
    assert _resolve_bind_host(None) == "127.0.0.1"
    assert _resolve_bind_port(None) == 8765


def test_factory_host_and_port_env_are_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    """FACTORY_HOST/FACTORY_PORT override the CLI flags and the defaults."""
    monkeypatch.setenv("FACTORY_HOST", "0.0.0.0")
    monkeypatch.setenv("FACTORY_PORT", "9100")
    # Env wins even over an explicit (loopback) --host/--port flag.
    assert _resolve_bind_host("127.0.0.1") == "0.0.0.0"
    assert _resolve_bind_port(7000) == 9100


def test_non_loopback_flag_without_env_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-loopback --host with no FACTORY_HOST keeps the loud guard (rejected)."""
    monkeypatch.delenv("FACTORY_HOST", raising=False)
    with pytest.raises(NonLoopbackBindRejected):
        _resolve_bind_host("0.0.0.0")


def test_non_loopback_bind_allowed_only_with_explicit_factory_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-loopback bind is permitted ONLY when FACTORY_HOST is explicitly set."""
    monkeypatch.setenv("FACTORY_HOST", "0.0.0.0")
    assert _resolve_bind_host(None) == "0.0.0.0"


def test_public_bind_warns_loudly(caplog: pytest.LogCaptureFixture) -> None:
    """Binding a non-loopback interface emits a loud WARNING about auth + boundary."""
    with caplog.at_level(logging.WARNING, logger="factory.operator.cli"):
        _warn_public_bind("0.0.0.0")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "expected a loud warning on non-loopback bind"
    message = warnings[-1].getMessage()
    assert "NON-LOOPBACK" in message
    assert "FACTORY_OPERATOR_TOKEN" in message
    assert "reverse proxy" in message or "firewall" in message


def test_malformed_factory_port_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-integer FACTORY_PORT is rejected loudly (infrastructure misconfig)."""
    monkeypatch.setenv("FACTORY_PORT", "not-a-port")
    with pytest.raises(SystemExit):
        _resolve_bind_port(None)


# ---------------------------------------------------------------------------
# Subprocess lifecycle: registry + single-flight + reaping
# ---------------------------------------------------------------------------


@pytest.fixture
def live_sleeper() -> Iterator[int]:
    """A real detached child in its OWN session/group; yields its PID, then reaps it.

    Models a spawned run faithfully (``start_new_session=True`` makes it a process-
    group leader distinct from the test runner), so a registry that SIGTERMs the
    run's group on shutdown can never signal pytest's own group. The child is a
    short-lived sleeper, killed and waited on at teardown regardless of outcome.
    """
    proc = subprocess.Popen(  # noqa: S603 — fixed argv, shell=False
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        yield proc.pid
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_single_flight_rejects_concurrent_second_launch(
    tmp_path: Path, live_sleeper: int
) -> None:
    """The OS-level lock makes launch single-flight: a second launch is rejected.

    The spawner returns a real, live, detached child PID so the lock is held by an
    actually-running run; the second launch must lose the single-flight race.
    """
    registry = ProcessRegistry(tmp_path, spawner=lambda _cmd, _log_path: live_sleeper)
    first = registry.launch(
        cycle_id="cycle-a",
        cmd=build_run_command(seed="x", cycles=1, cycle_id="cycle-a"),
    )
    assert first.cycle_id == "cycle-a"
    # While the first run holds the lock, a second launch is rejected.
    with pytest.raises(RunAlreadyActive) as exc:
        registry.launch(cycle_id="cycle-b", cmd=["x"])
    assert exc.value.active_cycle_id == "cycle-a"


def test_start_endpoint_reports_already_running_on_concurrent_launch(
    tmp_path: Path, live_sleeper: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/start twice (live path, stubbed spawn) -> second is already_running.

    Live mode is forced so the real single-flight path runs end-to-end through the
    HTTP layer, but the registry's spawn seam returns a real detached sleeper PID —
    no real budget-spending run is launched. The TestClient context manager drives
    the lifespan shutdown (terminate_all), which safely signals the sleeper's group.
    """
    from factory.operator import process_registry

    # Env set via the function-scoped monkeypatch so it stays applied through the
    # TestClient context exit — that exit drives the lifespan shutdown, which must
    # resolve the SAME tmp_path registry to terminate the run it launched.
    monkeypatch.delenv("FACTORY_MOCK", raising=False)
    monkeypatch.setenv("FACTORY_OPERATOR_TOKEN", "tok")
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(process_registry, "_default_spawner", lambda _cmd, _lp: live_sleeper)
    # Drop any memoized registry so our patched spawner is used for tmp_path.
    process_registry._REGISTRIES.clear()
    try:
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer tok"}
            body = {"seed": "stellarator coil optimization", "cycles": 1}
            first = client.post("/api/start", json=body, headers=headers)
            second = client.post("/api/start", json=body, headers=headers)
        # TestClient exited -> lifespan shutdown ran terminate_all on the tmp_path
        # registry, signaling the sleeper's group (never the test runner's).
        assert first.status_code == 200
        assert first.json()["status"] == "launched"
        assert second.status_code == 200
        assert second.json()["status"] == "already_running"
        assert second.json()["cycle_id"] == first.json()["cycle_id"]
        # Shutdown drained the run: the single-flight lock was released.
        assert not (tmp_path / "_operator" / "run.lock").exists()
    finally:
        process_registry._REGISTRIES.clear()


def test_launched_run_is_recorded_and_reaped(tmp_path: Path) -> None:
    """A launched run is recorded (lockfile + active_run); a dead PID is reaped.

    The spawner returns a PID that is never alive, so after launch the registry's
    reconciliation observes a finished child, releases the lock, and reports no
    active run — proving the reaping path (no real process is started).
    """
    recorded: list[object] = []

    def spawner(cmd: object, _log_path: object) -> int:
        recorded.append(cmd)
        return 2_147_483_646  # a PID that does not exist -> treated as finished

    registry = ProcessRegistry(tmp_path, spawner=spawner)
    run = registry.launch(cycle_id="cycle-x", cmd=["x"])
    assert run.cycle_id == "cycle-x"
    assert len(recorded) == 1
    # The lockfile was written with the recorded run.
    lockfile = tmp_path / "_operator" / "run.lock"
    assert lockfile.exists()
    # Reconciliation reaps the dead PID: no active run, lock released.
    assert registry.active_run() is None
    assert not lockfile.exists()
    # A fresh launch is now permitted (the single-flight lock was released).
    again = registry.launch(cycle_id="cycle-y", cmd=["x"])
    assert again.cycle_id == "cycle-y"


def test_terminate_all_releases_a_dead_lock(tmp_path: Path) -> None:
    """terminate_all reconciles and clears a lock whose recorded PID is already dead."""
    registry = ProcessRegistry(tmp_path, spawner=lambda _cmd, _lp: 2_147_483_646)
    registry.launch(cycle_id="cycle-z", cmd=["x"])
    lockfile = tmp_path / "_operator" / "run.lock"
    assert lockfile.exists()
    registry.terminate_all(grace_seconds=0.1)
    assert not lockfile.exists()
    assert registry.active_run() is None
