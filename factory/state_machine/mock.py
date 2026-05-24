# mock.py — Scripted gate dispatchers for mock-mode cycles (spec §3, §5.2).
#
# A mock dispatcher is a first-class implementation of the dispatch seam
# (GateDispatcher in types.py): given a GateContext it returns a GateResult whose
# outcome is read from a YAML script (fixtures/mock_outcomes.yaml) and, when the
# gate's config names an output_artifact, persists a minimal-but-valid instance of
# that artifact so the next gate's required-artifact check is satisfied. This lets
# StateMachine(mock_mode=True) walk a complete G0->G6 cycle with NO live calls.
#
# The fixture is scenario-keyed: a "scenario" is one full per-gate outcome script.
# The default scenario drives the happy path to terminate_published_external; other
# scenarios exercise QUALIFIED (G2), OOD_ESCALATION (G3), and INCONCLUSIVE (G4) so
# metadata propagation and recovery routing are testable. mock.py imports only
# value types (types.py) and artifacts — never api.py — so there is no import
# cycle; api.py imports build_mock_dispatchers from here.

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from factory.artifacts import (
    ArtifactHash,
    ControlDefinition,
    CouncilId,
    CouncilVerdict,
    ExperimentSpec,
    FidelityTier,
    GapCandidate,
    HypothesisId,
    HypothesisSpec,
    RunReport,
    SimulatorId,
    SurrogateProbeResult,
    UncertaintyBlock,
    ValidationResult,
    _ArtifactBase,
    load_artifact_verified,
    write_artifact_atomic,
)
from factory.state_machine.types import (
    Gate,
    GateContext,
    GateDispatcher,
    GateMetadataValue,
    GateOutcome,
    GateResult,
    gap_hypothesis_fingerprint,
)

logger = logging.getLogger("factory.state_machine.mock")

_FIXTURE_PATH: Path = Path(__file__).resolve().parent / "fixtures" / "mock_outcomes.yaml"

# A pre-registered, OOD-clean placeholder for mock surrogate/validation blocks.
_MOCK_SIMULATOR: SimulatorId = SimulatorId("sim_mock")


@dataclass(frozen=True, slots=True)
class _ScriptedGate:
    """One gate's scripted result within a scenario.

    Attributes:
        outcome: The GateOutcome string the gate emits (e.g. "pass", "qualified").
        notes: Human-readable note recorded on the GateResult.
        metadata: Cross-gate flags the gate sets (e.g. {"qualified_track": true}).
    """

    outcome: str
    notes: str
    metadata: dict[str, GateMetadataValue]


def build_mock_dispatchers(
    fixture_path: Path | None = None,
    scenario: str | None = None,
) -> dict[Gate, GateDispatcher]:
    """Build the full set of mock gate dispatchers for one scenario (spec §5.2).

    Args:
        fixture_path: Path to mock_outcomes.yaml; defaults to the packaged fixture.
        scenario: Named scenario to run; defaults to the fixture's
            ``default_scenario`` (the happy path to terminate_published_external).

    Returns:
        A ``{Gate: GateDispatcher}`` mapping covering every orchestrated gate. Each
        dispatcher persists the gate's configured output artifact (if any) and
        returns the scripted GateResult.

    Raises:
        FileNotFoundError: the fixture is missing.
        KeyError: the requested scenario or a gate's script is absent.
    """
    path = fixture_path if fixture_path is not None else _FIXTURE_PATH
    logger.info("build_mock_dispatchers(path=%s, scenario=%s)", path, scenario)
    script = _load_scenario(path, scenario)
    return {gate: _MockDispatcher(gate, script[gate]) for gate in script}


