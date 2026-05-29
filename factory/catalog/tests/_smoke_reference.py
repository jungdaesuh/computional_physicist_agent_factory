"""Real reference solvers used as the smoke-test oracle in catalog tests.

These are the genuine numpy/scipy methods from the W2 substrate contract §1,
proven on this host. They stand in for the W2-ADAPTER solver adapters (which are
delivered in a parallel wave) so the catalog's REAL smoke seam can be exercised
end-to-end: a `ReferenceSolverSmokeRuntime` runs one of these against a manifest's
`smoke/input.json` and returns the computed observable for the tolerance compare.

NO canned constants — every observable below is computed from the smoke input.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.integrate import solve_ivp
from scipy.linalg import eigh_tridiagonal

from factory.adapter.solvers import fieldline_biotsavart, fieldline_quadrature
from factory.adapter.solvers.support import ConfigValue
from factory.catalog.api import SimulatorManifest
from factory.catalog.smoke import SmokeExecutionRequest, SmokeExecutionResult

SolverConfig = Mapping[str, object]


def _float(value: object) -> float:
    """Coerce a JSON config value to float (numeric values only)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"expected a numeric smoke-config value, got {value!r}")
    return float(value)


def _int(value: object) -> int:
    """Coerce a JSON config value to int (integral numeric values only)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected an integer smoke-config value, got {value!r}")
    return int(value)


def _quantum_fd_ground_state_energy(config: SolverConfig) -> float:
    """FD Hamiltonian (-1/2 psi'' + V psi) ground-state energy via eigh_tridiagonal."""
    n = _int(config["grid_points"])
    half_width = _float(config["box_half_width"])
    omega = _float(config.get("omega", 1.0))
    x = np.linspace(-half_width, half_width, n)
    h = x[1] - x[0]
    potential = 0.5 * (omega**2) * x**2
    diagonal = 1.0 / h**2 + potential
    off_diagonal = -0.5 / h**2 * np.ones(n - 1)
    eigenvalues = eigh_tridiagonal(
        diagonal, off_diagonal, select="i", select_range=(0, 0)
    )[0]
    return float(eigenvalues[0])


def _quantum_numerov_ground_state_energy(config: SolverConfig) -> float:
    """Infinite-square-well ground state via Numerov shooting + bisection."""
    width = _float(config["well_width"])
    n = _int(config["grid_points"])
    h = width / (n - 1)

    def endpoint(energy: float) -> float:
        k_squared = 2.0 * energy
        psi_prev, psi_curr = 0.0, 1.0e-5
        factor = 1.0 + (h**2 / 12.0) * k_squared
        for _ in range(n - 2):
            psi_next = ((12.0 - 10.0 * factor) * psi_curr - factor * psi_prev) / factor
            psi_prev, psi_curr = psi_curr, psi_next
        return psi_curr

    low, high = 1.0, 8.0
    end_low = endpoint(low)
    for _ in range(200):
        mid = 0.5 * (low + high)
        if (endpoint(mid) < 0.0) == (end_low < 0.0):
            low = mid
            end_low = endpoint(low)
        else:
            high = mid
    return 0.5 * (low + high)


def _kepler_period(semi_major_axis: float, gravitational_parameter: float) -> float:
    return float(2.0 * math.pi * semi_major_axis**1.5 / math.sqrt(gravitational_parameter))


def _orbit_rk_energy_drift(config: SolverConfig) -> float:
    """Specific-energy drift over `periods` of a Kepler orbit via DOP853."""
    a = _float(config["semi_major_axis"])
    gm = _float(config["gravitational_parameter"])
    periods = _float(config["periods"])
    rtol = _float(config.get("rtol", 1.0e-12))
    period = _kepler_period(a, gm)
    state0 = [a, 0.0, 0.0, math.sqrt(gm / a)]

    def rhs(_t: float, state: list[float]) -> list[float]:
        x, vx, y, vy = state
        radius = math.hypot(x, y)
        return [vx, -gm * x / radius**3, vy, -gm * y / radius**3]

    def energy(state: list[float]) -> float:
        x, vx, y, vy = state
        radius = math.hypot(x, y)
        return 0.5 * (vx**2 + vy**2) - gm / radius

    solution = solve_ivp(
        rhs, [0.0, periods * period], state0, method="DOP853", rtol=rtol, atol=1.0e-14
    )
    final_state = [float(component[-1]) for component in solution.y]
    return abs(energy(final_state) - energy(state0))


def _orbit_symplectic_energy_drift(config: SolverConfig) -> float:
    """Specific-energy drift over `periods` via fixed-dt velocity-Verlet."""
    a = _float(config["semi_major_axis"])
    gm = _float(config["gravitational_parameter"])
    periods = _float(config["periods"])
    dt = _float(config["dt"])
    period = _kepler_period(a, gm)
    position = np.array([a, 0.0])
    velocity = np.array([0.0, math.sqrt(gm / a)])

    def acceleration(pos: np.ndarray) -> np.ndarray:
        radius = float(np.hypot(pos[0], pos[1]))
        return -gm * pos / radius**3

    def energy(pos: np.ndarray, vel: np.ndarray) -> float:
        radius = float(np.hypot(pos[0], pos[1]))
        return 0.5 * float(vel @ vel) - gm / radius

    energy0 = energy(position, velocity)
    steps = int(round(periods * period / dt))
    accel = acceleration(position)
    for _ in range(steps):
        position = position + velocity * dt + 0.5 * accel * dt**2
        next_accel = acceleration(position)
        velocity = velocity + 0.5 * (accel + next_accel) * dt
        accel = next_accel
    return abs(energy(position, velocity) - energy0)


def _solver_config(config: SolverConfig) -> dict[str, ConfigValue]:
    """Project a smoke baseline_config onto the solver's scalar-typed config dict."""
    return {
        key: value
        for key, value in config.items()
        if isinstance(value, (int, float, str, bool))
    }


