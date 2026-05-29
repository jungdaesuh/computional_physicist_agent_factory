"""Execution-seam smoke runtime: runs a manifest's solver via the adapter.

This is the production smoke runtime. It turns a manifest's `smoke/input.json`
into an ``ExperimentSpec``, runs the REAL registered adapter
(``factory.adapter.load(simulator_id).run(spec, sandbox)``), and projects the
adapter's ``RunArtifacts.observables`` into the JSON object the tolerance
comparison consumes. The catalog never computes physics itself — it drives the
adapter seam and judges the result against the pinned analytic reference.

The smoke input schema (``smoke/input.json``)::

    {
      "baseline_config": { "<solver knob>": <number|str|bool>, ... },
      "seed": <int>,
      "fidelity_tier": "<dry_run|mid_fidelity|oracle>",
      "kill_criteria": ["<expr>", ...]            # optional
    }

``baseline_config`` becomes ``ControlDefinition.baseline_config`` (the solver's
real knobs); the manifest's first ``computed_observables`` entry is the
pre-registered success metric the adapter must populate.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from pathlib import Path

from factory.adapter import RunArtifacts, load
from factory.artifacts import ArtifactHash, ExperimentSpec, HypothesisId, SimulatorId
from factory.artifacts.specifications import ControlDefinition, FidelityTier
from factory.catalog.api import SimulatorManifest
from factory.catalog.errors import ManifestValidationError
from factory.catalog.smoke import SmokeExecutionRequest, SmokeExecutionResult

# Deterministic zero-hash anchor for the smoke ExperimentSpec's provenance. The
# smoke spec is synthetic (never persisted to a cycle), so its provenance hash is
# a fixed sentinel rather than a content hash — the smoke verdict depends only on
# the solver output vs the analytic reference, not on this envelope.
_SMOKE_PROVENANCE_HASH = ArtifactHash("0" * 64)


@dataclass(frozen=True)
class AdapterSmokeRuntime:
    """SmokeRuntime that executes a manifest's solver through the adapter seam."""

    simulator_id: str
    manifest: SimulatorManifest
    smoke_input_path: Path
    sandbox_dir: Path
    mock_mode: bool = False

    def run_smoke(self, request: SmokeExecutionRequest) -> SmokeExecutionResult:
        """Run the registered adapter on the smoke input and return its observables."""
        del request  # image_sha/target are the manifest's own; spec is built below.
        spec = self._build_experiment_spec()
        started = datetime.datetime.now(datetime.UTC)
        adapter = load(self.simulator_id, mock_mode=self.mock_mode)
        artifacts: RunArtifacts = adapter.run(spec, self.sandbox_dir)
        elapsed = (datetime.datetime.now(datetime.UTC) - started).total_seconds()
        # The tolerance.yaml selects "$.observables.<key>", so the output document
        # mirrors the RunArtifacts observable namespace.
        return SmokeExecutionResult(
            output={"observables": dict(artifacts.observables)},
            runtime_seconds=elapsed,
        )

    def _build_experiment_spec(self) -> ExperimentSpec:
        raw = json.loads(self.smoke_input_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ManifestValidationError(
                f"Smoke input must be a JSON object: {self.smoke_input_path}"
            )
        baseline_config = raw.get("baseline_config", {})
        if not isinstance(baseline_config, dict):
            raise ManifestValidationError(
                f"Smoke input baseline_config must be an object: {self.smoke_input_path}"
            )
        success_metric = self.manifest.capabilities.computed_observables[0]
        kill_criteria = tuple(str(item) for item in raw.get("kill_criteria", ()))
        tier_name = str(raw.get("fidelity_tier", "dry_run"))
        return ExperimentSpec(
            artifact_type="ExperimentSpec",
            created_at=datetime.datetime.now(datetime.UTC),
            provenance_hash=_SMOKE_PROVENANCE_HASH,
            hypothesis_id=HypothesisId(f"smoke-{self.simulator_id}"),
            simulator_id=SimulatorId(self.simulator_id),
            control_definition=ControlDefinition(
                baseline_simulator_id=SimulatorId(self.simulator_id),
                baseline_config=baseline_config,
            ),
            fidelity_ladder=(
                FidelityTier(
                    name=tier_name,
                    kind="dry_run",
                    cost_estimate_usd=0.0,
                    expected_runtime_seconds=self.manifest.container_recipe.expected_smoke_runtime_seconds,
                    kill_threshold=None,
                ),
            ),
            seed_set=(int(raw.get("seed", 0)),),
            success_metric=success_metric,
            kill_criteria=kill_criteria,
        )


__all__ = ["AdapterSmokeRuntime"]
