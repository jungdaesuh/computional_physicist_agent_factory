# test_selector_typical_usage.py — Integration test showing typical usage
#
# This test acts as live documentation for the module's public API. It onboards
# two compatible simulators into a REAL catalog (smoke runs the solver via the
# reference runtime), ranks them deterministically, and drives the CLI select +
# list-compatible subcommands over the LIVE registry (not a forced mock).

from __future__ import annotations

import datetime
import json
import logging
from pathlib import Path

import yaml

from factory.artifacts import HypothesisId, HypothesisSpec
from factory.catalog import Catalog
from factory.selector.api import Selector, TelemetryStub
from factory.selector.cli import main as cli_main
from factory.selector.tests.test_api import create_and_onboard_sim

logger = logging.getLogger("factory.selector.tests")


def test_selector_typical_usage(tmp_path: Path) -> None:
    """Demonstrates typical usage of the selector module over a real catalog."""
    logger.info("Running typical usage test for selector")

    registry_path = tmp_path / "registry.sqlite"
    manifest_root = tmp_path / "manifests"
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True)
    with open(license_db / "licenses-osi.json", "w") as f:
        json.dump({"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}, f)
    with open(license_db / "redistributable-carveouts.json", "w") as f:
        json.dump({"carve_outs": []}, f)

    # A REAL (file-backed registry) catalog with the mock build runtime + the
    # reference smoke runtime — a realistic no-Docker operator setup. The CLI
    # select/list-compatible below then run genuine catalog-backed selection over
    # this same on-disk registry (not a forced fixture mock).
    from factory.catalog.build import MockContainerRuntime
    from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory

    catalog = Catalog(
        registry_path=registry_path,
        manifest_root=manifest_root,
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )

    create_and_onboard_sim(
        catalog,
        tmp_path,
        "mock_solver_a",
        ["mean_observable"],
        last_commit="2026-05-13T12:00:00Z",
        per_second_cost_usd=0.01,
    )
    create_and_onboard_sim(
        catalog,
        tmp_path,
        "mock_solver_b",
        ["mean_observable"],
        last_commit="2025-05-13T12:00:00Z",
        per_second_cost_usd=0.02,
        equivalence_map=[
            {
                "observable": "mean_observable",
                "cross_simulator_id": "mock_solver_a",
                "tolerance": 1.0e-5,
                "tolerance_kind": "relative",
            }
        ],
    )

    hyp = HypothesisSpec(
        artifact_type="HypothesisSpec",
        created_at=datetime.datetime(2026, 5, 23, 12, 0, 0, tzinfo=datetime.UTC),
        provenance_hash="871f5fe3c29162b2f6896df5bf89cd044de3497bb45ef058e17a3c6a1390dcaa",
        parent_hashes=("f4c7df3f8f37eb6b892d220d61850bd1a684d68c8224b4dc01ba49e9326b421e",),
        hypothesis_id=HypothesisId("HYP-001"),
        parent_gap_hash="f4c7df3f8f37eb6b892d220d61850bd1a684d68c8224b4dc01ba49e9326b421e",
        if_then=(
            "If we use a Richardson refinement ratio of 2, then MHD force balance error decreases."
        ),
        measurable_metric="mean_observable",
        expected_effect_size=-0.2,
        expected_effect_unit="fractional change",
        confidence_interval=(-0.3, -0.1),
        kill_criteria=("mean_observable > 1e-3",),
        pre_registered_metric="mean_observable",
        qualified_track=False,
    )
    hyp_path = tmp_path / "hypothesis.json"
    with open(hyp_path, "w") as f:
        f.write(hyp.model_dump_json(indent=2))

    weights_path = tmp_path / "weights.yaml"
    with open(weights_path, "w") as f:
        yaml.dump(
            {
                "capability_match": 0.40,
                "license_compliance": 0.10,
                "cost": 0.20,
                "cross_simulator_availability": 0.20,
                "maintenance_freshness": 0.10,
                "ambiguity_epsilon": 0.05,
                "cost_estimate_missing_penalty": 0.15,
                "over_budget_penalty": 0.30,
            },
            f,
        )

    telemetry = TelemetryStub(
        runs={("mock_solver_a", "mean_observable"): [5.0] * 10},
        min_runs=5,
    )
    selector = Selector(catalog=catalog, telemetry=telemetry, weights_path=weights_path)

    result = selector.select(hypothesis_spec=hyp)
    assert result.hypothesis_id == "HYP-001"
    assert len(result.candidates) == 2
    assert result.candidates[0].simulator_id == "mock_solver_a"
    assert result.candidates[1].simulator_id == "mock_solver_b"
    assert result.candidates[0].score > result.candidates[1].score
    assert result.cross_simulator_available is True
    assert result.ambiguous is False
    assert result.failure_mode == "ok"
    assert result.trace_path.exists()

    # CLI: select over the LIVE registry (no --mock-mode) — proves the operator
    # can run real catalog-backed selection from the CLI (forced-mock fixed).
    cli_main(
        [
            "--registry-path",
            str(registry_path),
            "--manifest-root",
            str(manifest_root),
            "--license-db",
            str(license_db),
            "--weights-path",
            str(weights_path),
            "select",
            "--hypothesis-path",
            str(hyp_path),
        ]
    )

    cli_main(["explain", "--trace-path", str(result.trace_path), "--candidate-id", "mock_solver_a"])

    cli_main(
        [
            "--registry-path",
            str(registry_path),
            "--manifest-root",
            str(manifest_root),
            "--license-db",
            str(license_db),
            "list-compatible",
            "--hypothesis-path",
            str(hyp_path),
        ]
    )
