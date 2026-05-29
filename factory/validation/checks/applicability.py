# applicability.py — Which checks apply per domain (spec 009 §5; the gate fix).
#
# A check that SHOULD apply but has no data is a LOUD failure, not a silent skip.
# The applicability profile is derived from the adapter's declared `output_schema()`
# (spec 006 — the SSOT for which RunArtifacts keys the adapter promises) plus its
# `time_dependent` attribute. The orchestrator uses this to: (1) decide CFL
# applicability (time-dependent codes only), and (2) assert that every always-on
# check's required keys are present in the schema, so an adapter that drops a
# diagnostic the portfolio needs is caught at validate-time rather than passing.

from __future__ import annotations

from dataclasses import dataclass

from factory.adapter import Adapter, AdapterOutputSchema
from factory.validation.config import PortfolioConfig

# Keys every domain's adapter must DECLARE in output_schema() so the always-on
# checks have real inputs. The solver iteration counters are populated by every
# adapter but not part of the declared schema surface; the convergence check reads
# them at runtime and raises loud if genuinely absent, so they are not gated here.
_REQUIRED_COMMON_FIELDS: tuple[str, ...] = (
    "residuals.solver_residual_norm",
    "diagnostics.conservation_diagnostics",
    "diagnostics.refinement_grid_values",
    "diagnostics.limiting_case_observable",
    "diagnostics.symmetry_holdout_observable",
)


@dataclass(frozen=True)
class ApplicabilityProfile:
    """Per-candidate applicability derived from the adapter's contract."""

    time_dependent: bool
    declared_fields: frozenset[str]

    def declares(self, dotted_field: str) -> bool:
        return dotted_field in self.declared_fields


def build_profile(adapter: Adapter) -> ApplicabilityProfile:
    """Derive the applicability profile from an adapter's schema + time-dependence.

    `time_dependent` is read from the adapter instance (the W2 SSOT signal); an
    adapter that does not declare it is treated as time-independent (equilibrium)."""
    schema: AdapterOutputSchema = adapter.output_schema()
    declared = frozenset(field.name for field in schema.fields)
    time_dependent = bool(getattr(adapter, "time_dependent", False))
    return ApplicabilityProfile(time_dependent=time_dependent, declared_fields=declared)


def assert_schema_supports_portfolio(
    profile: ApplicabilityProfile, config: PortfolioConfig
) -> None:
    """Raise (via KeyError) if an always-on check's required key is undeclared.

    The orchestrator catches this and turns it into a loud FAIL — an adapter that
    drops a diagnostic the portfolio depends on must never silently pass. CFL keys
    are required only when the adapter is time-dependent."""
    missing = [field for field in _REQUIRED_COMMON_FIELDS if not profile.declares(field)]
    if profile.time_dependent:
        missing += [
            f"diagnostics.{key}"
            for key in config.cfl_diagnostic_keys
            if not profile.declares(f"diagnostics.{key}")
        ]
    if missing:
        raise KeyError(
            f"adapter output_schema does not declare required validation fields: {sorted(missing)}"
        )


__all__ = [
    "ApplicabilityProfile",
    "assert_schema_supports_portfolio",
    "build_profile",
]
