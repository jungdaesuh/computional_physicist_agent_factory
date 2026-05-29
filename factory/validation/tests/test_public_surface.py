"""Package-root public-surface contract (spec 009 §5.11, §7).

`factory.validation.api` owns the canonical `__all__`. The package root MUST
re-export that exact surface so consumers (the spec-003 state machine G4) import
the whole contract — including `gate_outcome_for` and `run_portfolio` — from
`factory.validation` instead of reaching into submodules. This test fails closed
if any public symbol becomes under-exported at the root again."""

from __future__ import annotations

import factory.validation as pkg
from factory.validation import gate_outcome_for, run_portfolio
from factory.validation.api import __all__ as api_all
from factory.validation.portfolio import gate_outcome_for as portfolio_gate_outcome_for
from factory.validation.portfolio import run_portfolio as portfolio_run_portfolio


def test_g4_entrypoints_importable_from_package_root() -> None:
    """The G4 wiring imports `gate_outcome_for` + `run_portfolio` from the root.

    They must resolve to the single portfolio SSOT, not a divergent copy."""
    assert gate_outcome_for is portfolio_gate_outcome_for
    assert run_portfolio is portfolio_run_portfolio


def test_package_root_reexports_exact_api_surface() -> None:
    """The root `__all__` mirrors `api.__all__` (SSOT), no more and no less."""
    assert set(pkg.__all__) == set(api_all)
    # Every advertised name is actually bound on the package object.
    for name in pkg.__all__:
        assert hasattr(pkg, name), f"{name} advertised in __all__ but not bound"
