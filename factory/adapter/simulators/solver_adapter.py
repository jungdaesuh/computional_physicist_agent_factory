"""Shared base for the six REAL physics adapters.

A :class:`SolverAdapter` wraps a real numpy/scipy solver (in ``factory.adapter.solvers``)
behind an :class:`~factory.adapter.execution.ExecutionBackend`. ``run`` builds a
:class:`SolverBlueprint` from the ``ExperimentSpec`` (the physical-problem knobs from
``control_definition.baseline_config`` PLUS the fidelity-tier discretization knobs),
dispatches it to the backend, and maps the backend's :class:`RawSolverOutput` onto the
contract §3.1 ``RunArtifacts`` fields. The OBSERVABLE is the value the solver COMPUTES —
``baseline_config`` defines the experiment, it is never echoed as the result.

This base is intentionally NOT a subclass of ``ReferenceAdapter``: the G4 gate marks a
run as a fixture (and forces ``inconclusive``) via ``isinstance(adapter, ReferenceAdapter)``,
so a real adapter must sit outside that hierarchy to be graded on its real physics.

Determinism: every field is a deterministic function of ``(solver_config, seed)``;
``wall_clock_seconds``/``cost_usd`` are the only non-deterministic provenance values and
are excluded from any inputs hash. ``RunArtifacts`` is frozen and written once.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path

from factory.adapter.abstract import (
    AcceptanceController,
    Adapter,
    BlueprintComponents,
    ConstraintAggregator,
    ConstraintHandle,
    DiscretizationHandle,
    Discretizer,
    LocalPolisher,
    RestartController,
    SolverState,
    UpdateStepOperator,
)
from factory.adapter.errors import (
    AdapterContractViolation,
    AdapterRuntimeFailure,
    SimulatorConfigInvalid,
)
from factory.adapter.execution import (
    BackendUnavailable,
    ExecutionBackend,
    ExecutionMode,
    RawSolverOutput,
    SolverBlueprint,
    pinned_version_string,
    select_backend,
)
from factory.adapter.execution.backend import SolverConfigValue
from factory.adapter.types import (
    AdapterOutputField,
    AdapterOutputSchema,
    RunArtifacts,
    adapter_output_dir,
    assert_output_schema_satisfied,
)
from factory.artifacts import ExperimentSpec

CANONICAL_TENSOR_FILENAME = "canonical.npz"
RUN_ARTIFACTS_FILENAME = "run_artifacts.json"
RAW_SOLVER_FILENAME = "raw_solver_output.json"

ConfigValue = SolverConfigValue
TierConfigFn = Callable[[str], dict[str, ConfigValue]]

# The "all"-domain RunArtifacts keys (contract §3.1) every adapter declares required.
_COMMON_SOLVER_KEYS: tuple[str, ...] = (
    "solver_residual_norm",
    "solver_iterations_used",
    "solver_iteration_cap",
    "refinement_grid_values",
    "limiting_case_observable",
    "symmetry_holdout_observable",
)


class _PassthroughDiscretizer(Discretizer):
    """Expose the chosen tier's solver-config knobs as a discretization handle."""

    def __init__(self, tier_config_fn: TierConfigFn) -> None:
        self._tier_config_fn = tier_config_fn

    def configure(self, spec: ExperimentSpec, tier_name: str) -> DiscretizationHandle:
        config = self._tier_config_fn(tier_name)
        degrees_of_freedom = tuple(
            float(value) for value in config.values() if isinstance(value, (int, float))
        )
        return DiscretizationHandle(
            tier_name=tier_name,
            degrees_of_freedom=degrees_of_freedom,
            metadata={"success_metric": spec.success_metric},
        )


class _NullConstraintAggregator(ConstraintAggregator):
    def assemble(self, _spec: ExperimentSpec, disc: DiscretizationHandle) -> ConstraintHandle:
        return ConstraintHandle(residuals={}, metadata={"tier_name": disc.tier_name})


class _IdentityStepOperator(UpdateStepOperator):
    def step(self, state: SolverState) -> SolverState:
        return state


class _IdentityAcceptanceController(AcceptanceController):
    def accept(self, _prev: SolverState, proposed: SolverState) -> SolverState:
        return proposed


class _NoRestartController(RestartController):
    def should_restart(self, _history: tuple[SolverState, ...]) -> bool:
        return False

    def reseed(self, history: tuple[SolverState, ...]) -> SolverState:
        if not history:
            raise SimulatorConfigInvalid("cannot reseed without solver history")
        return history[0]


class _IdentityLocalPolisher(LocalPolisher):
    def polish(self, state: SolverState) -> SolverState:
        return state


