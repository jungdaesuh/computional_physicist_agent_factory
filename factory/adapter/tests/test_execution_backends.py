"""Tests for the pluggable execution backends and the §2.3 content-hash provenance."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.adapter.errors import AdapterRuntimeFailure
from factory.adapter.execution import (
    BackendUnavailable,
    ContainerBackend,
    InProcessBackend,
    RawSolverOutput,
    SolverBlueprint,
    SubprocessBackend,
    content_hash,
    pinned_version_string,
    select_backend,
)

_FD_ENTRYPOINT = "factory.adapter.solvers.quantum_fd:solve"
_FD_CONFIG = {"grid_points": 256, "box_length": 8.0, "omega": 1.0}


def _blueprint(mode_tag: str = "dry_run") -> SolverBlueprint:
    return SolverBlueprint(
        simulator_id="quantum1d-schrodinger-fd",
        entrypoint=_FD_ENTRYPOINT,
        solver_config=_FD_CONFIG,
        seed=7,
        fidelity_tier=mode_tag,
    )


def test_in_process_backend_runs_real_solver(tmp_path: Path) -> None:
    backend = InProcessBackend()
    assert backend.available()
    raw = backend.run(_blueprint(), {}, tmp_path)
    assert isinstance(raw, RawSolverOutput)
    assert raw.backend_mode == "in_process"
    assert abs(float(raw.values["ground_state_energy"]) - 0.5) < 1e-3  # type: ignore[arg-type]
    assert raw.version_hash.startswith("sha256:")
    assert raw.wall_clock_seconds >= 0.0


def test_subprocess_backend_matches_in_process(tmp_path: Path) -> None:
    """The genver-sandboxed subprocess produces the identical numeric result."""
    backend = SubprocessBackend()
    assert backend.available()
    in_process = InProcessBackend().run(_blueprint(), {}, tmp_path / "ip")
    subprocess_out = backend.run(_blueprint(), {}, tmp_path / "sub")
    assert subprocess_out.backend_mode == "subprocess"
    assert subprocess_out.values["ground_state_energy"] == in_process.values["ground_state_energy"]
    # Same solver source + env + config => identical content-hash across modes.
    assert subprocess_out.version_hash == in_process.version_hash


def test_container_backend_degrades_to_unavailable(tmp_path: Path) -> None:
    """Docker is absent on this host: available()=False, run() raises BackendUnavailable."""
    backend = ContainerBackend()
    assert backend.available() is False
    with pytest.raises(BackendUnavailable, match="pending"):
        backend.run(_blueprint(), {}, tmp_path)


def test_select_backend_maps_modes_and_override() -> None:
    assert isinstance(select_backend("in_process"), InProcessBackend)
    assert isinstance(select_backend("subprocess"), SubprocessBackend)
    assert isinstance(select_backend("container"), ContainerBackend)
    override = InProcessBackend()
    assert select_backend("container", override=override) is override
    with pytest.raises(ValueError, match="unknown execution mode"):
        select_backend("nonsense")  # type: ignore[arg-type]


def test_content_hash_is_deterministic_and_config_sensitive() -> None:
    first = content_hash(_FD_ENTRYPOINT, _FD_CONFIG)
    again = content_hash(_FD_ENTRYPOINT, _FD_CONFIG)
    changed = content_hash(_FD_ENTRYPOINT, {**_FD_CONFIG, "grid_points": 512})
    assert first == again
    assert first != changed
    assert first.startswith("sha256:")


def test_pinned_version_string_is_concrete() -> None:
    version = pinned_version_string()
    assert version.startswith("numpy==")
    assert "scipy==" in version


def test_resolve_solver_rejects_out_of_package_entrypoint(tmp_path: Path) -> None:
    bad = SolverBlueprint(
        simulator_id="x",
        entrypoint="os:getcwd",
        solver_config={},
        seed=0,
        fidelity_tier="dry_run",
    )
    with pytest.raises(ValueError, match="outside"):
        InProcessBackend().run(bad, {}, tmp_path)


def test_subprocess_backend_rejects_out_of_package_entrypoint(tmp_path: Path) -> None:
    """SubprocessBackend enforces the first-party solver prefix in-backend (defense in depth).

    Without the guard, ``find_spec('os')`` would succeed and the sandbox child would
    load an arbitrary stdlib module by file path; the guard rejects it LOUD before
    any sandbox launch, matching InProcessBackend's ``resolve_solver`` guarantee.
    """
    bad = SolverBlueprint(
        simulator_id="x",
        entrypoint="os:getcwd",
        solver_config={},
        seed=0,
        fidelity_tier="dry_run",
    )
    with pytest.raises(AdapterRuntimeFailure, match="outside"):
        SubprocessBackend().run(bad, {}, tmp_path)
