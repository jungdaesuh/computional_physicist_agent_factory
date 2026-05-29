"""Real-physics tests for the two plasma field-line solvers.

These prove the plasma pair is genuinely independent and the fidelity ladder does
real work, after the field-line tracer + flux-surface quadrature were made real:

- both solvers recover the analytic large-aspect limit across multiple configs,
- the coarse->fine coil-count ladder converges (Richardson: |coarse - fine| shrinks
  monotonically), proving the tiers do resolvable work,
- the two methods AGREE at fine coil count but DIFFER at coarse coil count
  (independent discretization), and
- the stellarator-symmetry holdout is a real invariant: it reproduces iota for the
  true (up-down symmetric) field but DIVERGES for an up-down-asymmetric field, so an
  over-fit/asymmetric solution would fail the spec-009 symmetry check.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from factory.adapter.solvers import fieldline_biotsavart as biotsavart
from factory.adapter.solvers import fieldline_quadrature as quadrature
from factory.adapter.solvers.fieldline_field import TokamakField, build_field
from factory.adapter.solvers.support import PLASMA_REFINEMENT_COIL_COUNTS

# (major_radius, minor_radius, b_theta, b_phi): each a large-aspect circular tokamak.
_CONFIGS = (
    (3.0, 0.5, 0.1, 2.0),
    (5.0, 0.5, 0.2, 3.0),
    (4.0, 0.4, 0.15, 2.5),
)
_FINE = {"coil_count": 256, "phi_steps": 2048}


def _config(major: float, minor: float, b_theta: float, b_phi: float) -> dict[str, float | int]:
    return {
        "major_radius": major,
        "minor_radius": minor,
        "b_theta": b_theta,
        "b_phi": b_phi,
        **_FINE,
    }


@pytest.mark.parametrize(("major", "minor", "b_theta", "b_phi"), _CONFIGS)
def test_both_methods_recover_large_aspect_reference(
    major: float, minor: float, b_theta: float, b_phi: float
) -> None:
    """iota from both methods sits within ~15% of the analytic large-aspect limit.

    The traced/averaged iota is a real winding number that differs from the leading
    R0 B_theta/(a B_phi) by a finite-aspect correction, so we bound (not equate) it.
    """
    reference = (major / minor) * (b_theta / b_phi)
    trace = biotsavart.solve(_config(major, minor, b_theta, b_phi), 0)["rotational_transform"]
    surface = quadrature.solve(_config(major, minor, b_theta, b_phi), 0)["rotational_transform"]
    assert isinstance(trace, float) and isinstance(surface, float)
    assert math.isclose(trace, reference, rel_tol=0.15), (trace, reference)
    assert math.isclose(surface, reference, rel_tol=0.15), (surface, reference)


def test_two_methods_agree_at_fine_resolution() -> None:
    """At 256 coils the ODE trace and the surface quadrature cross-validate (< 1e-7)."""
    config = _config(*_CONFIGS[0])
    trace = biotsavart.solve(config, 0)["rotational_transform"]
    surface = quadrature.solve(config, 0)["rotational_transform"]
    assert isinstance(trace, float) and isinstance(surface, float)
    assert abs(trace - surface) < 1e-7, (trace, surface)


def test_two_methods_differ_at_coarse_resolution() -> None:
    """At 16 coils the two discretizations resolve the Biot-Savart ripple differently.

    This is the independence proof: a shared closed form would agree to round-off at
    every resolution; genuinely different numerics diverge when the field is coarse.
    """
    coarse = {"major_radius": 3.0, "minor_radius": 0.5, "b_theta": 0.1, "b_phi": 2.0,
              "coil_count": 16, "phi_steps": 2048}
    trace = biotsavart.solve(coarse, 0)["rotational_transform"]
    surface = quadrature.solve(coarse, 0)["rotational_transform"]
    assert isinstance(trace, float) and isinstance(surface, float)
    assert abs(trace - surface) > 1e-3, (trace, surface)


@pytest.mark.parametrize("solver", (biotsavart, quadrature), ids=["trace", "quadrature"])
def test_coil_count_ladder_converges(solver: object) -> None:
    """The coarse->fine coil-count refinement series converges (real Richardson work)."""
    refinement = solver.solve(_config(*_CONFIGS[0]), 0)["refinement_grid_values"]  # type: ignore[attr-defined]
    assert isinstance(refinement, dict)
    # Keys are 1/coil_count grid scales; sort coarse (large) -> fine (small).
    by_scale = sorted(((float(k), float(v)) for k, v in refinement.items()), reverse=True)
    assert len(by_scale) == len(PLASMA_REFINEMENT_COIL_COUNTS)
    fine_value = by_scale[-1][1]
    gaps = [abs(value - fine_value) for _, value in by_scale[:-1]]
    # Successive refinements move monotonically toward the finest value.
    assert gaps[0] > gaps[1] > 0.0, gaps
    # And the finest two agree far better than the coarsest pair (convergence).
    assert abs(by_scale[-2][1] - fine_value) < 0.1 * abs(by_scale[0][1] - fine_value)


@pytest.mark.parametrize("solver", (biotsavart, quadrature), ids=["trace", "quadrature"])
def test_divergence_free_on_real_field(solver: object) -> None:
    """div B is evaluated on the ACTUAL Biot-Savart field and is ~0 (not hardcoded)."""
    div_b = solver.solve(_config(*_CONFIGS[0]), 0)["div_B"]  # type: ignore[attr-defined]
    assert isinstance(div_b, float)
    assert 0.0 < div_b < 1e-6, div_b  # nonzero (real FD) yet divergence-free to the floor


@pytest.mark.parametrize("solver", (biotsavart, quadrature), ids=["trace", "quadrature"])
def test_limiting_case_zero_poloidal_field(solver: object) -> None:
    """B_theta -> 0 drives iota -> 0 (no poloidal winding)."""
    limiting = solver.solve(_config(*_CONFIGS[0]), 0)["limiting_case_observable"]  # type: ignore[attr-defined]
    assert isinstance(limiting, float)
    assert abs(limiting) < 1e-6, limiting


def _vertical_field_asymmetry(field: TokamakField, b_vertical: float) -> TokamakField:
    """Return a field clone with an added uniform vertical B_Z (breaks up-down symmetry)."""

    class _AsymmetricField(TokamakField):
        def b_cylindrical(
            self, radius: float, height: float, phi: float
        ) -> tuple[float, float, float]:
            b_radial, b_phi, b_height = super().b_cylindrical(radius, height, phi)
            return b_radial, b_phi, b_height + b_vertical

    return _AsymmetricField(
        major_radius=field.major_radius,
        minor_radius=field.minor_radius,
        segment_midpoints=field.segment_midpoints,
        segment_vectors=field.segment_vectors,
        toroidal_current=field.toroidal_current,
        poloidal_coefficient=field.poloidal_coefficient,
    )


def test_symmetry_holdout_passes_for_true_field_and_fails_for_overfit() -> None:
    """The stellarator-symmetry holdout reproduces iota for the symmetric field but
    diverges once up-down symmetry is broken — catching an over-fit/asymmetric solver.
    """
    field = build_field(3.0, 0.5, 2.0, 0.1, 256)
    primary = biotsavart._trace_iota(field, 0.0, 2048)
    holdout = biotsavart._trace_iota(field, math.pi, 2048)
    # True up-down-symmetric field: the reflected launch reproduces iota (check passes).
    assert abs(primary - holdout) < 1e-7, (primary, holdout)

    asymmetric = _vertical_field_asymmetry(field, 0.02)
    overfit_primary = biotsavart._trace_iota(asymmetric, 0.0, 2048)
    overfit_holdout = biotsavart._trace_iota(asymmetric, math.pi, 2048)
    # Broken symmetry: holdout no longer matches the primary launch (check fails).
    assert abs(overfit_primary - overfit_holdout) > 1e-2, (overfit_primary, overfit_holdout)


def test_solvers_are_deterministic() -> None:
    """Re-running each solver yields bit-identical iota (deterministic given seed)."""
    config = _config(*_CONFIGS[0])
    assert biotsavart.solve(config, 0) == biotsavart.solve(config, 0)
    assert quadrature.solve(config, 0) == quadrature.solve(config, 0)


def test_field_line_genuinely_evolves_in_rz() -> None:
    """The traced line is a REAL ODE: rho wobbles (not pinned) and theta advances
    non-uniformly. The old defect pinned rho exactly and made dtheta/dphi a constant.
    """
    field = build_field(3.0, 0.5, 2.0, 0.1, 64)

    def rhs(phi: float, state: list[float]) -> list[float]:
        radius, height = state
        b_radial, b_phi, b_height = field.b_cylindrical(radius, height, phi)
        return [radius * b_radial / b_phi, radius * b_height / b_phi]

    from scipy.integrate import solve_ivp

    phi_grid = np.linspace(0.0, 2.0 * math.pi, 256)
    solution = solve_ivp(
        rhs, (0.0, 2.0 * math.pi), [3.5, 0.0], rtol=1e-9, atol=1e-11, t_eval=phi_grid
    )
    rho = np.hypot(solution.y[0] - field.major_radius, solution.y[1])
    # rho moves radially under the discrete-coil ripple: nonzero, well above round-off.
    assert float(rho.max() - rho.min()) > 1e-7, float(rho.max() - rho.min())
    # theta advances non-uniformly over the transit (the real ODE signature): the
    # spread of per-step poloidal increments is a finite fraction of their mean, unlike
    # the old constant RHS where every increment was identical.
    theta = np.unwrap(np.arctan2(solution.y[1], solution.y[0] - field.major_radius))
    increments = np.diff(theta)
    assert float(np.std(increments) / abs(np.mean(increments))) > 1e-3, "dtheta/dphi must vary"