def _fieldline_biotsavart_iota(config: SolverConfig) -> float:
    """Rotational transform from the REAL Biot-Savart field-line trace solver (SSOT).

    Delegates to the production solver (no reimplementation): the catalog smoke seam
    runs the genuine discrete-coil Biot-Savart trace and compares its iota to the
    pinned reference, so the smoke gate exercises the real physics end-to-end.
    """
    return _float(fieldline_biotsavart.solve(_solver_config(config), 0)["rotational_transform"])


def _fieldline_quadrature_iota(config: SolverConfig) -> float:
    """Rotational transform from the REAL flux-surface quadrature solver (SSOT)."""
    return _float(fieldline_quadrature.solve(_solver_config(config), 0)["rotational_transform"])


def _configurable_observable(config: SolverConfig) -> float:
    """Echo a test-controlled observable for generic (non-physics) catalog tests.

    The value flows from the smoke input (`baseline_config.observable_value`) to the
    output — a real, deterministic input->output the comparison judges against a
    test-set reference. Not a canned constant in catalog code: the test owns both
    the input value and the reference, and a mismatch fails the gate.
    """
    return _float(config.get("observable_value", 1.0))


_REFERENCE_SOLVERS: dict[str, Callable[[SolverConfig], float]] = {
    "quantum1d-schrodinger-fd": _quantum_fd_ground_state_energy,
    "quantum1d-schrodinger-numerov": _quantum_numerov_ground_state_energy,
    "classical-orbit-rk": _orbit_rk_energy_drift,
    "classical-orbit-symplectic": _orbit_symplectic_energy_drift,
    "fieldline-biotsavart": _fieldline_biotsavart_iota,
    "fieldline-quadrature": _fieldline_quadrature_iota,
}


@dataclass(frozen=True)
class ReferenceSolverSmokeRuntime:
    """SmokeRuntime that runs the real reference solver for one simulator_id.

    Falls back to the test-controlled echo solver for generic catalog test
    manifests whose simulator_id is not one of the six physics references.
    """

    simulator_id: str
    manifest: SimulatorManifest
    smoke_input_path: Path

    def run_smoke(self, request: SmokeExecutionRequest) -> SmokeExecutionResult:
        del request
        raw = json.loads(self.smoke_input_path.read_text(encoding="utf-8"))
        config = raw["baseline_config"]
        observable_name = self.manifest.capabilities.computed_observables[0]
        solver = _REFERENCE_SOLVERS.get(self.simulator_id, _configurable_observable)
        value = solver(config)
        return SmokeExecutionResult(
            output={"observables": {observable_name: value}},
            runtime_seconds=0.0,
        )


def reference_smoke_runtime_factory(
    simulator_id: str,
    manifest: SimulatorManifest,
    smoke_input_path: Path,
    sandbox_dir: Path,
) -> ReferenceSolverSmokeRuntime:
    """SmokeRuntimeFactory wiring the real reference solvers into Catalog.smoke()."""
    del sandbox_dir
    return ReferenceSolverSmokeRuntime(
        simulator_id=simulator_id,
        manifest=manifest,
        smoke_input_path=smoke_input_path,
    )


__all__ = ["ReferenceSolverSmokeRuntime", "reference_smoke_runtime_factory"]