class SolverAdapter(Adapter):
    """Base for the six real adapters: dispatch a solver and map to RunArtifacts."""

    simulator_id: str
    domain: str
    entrypoint: str
    execution_mode: ExecutionMode = "in_process"
    pre_registered_metric: str
    secondary_observable: str | None = None
    time_dependent: bool = False

    def __init__(self, backend: ExecutionBackend | None = None) -> None:
        # An injected backend overrides the declared mode (used by tests to force a
        # specific backend); otherwise the mode-selected backend is constructed once.
        self._backend = select_backend(self.execution_mode, override=backend)

    # --- subclass contract --------------------------------------------------

    @abstractmethod
    def tier_config(self, tier_name: str) -> dict[str, ConfigValue]:
        """Return the §1.1 discretization knobs for a fidelity tier."""

    @abstractmethod
    def problem_config(self, spec: ExperimentSpec) -> dict[str, ConfigValue]:
        """Return the physical-problem knobs (omega, GM, R0 ...) from the spec.

        These DEFINE the experiment; they are passed to the solver and are never
        echoed as the observable.
        """

    @abstractmethod
    def domain_required_keys(self) -> tuple[str, ...]:
        """Return the domain-specific ``diagnostics.*`` keys this adapter populates."""

    # --- shared blueprint + schema -----------------------------------------

    def components(self) -> BlueprintComponents:
        return BlueprintComponents(
            discretizer=_PassthroughDiscretizer(self.tier_config),
            constraint_aggregator=_NullConstraintAggregator(),
            update_step_operator=_IdentityStepOperator(),
            acceptance_controller=_IdentityAcceptanceController(),
            restart_controller=_NoRestartController(),
            local_polisher=_IdentityLocalPolisher(),
        )

    def output_schema(self) -> AdapterOutputSchema:
        fields: list[AdapterOutputField] = [
            AdapterOutputField(
                name=f"observables.{self.pre_registered_metric}",
                dtype="float",
                units=None,
                description="Computed pre-registered observable (the shared cross-sim metric).",
            ),
            AdapterOutputField(
                name=f"observables.{self.pre_registered_metric}_reference",
                dtype="float",
                units=None,
                description="Analytic/published reference scale for the observable.",
            ),
            AdapterOutputField(
                name="residuals.solver_residual_norm",
                dtype="float",
                units=None,
                description="Convergence residual norm.",
            ),
            AdapterOutputField(
                name="diagnostics.conservation_diagnostics",
                dtype="dict[str,float]",
                units=None,
                description="Per-invariant conservation residual table.",
            ),
            AdapterOutputField(
                name="diagnostics.refinement_grid_values",
                dtype="dict[str,float]",
                units=None,
                description="Metric vs grid-scale refinement series (Richardson).",
            ),
            AdapterOutputField(
                name="diagnostics.limiting_case_observable",
                dtype="float",
                units=None,
                description="Observable in the analytic limiting case (lambda->0).",
            ),
            AdapterOutputField(
                name="diagnostics.symmetry_holdout_observable",
                dtype="float",
                units=None,
                description="Observable under the held-out symmetry transform.",
            ),
            AdapterOutputField(
                name="sandbox_paths.run_artifacts",
                dtype="path",
                units=None,
                description="Canonical RunArtifacts JSON path.",
            ),
        ]
        fields.extend(
            AdapterOutputField(
                name=f"diagnostics.{key}",
                dtype="float",
                units=None,
                description=f"Domain diagnostic {key}.",
            )
            for key in self.domain_required_keys()
        )
        return AdapterOutputSchema(
            simulator_id=self.simulator_id,
            schema_version="2.0",
            canonical_tensor_filename=CANONICAL_TENSOR_FILENAME,
            fields=tuple(fields),
        )

    # --- run ----------------------------------------------------------------

    def run(self, experiment_spec: ExperimentSpec, sandbox_dir: Path) -> RunArtifacts:
        if experiment_spec.simulator_id != self.simulator_id:
            raise AdapterContractViolation(
                f"ExperimentSpec.simulator_id={experiment_spec.simulator_id!r} does not match "
                f"adapter {self.simulator_id!r}"
            )
        if not experiment_spec.seed_set:
            raise SimulatorConfigInvalid("ExperimentSpec.seed_set must contain at least one seed")
        if not experiment_spec.fidelity_ladder:
            raise SimulatorConfigInvalid("ExperimentSpec.fidelity_ladder must be non-empty")

        seed = experiment_spec.seed_set[0]
        tier_name = experiment_spec.fidelity_ladder[0].name
        solver_config = self._solver_config(experiment_spec, tier_name)
        blueprint = SolverBlueprint(
            simulator_id=self.simulator_id,
            entrypoint=self.entrypoint,
            solver_config=solver_config,
            seed=seed,
            fidelity_tier=tier_name,
        )

        output_dir = adapter_output_dir(sandbox_dir, seed)
        try:
            raw = self._backend.run(blueprint, {}, output_dir / "backend")
        except BackendUnavailable as error:
            # A backend whose runtime is absent (container w/o Docker) -> pending.
            # Re-raised so the caller (fidelity scheduler) maps it to 'pending';
            # never a fabricated pass.
            raise BackendUnavailable(
                f"{self.simulator_id!r} tier {tier_name!r} pending: {error}"
            ) from error

        artifacts = self._to_run_artifacts(experiment_spec, raw, seed, tier_name, output_dir)
        assert_output_schema_satisfied(self.output_schema(), artifacts)
        artifacts.write_json(output_dir / RUN_ARTIFACTS_FILENAME)
        self._write_raw(output_dir, raw)
        return artifacts

    def _solver_config(
        self, experiment_spec: ExperimentSpec, tier_name: str
    ) -> dict[str, ConfigValue]:
        config = dict(self.problem_config(experiment_spec))
        config.update(self.tier_config(tier_name))
        return config

    def _to_run_artifacts(
        self,
        experiment_spec: ExperimentSpec,
        raw: RawSolverOutput,
        seed: int,
        tier_name: str,
        output_dir: Path,
    ) -> RunArtifacts:
        values = raw.values
        metric = self._float(values, self.pre_registered_metric)
        reference = self._float(values, f"{self.pre_registered_metric}_reference")

        observables: dict[str, float] = {
            self.pre_registered_metric: metric,
            f"{self.pre_registered_metric}_reference": reference,
            experiment_spec.success_metric: metric,
        }
        if self.secondary_observable is not None:
            observables[self.secondary_observable] = self._float(values, self.secondary_observable)

        residuals = {"solver_residual_norm": self._float(values, "solver_residual_norm")}
        diagnostics = self._diagnostics(values, reference)

        run_artifacts_path = output_dir / RUN_ARTIFACTS_FILENAME
        return RunArtifacts(
            observables=observables,
            residuals=residuals,
            diagnostics=diagnostics,
            sandbox_paths={
                "run_artifacts": run_artifacts_path,
                "raw_solver_output": output_dir / RAW_SOLVER_FILENAME,
            },
            seed=seed,
            fidelity_tier=tier_name,
            simulator_version=pinned_version_string(),
            container_sha=raw.version_hash,
            wall_clock_seconds=raw.wall_clock_seconds,
            cost_usd=0.0,
            parent_experiment_hash=experiment_spec.provenance_hash,
        )

    def _diagnostics(self, values: Mapping[str, object], reference: float) -> dict[str, object]:
        conservation = self._conservation_diagnostics(values)
        diagnostics: dict[str, object] = {
            "solver_iterations_used": self._int(values, "solver_iterations_used"),
            "solver_iteration_cap": self._int(values, "solver_iteration_cap"),
            "conservation_diagnostics": conservation,
            "refinement_grid_values": self._refinement(values),
            "limiting_case_observable": self._float(values, "limiting_case_observable"),
            "symmetry_holdout_observable": self._float(values, "symmetry_holdout_observable"),
        }
        # Per-invariant reference scale (relative kind per invariant; §3.1).
        for invariant in conservation:
            diagnostics[f"{invariant}_reference"] = reference
        for key in self.domain_required_keys():
            diagnostics[key] = self._float(values, key)
        return diagnostics

    @abstractmethod
    def _conservation_diagnostics(self, values: Mapping[str, object]) -> dict[str, float]:
        """Return the per-invariant conservation residual table for this domain."""

    def _refinement(self, values: Mapping[str, object]) -> dict[str, float]:
        series = values.get("refinement_grid_values")
        if not isinstance(series, Mapping) or len(series) < 2:
            raise AdapterContractViolation(
                f"{self.simulator_id!r} refinement_grid_values must have >=2 entries"
            )
        return {str(key): float(value) for key, value in series.items()}

    def _write_raw(self, output_dir: Path, raw: RawSolverOutput) -> None:
        import json

        payload = {
            "values": dict(raw.values),
            "wall_clock_seconds": raw.wall_clock_seconds,
            "version_hash": raw.version_hash,
            "backend_mode": raw.backend_mode,
        }
        destination = output_dir / RAW_SOLVER_FILENAME
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    # --- typed extraction (LOUD on a missing/ill-typed solver key) ----------

    def _float(self, values: Mapping[str, object], key: str) -> float:
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AdapterRuntimeFailure(
                f"{self.simulator_id!r} solver output {key!r} must be numeric, got {value!r}"
            )
        return float(value)

    def _int(self, values: Mapping[str, object], key: str) -> int:
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AdapterRuntimeFailure(
                f"{self.simulator_id!r} solver output {key!r} must be numeric, got {value!r}"
            )
        return int(value)


def numeric_control(
    controls: Mapping[str, str | int | float | bool], key: str, default: float
) -> float:
    """Return a baseline_config value as float, falling back to a physics default.

    The baseline_config DEFINES the experiment (omega, GM, geometry); a missing or
    non-numeric entry is replaced by the canonical default, never raised — the
    observable is always the solver's COMPUTED result, not this input.
    """
    value = controls.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


__all__ = [
    "CANONICAL_TENSOR_FILENAME",
    "ConfigValue",
    "SolverAdapter",
    "numeric_control",
]
