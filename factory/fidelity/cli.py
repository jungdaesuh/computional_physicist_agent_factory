"""Command line interface for fidelity ladder inspection and mock traversal."""

from __future__ import annotations

import argparse
import json
import logging
import tempfile
from pathlib import Path

from factory.adapter import RunArtifacts
from factory.artifacts import ExperimentSpec, HypothesisId
from factory.fidelity.api import (
    AdapterRunFn,
    FidelityLadderScheduler,
    MockSurrogate,
    TierResult,
    mock_adapter_run,
    mock_second_simulator_resolver,
)

logger = logging.getLogger("factory.fidelity.cli")


def main(argv: list[str] | None = None) -> None:
    """Run fidelity CLI commands."""
    parser = argparse.ArgumentParser(description="Fidelity CLI")
    parser.add_argument("--mock-mode", action="store_true", help="Run in mock mode")
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run-ladder", help="Traverse a fixture ladder")
    run_parser.add_argument("--experiment-fixture", default="typical")
    run_parser.add_argument("--mock-mode", action="store_true")

    inspect_parser = subparsers.add_parser("inspect", help="Inspect a fixture ladder")
    inspect_parser.add_argument("--experiment-fixture", default="typical")

    criteria_parser = subparsers.add_parser("kill-criteria", help="Print tier kill thresholds")
    criteria_parser.add_argument("--experiment-fixture", default="typical")

    args = parser.parse_args(argv)
    if args.command is None:
        if args.mock_mode:
            logger.info("fidelity mock mode ready")
            return
        parser.print_help()
        return

    if args.command == "run-ladder":
        experiment = ExperimentSpec.from_fixture(args.experiment_fixture)
        print(json.dumps(_run_ladder(experiment), indent=2, sort_keys=True))
        return

    if args.command == "inspect":
        experiment = ExperimentSpec.from_fixture(args.experiment_fixture)
        print(json.dumps(_inspect_ladder(experiment), indent=2, sort_keys=True))
        return

    if args.command == "kill-criteria":
        experiment = ExperimentSpec.from_fixture(args.experiment_fixture)
        print(json.dumps(_kill_criteria(experiment), indent=2, sort_keys=True))


def _run_ladder(experiment: ExperimentSpec) -> dict[str, object]:
    """Drive the REAL dispatching scheduler with injected mocks (a true traversal).

    Unlike a fabricated demo, this constructs the spec-017 scheduler with a
    ``MockSurrogate`` and ``mock_adapter_run`` (fixture-backed ``RunArtifacts``) and
    walks the ladder tier-by-tier, recording each ``TierResult``'s real promote/kill
    decision, measured cost, and wall-clock. The sandbox lives in a temp dir.
    """
    hypothesis_id = HypothesisId(str(experiment.hypothesis_id))
    transitions: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="fidelity-ladder-") as sandbox:
        scheduler = FidelityLadderScheduler(
            experiment=experiment,
            surrogate=MockSurrogate("pass"),
            adapter_run_fn=_demo_adapter_run(experiment.success_metric),
            sandbox_root=Path(sandbox),
            second_simulator_resolver=mock_second_simulator_resolver,
        )
        total_cost_usd = 0.0
        while not scheduler.is_complete():
            result = scheduler.run_next_tier(hypothesis_id)
            total_cost_usd += result.cost_usd
            transitions.append(_tier_result_payload(result))
    status = "killed" if scheduler.kill_reason() is not None else "complete"
    return {
        "hypothesis_id": str(experiment.hypothesis_id),
        "status": status,
        "kill_reason": scheduler.kill_reason(),
        "total_cost_usd": total_cost_usd,
        "transitions": transitions,
    }


def _demo_adapter_run(success_metric: str) -> AdapterRunFn:
    """Adapt ``mock_adapter_run`` so its fixture observable matches the demo metric.

    The bundled fixtures key the observable as ``residual``; a real experiment names
    its own ``success_metric``. The CLI demo remaps the fixture's ``residual`` onto
    that name so the scheduler grades the tier against the experiment's metric.
    """

    def run(spec: ExperimentSpec, sandbox_dir: Path, tier_name: str) -> RunArtifacts:
        artifacts = mock_adapter_run(spec, sandbox_dir, tier_name)
        return artifacts.model_copy(
            update={
                "observables": {
                    **artifacts.observables,
                    success_metric: artifacts.observables["residual"],
                }
            }
        )

    return run


def _tier_result_payload(result: TierResult) -> dict[str, object]:
    """Serialize a ``TierResult`` for CLI JSON output (the tier is a Pydantic model)."""
    return {
        "tier_name": result.tier.name,
        "tier_kind": result.tier.kind,
        "metric_value": result.metric_value,
        "cost_usd": result.cost_usd,
        "wall_clock_seconds": result.wall_clock_seconds,
        "promoted": result.promoted,
        "escalated": result.escalated,
        "kill_reason": result.kill_reason,
        "underlying_artifact_hash": result.underlying_artifact_hash,
    }


def _inspect_ladder(experiment: ExperimentSpec) -> dict[str, object]:
    return {
        "hypothesis_id": str(experiment.hypothesis_id),
        "tiers": [tier.model_dump(mode="json") for tier in experiment.fidelity_ladder],
    }


def _kill_criteria(experiment: ExperimentSpec) -> dict[str, object]:
    return {
        "hypothesis_id": str(experiment.hypothesis_id),
        "tiers": [
            {
                "name": tier.name,
                "kind": tier.kind,
                "kill_threshold": tier.kill_threshold,
            }
            for tier in experiment.fidelity_ladder
        ],
    }


if __name__ == "__main__":
    main()
