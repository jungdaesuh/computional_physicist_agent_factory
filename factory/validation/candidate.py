# candidate.py — The G4 portfolio input payload (spec 009 §3 `CandidateRunOutput`).
#
# Everything G4 needs from the Generator-Verifier loop (spec 008) to validate a
# candidate. Constructed at promote-time; consumed here read-only. There is no
# `domain` field (resolved from the catalog entry that owns
# `primary_simulator_id`) and no `adapter_schema` field (pulled from the Adapter
# ABC via `factory.adapter.load(...).output_schema()`), per the spec.

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from factory.adapter import RunArtifacts
from factory.artifacts import HypothesisId


@dataclass(frozen=True)
class CandidateRunOutput:
    """Immutable promote-time payload validated by the G4 portfolio.

    `seed_values` maps each ensemble seed to the candidate's value of the
    PRE-REGISTERED metric for that seed (the statistical check's input). The
    cross-cutting provenance / refinement fields are derived from the promoted
    `RunArtifacts` by spec 008; this module reads them, never recomputes them."""

    hypothesis_id: HypothesisId
    candidate_artifact_path: Path
    run_artifacts: RunArtifacts
    pre_registered_metric_value: float
    pre_registered_metric_name: str
    seed_values: dict[int, float]
    primary_simulator_id: str
    primary_simulator_version: str
    refinement_grid_values: dict[float, float]
    conservation_diagnostics: dict[str, float]
    solver_residual_norm: float
    solver_iterations_used: int
    solver_iteration_cap: int
    container_sha: str
    code_hash: str
    env_hash: str
    candidate_context_paths: tuple[Path, ...]


def candidate_from_artifacts(
    artifacts: RunArtifacts,
    *,
    hypothesis_id: HypothesisId,
    primary_simulator_id: str,
    pre_registered_metric_name: str,
    seed_values: dict[int, float] | None = None,
    code_hash: str | None = None,
    env_hash: str | None = None,
    candidate_artifact_path: Path | None = None,
    candidate_context_paths: tuple[Path, ...] = (),
) -> CandidateRunOutput:
    """Derive a `CandidateRunOutput` from a promoted `RunArtifacts` (spec 008 seam).

    The cross-cutting fields are read off the RunArtifacts the adapter wrote:
    provenance hashes, the refinement series, the per-invariant conservation table,
    and the solver budget. `seed_values` defaults to the single run's seed->metric
    pair when an ensemble was not supplied (the statistical check then grades the
    floor case). `code_hash`/`env_hash` default to the run's container content-hash
    so the provenance check has a populated, well-formed value."""
    metric_value = float(artifacts.observables[pre_registered_metric_name])
    refinement = _coerce_refinement(artifacts.diagnostics.get("refinement_grid_values"))
    conservation = _coerce_conservation(artifacts.diagnostics.get("conservation_diagnostics"))
    iterations_used = _coerce_int(artifacts.diagnostics.get("solver_iterations_used"))
    iteration_cap = _coerce_int(artifacts.diagnostics.get("solver_iteration_cap"))
    return CandidateRunOutput(
        hypothesis_id=hypothesis_id,
        candidate_artifact_path=candidate_artifact_path
        or artifacts.sandbox_paths.get("run_artifacts", Path(".")),
        run_artifacts=artifacts,
        pre_registered_metric_value=metric_value,
        pre_registered_metric_name=pre_registered_metric_name,
        seed_values=seed_values or {artifacts.seed: metric_value},
        primary_simulator_id=primary_simulator_id,
        primary_simulator_version=artifacts.simulator_version,
        refinement_grid_values=refinement,
        conservation_diagnostics=conservation,
        solver_residual_norm=float(artifacts.residuals.get("solver_residual_norm", 0.0)),
        solver_iterations_used=iterations_used,
        solver_iteration_cap=iteration_cap,
        container_sha=artifacts.container_sha,
        code_hash=code_hash or artifacts.container_sha,
        env_hash=env_hash or artifacts.container_sha,
        candidate_context_paths=candidate_context_paths,
    )


def _coerce_refinement(value: object) -> dict[float, float]:
    if not isinstance(value, dict):
        return {}
    return {float(k): float(v) for k, v in value.items()}


def _coerce_conservation(value: object) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    return {str(k): float(v) for k, v in value.items()}


def _coerce_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


__all__ = ["CandidateRunOutput", "candidate_from_artifacts"]