def _load_scenario(path: Path, scenario: str | None) -> dict[Gate, _ScriptedGate]:
    """Parse one scenario from the fixture into a per-gate script map."""
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} must be a mapping")
    scenarios = parsed.get("scenarios")
    if not isinstance(scenarios, dict):
        raise ValueError(f"{path} must define a 'scenarios' mapping")

    name = scenario if scenario is not None else str(parsed.get("default_scenario"))
    gate_outcomes = scenarios.get(name)
    if not isinstance(gate_outcomes, dict):
        raise KeyError(f"scenario {name!r} not found in {path}")

    script: dict[Gate, _ScriptedGate] = {}
    for gate_key, raw in gate_outcomes.items():
        gate = Gate(str(gate_key))
        if not isinstance(raw, dict):
            raise ValueError(f"scenario {name}: gate {gate_key} must be a mapping")
        metadata_raw = raw.get("metadata") or {}
        if not isinstance(metadata_raw, dict):
            raise ValueError(f"scenario {name}: gate {gate_key} metadata must be a mapping")
        script[gate] = _ScriptedGate(
            outcome=str(raw["outcome"]),
            notes=str(raw.get("notes", f"mock {gate.value} {raw['outcome']}")),
            metadata={str(k): _as_scalar(v) for k, v in metadata_raw.items()},
        )
    return script


class _MockDispatcher:
    """A single gate's mock dispatcher (a GateDispatcher implementation).

    Holds the gate it serves and that gate's scripted result; on call it persists
    the gate's configured output artifact (so downstream gates find their inputs)
    and returns the GateResult. ``next_step`` is set to the TERMINATE sentinel
    because the orchestrator resolves the real successor from the route table.
    """

    def __init__(self, gate: Gate, scripted: _ScriptedGate) -> None:
        self._gate = gate
        self._scripted = scripted

    def __call__(self, context: GateContext) -> GateResult:
        logger.info("mock dispatch %s -> %s", self._gate.value, self._scripted.outcome)
        outcome = GateOutcome(self._scripted.outcome)
        output_hash = self._persist_output_artifact(context)
        return GateResult(
            gate=self._gate,
            outcome=outcome,
            output_artifact_hash=output_hash,
            duration_s=0.0,
            cost_usd=0.0,
            notes=self._scripted.notes,
            metadata=dict(self._scripted.metadata),
            next_step=Gate.TERMINATE,
        )

    def _persist_output_artifact(self, context: GateContext) -> ArtifactHash | None:
        """Build + persist the gate's configured output artifact, return its hash."""
        output_type = context.config.output_artifact
        if output_type is None:
            return None
        gap = _load_gap(context)
        hypothesis_id = gap_hypothesis_fingerprint(gap)
        artifact = _build_output_artifact(output_type, hypothesis_id, gap.provenance_hash)
        return ArtifactHash(write_artifact_atomic(context.run_dir / "artifacts", artifact))


def _load_gap(context: GateContext) -> GapCandidate:
    """Load the cycle's seed GapCandidate from the verified artifact store."""
    gap_hash = context.inputs.get("GapCandidate")
    if gap_hash is None:
        raise KeyError("mock dispatch: GapCandidate hash absent from inputs")
    path = context.run_dir / "artifacts" / f"{gap_hash}.json"
    return load_artifact_verified(path, GapCandidate)


# Artifact-type name -> builder. Each builder returns a minimal-but-valid artifact
# with its provenance_hash already computed, ready for write_artifact_atomic. Mock
# values are deliberately benign (OOD-clean, well inside tolerance) so the happy
# path passes; recovery scenarios drive failure via the SCRIPTED OUTCOME, not via
# fabricated failing artifacts.
def _build_output_artifact(
    output_type: str, hypothesis_id: HypothesisId, gap_hash: ArtifactHash
) -> _ArtifactBase:
    """Construct one mock output artifact of the named type (spec §5.2 mock path)."""
    builder = _ARTIFACT_BUILDERS.get(output_type)
    if builder is None:
        raise KeyError(f"mock: no builder for output artifact type {output_type!r}")
    return builder(hypothesis_id, gap_hash)


def _hypothesis_spec(hypothesis_id: HypothesisId, gap_hash: ArtifactHash) -> HypothesisSpec:
    artifact = HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap_hash,),
        hypothesis_id=hypothesis_id,
        parent_gap_hash=gap_hash,
        if_then="If the mock condition holds then the mock metric improves.",
        measurable_metric="mock_metric",
        expected_effect_size=1.0,
        expected_effect_unit="dimensionless",
        confidence_interval=(0.5, 1.5),
        kill_criteria=("mock_metric regresses below baseline",),
        pre_registered_metric="mock_metric",
    )
    return _finalize(artifact)


