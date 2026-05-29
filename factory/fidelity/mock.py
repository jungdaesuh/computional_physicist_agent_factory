"""Deterministic mocks for unit-testing the fidelity ladder without live substrate.

``MockSurrogate`` is the architectural stand-in for the spec-010 surrogate seam: it
returns a configurable ``SurrogateProbeResult`` whose ``pass_vs_baseline`` is fixed at
construction, so a test can drive the SURROGATE tier down each of the pass / fail /
escalate branches. ``mock_adapter_run`` is the stand-in for ``Adapter.run``: it reads a
real fixture ``RunArtifacts`` blob keyed by tier name, so adapter-backed tiers exercise
the real promote/kill grading against real (fixture) observables rather than fabricated
metrics. Both are deterministic given their inputs.
"""

from __future__ import annotations

import datetime
import logging
from datetime import UTC
from pathlib import Path
from typing import Literal

from factory.adapter import RunArtifacts
from factory.artifacts import (
    ExperimentSpec,
    SurrogateProbeResult,
    UncertaintyBlock,
)

logger = logging.getLogger("factory.fidelity.mock")

_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "mock_adapter_outputs"
_ZERO_HASH = "0" * 64


class MockSurrogate:
    """A surrogate-probe seam stand-in returning a fixed ``pass_vs_baseline``.

    The verdict (``pass`` / ``fail`` / ``escalate``) and the predicted value are set
    at construction; ``predict`` echoes them in a self-consistent
    ``SurrogateProbeResult`` (its ``provenance_hash`` is recomputed so the artifact
    verifies). Deterministic: identical construction args yield identical results.
    """

    def __init__(
        self,
        pass_vs_baseline: Literal["pass", "fail", "escalate"] = "pass",
        predicted_value: float = 0.3,
    ) -> None:
        self._pass_vs_baseline: Literal["pass", "fail", "escalate"] = pass_vs_baseline
        self._predicted_value = predicted_value

    def predict(
        self,
        *,
        observable: str,
        candidate: ExperimentSpec,
        baseline_value: float,
    ) -> SurrogateProbeResult:
        """Return the configured probe verdict for ``candidate`` on ``observable``."""
        result = SurrogateProbeResult(
            artifact_type="SurrogateProbeResult",
            created_at=datetime.datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(candidate.provenance_hash,),
            hypothesis_id=candidate.hypothesis_id,
            experiment_spec_hash=candidate.provenance_hash,
            predicted_value=self._predicted_value,
            uncertainty=UncertaintyBlock(
                metric_name=observable,
                point_estimate=self._predicted_value,
                ci_lower=self._predicted_value - 0.05,
                ci_upper=self._predicted_value + 0.05,
                ci_method="t_interval",
                n_seeds=len(candidate.seed_set) or 1,
            ),
            ood_flag=self._pass_vs_baseline == "escalate",
            ood_distance_percentile=100.0 if self._pass_vs_baseline == "escalate" else 10.0,
            pass_vs_baseline=self._pass_vs_baseline,
            surrogate_model_id="mock-surrogate",
            feature_vector_hash=_ZERO_HASH,
            baseline_value=baseline_value,
        )
        return result.model_copy(update={"provenance_hash": result.compute_hash()})


def mock_adapter_run(
    experiment_spec: ExperimentSpec,
    sandbox_dir: Path,
    tier_name: str = "dry_run",
) -> RunArtifacts:
    """Return fixture ``RunArtifacts`` for ``tier_name`` (the ``adapter_run_fn`` seam).

    Loads ``fixtures/mock_adapter_outputs/<tier_name>.json`` and parses it into a
    ``RunArtifacts``. The blob is keyed by the tier name so a dry_run, mid_fidelity,
    oracle, or cross_simulator tier each get a distinct (real-shaped) payload. The
    ``sandbox_dir`` is recorded on ``sandbox_paths`` so callers can trace where the
    run would have written.
    """
    fixture_path = _FIXTURE_ROOT / f"{tier_name}.json"
    if not fixture_path.exists():
        fixture_path = _FIXTURE_ROOT / "dry_run.json"
    artifacts = RunArtifacts.model_validate_json(fixture_path.read_text(encoding="utf-8"))
    return artifacts.model_copy(
        update={
            "fidelity_tier": tier_name,
            "parent_experiment_hash": experiment_spec.provenance_hash,
            "sandbox_paths": {
                **artifacts.sandbox_paths,
                "run_artifacts": sandbox_dir / "run_artifacts.json",
            },
        }
    )


def mock_second_simulator_resolver(_experiment: ExperimentSpec) -> str:
    """A cross-simulator resolver stand-in returning a fixed sibling id."""
    return "sim_b"


__all__ = ["MockSurrogate", "mock_adapter_run", "mock_second_simulator_resolver"]