def _experiment_spec(hypothesis_id: HypothesisId, gap_hash: ArtifactHash) -> ExperimentSpec:
    artifact = ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap_hash,),
        hypothesis_id=hypothesis_id,
        simulator_id=_MOCK_SIMULATOR,
        control_definition=ControlDefinition(
            baseline_simulator_id=_MOCK_SIMULATOR,
            baseline_config={"scale": 1.0},
        ),
        fidelity_ladder=(
            FidelityTier(
                name="oracle",
                kind="oracle",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=None,
            ),
        ),
        seed_set=(0,),
        success_metric="mock_metric",
        kill_criteria=("mock_metric regresses below baseline",),
    )
    return _finalize(artifact)


def _surrogate_probe_result(
    hypothesis_id: HypothesisId, gap_hash: ArtifactHash
) -> SurrogateProbeResult:
    artifact = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=_ZERO_HASH,
        predicted_value=1.0,
        uncertainty=_mock_uncertainty(),
        ood_flag=False,
        ood_distance_percentile=0.1,
        pass_vs_baseline="pass",
        surrogate_model_id="mock-knn",
        feature_vector_hash=_ZERO_HASH,
    )
    return _finalize(artifact)


def _validation_result(hypothesis_id: HypothesisId, gap_hash: ArtifactHash) -> ValidationResult:
    artifact = ValidationResult(
        artifact_type="ValidationResult",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=_ZERO_HASH,
        per_check_outcomes=(),
        residuals={"mock_metric": 0.0},
        tolerances={"mock_metric": 1e-3},
        cross_simulator_comparison=None,
        reweighted_for_missing_cross_sim=True,
        overall_verdict="pass",
        input_hashes_used=(),
    )
    return _finalize(artifact)


def _run_report(hypothesis_id: HypothesisId, gap_hash: ArtifactHash) -> RunReport:
    artifact = RunReport(
        artifact_type="RunReport",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(gap_hash,),
        hypothesis_id=hypothesis_id,
        title="Mock run report",
        abstract="A mock-mode run report produced for the typical-usage cycle.",
        latex_source="\\section{Mock}",
        figure_paths=(),
        bibtex="",
        embedded_council_verdict_hashes=(),
        g6_approved=False,
        g6_approver=None,
        g6_approved_at=None,
    )
    return _finalize(artifact)


def _council_verdict(hypothesis_id: HypothesisId, gap_hash: ArtifactHash) -> CouncilVerdict:
    artifact = CouncilVerdict(
        artifact_type="CouncilVerdict",
        created_at=datetime.now(UTC),
        parent_hashes=(gap_hash,),
        provenance_hash=_ZERO_HASH,
        council_id=CouncilId.C1_WORTHINESS,
        question=f"Mock worthiness for {hypothesis_id}?",
        model_lineup=("mock-model",),
        persona_assignment={},
        chairman_model="mock-model",
        majority_view="Mock approve.",
        preserved_dissents=(),
        chairman_decision="approve",
        total_cost_usd=0.0,
        wall_clock_seconds=0.0,
        session_id="mock-session",
    )
    return _finalize(artifact)


def _mock_uncertainty() -> UncertaintyBlock:
    """A benign, well-formed uncertainty block for mock numeric artifacts."""
    return UncertaintyBlock(
        metric_name="mock_metric",
        point_estimate=1.0,
        ci_lower=0.9,
        ci_upper=1.1,
        ci_method="t_interval",
        n_seeds=5,
    )


_ZERO_HASH: str = "0" * 64

# Builder dispatch keyed by the output_artifact type name from each gate's config.
_ArtifactBuilder = Callable[[HypothesisId, ArtifactHash], _ArtifactBase]
_ARTIFACT_BUILDERS: dict[str, _ArtifactBuilder] = {
    "HypothesisSpec": _hypothesis_spec,
    "ExperimentSpec": _experiment_spec,
    "SurrogateProbeResult": _surrogate_probe_result,
    "ValidationResult": _validation_result,
    "RunReport": _run_report,
    "CouncilVerdict": _council_verdict,
}


def _finalize[T: _ArtifactBase](artifact: T) -> T:
    """Stamp an artifact's content hash into provenance_hash (the build pattern)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _as_scalar(value: object) -> GateMetadataValue:
    """Coerce a YAML-loaded metadata value to a JSON scalar (loud on others)."""
    if isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError(f"mock metadata value must be a scalar, got {type(value).__name__}")
