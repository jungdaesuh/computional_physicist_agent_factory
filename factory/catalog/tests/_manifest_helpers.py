"""Shared builders for catalog test manifest trees.

`make_valid_manifest_dict` returns a schema-valid manifest dict WITHOUT a hash
(onboarding now refuses headerless manifests); `write_manifest_tree` writes the
full on-disk tree a real `onboard()` needs — Dockerfile (with a matching
install_steps_hash), smoke input/reference/tolerance fixtures, and the computed
manifest_hash. The default observable is `mean_observable`, smoke-checked against
a test-controlled value so the real smoke seam runs without physics.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from factory.catalog.api import SimulatorManifest, compute_manifest_hash
from factory.catalog.build import compute_run_hash_from_text

# Smoke fixtures use this reference observable value end-to-end. The smoke input
# carries the same number under baseline_config.observable_value, so the echo
# reference solver reproduces it and the comparison passes (a real data flow).
_DEFAULT_OBSERVABLE_VALUE = 1.0
_DEFAULT_DOCKERFILE = "FROM debian@sha256:" + "a" * 64 + "\nRUN echo build\n"


def make_valid_manifest_dict(simulator_id: str) -> dict[str, Any]:
    """A schema-valid in-process manifest dict (manifest_hash filled by writer)."""
    return {
        "schema_version": "1.0",
        "simulator_id": simulator_id,
        "display_name": f"Mock Solver {simulator_id}",
        "domain": "stellarator-mhd",
        "license": "MIT",
        "license_notice_path": "LICENSE",
        "capabilities": {
            "computed_observables": ["mean_observable"],
            "supported_regimes": ["vacuum"],
            "explicit_limits": [],
            "fidelity_levels": ["dry_run", "oracle"],
        },
        "io_schema": {
            "input_format": "json",
            "input_schema_path": "schemas/input.schema.json",
            "output_format": "json",
            "output_schema_path": "schemas/output.schema.json",
        },
        "container_recipe": {
            "dockerfile_path": "Dockerfile",
            "base_image": "docker.io/library/debian",
            "base_image_sha": "sha256:" + "4" * 64,
            "install_steps_hash": compute_run_hash_from_text(_DEFAULT_DOCKERFILE),
            "smoke_test_target": "/opt/sim/smoke/run.py",
            "expected_smoke_runtime_seconds": 1.0,
            "hermetic": True,
        },
        "execution_mode": "in_process",
        "in_process_recipe": {
            "entrypoint": "factory.adapter.solvers.mock:solve",
            "pinned_packages": [["numpy", "2.4.6"]],
        },
        "dependency_graph": {
            "mpi_flavor": "none",
            "blas_variant": "none",
            "compiler": "gcc-13.2",
            "os_family": "debian",
            "nodes": [
                {
                    "name": "base-dependency",
                    "version": "1.0.0",
                    "license": "MIT",
                    "license_text": "Verbatim MIT license text goes here.",
                    "source_url": "https://github.com/example/dep",
                    "is_data_file": False,
                    "redistributable_in_container": True,
                }
            ],
            "edges": [],
        },
        "maintenance_signal": {
            "upstream_repo_url": "https://github.com/example/repo",
            "last_commit_date": "2026-05-23T12:00:00Z",
            "latest_stable_tag": "v1.0.0",
            "last_observed_at": "2026-05-23T12:00:00Z",
        },
        "known_pathologies": [],
        "cross_simulator_equivalence_map": [
            {
                "observable": "mean_observable",
                "cross_simulator_id": "solver-b",
                "tolerance": 1.0e-5,
                "tolerance_kind": "relative",
            }
        ],
    }


def finalize_manifest_hash(manifest_dict: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the dict with a correct manifest_hash filled in."""
    staged = {**manifest_dict, "manifest_hash": "temp"}
    model = SimulatorManifest(**staged)
    staged["manifest_hash"] = compute_manifest_hash(model)
    return staged


def write_manifest_tree(
    manifest_dir: Path,
    manifest_dict: dict[str, Any],
    *,
    dockerfile_text: str = _DEFAULT_DOCKERFILE,
    observable_value: float = _DEFAULT_OBSERVABLE_VALUE,
    reference_value: float | None = None,
    tolerance: float = 1.0e-9,
    tolerance_kind: str = "absolute",
) -> Path:
    """Write a full onboardable manifest tree and return the manifest.yaml path.

    `observable_value` is fed to the echo reference solver; `reference_value`
    (defaults to observable_value -> passing smoke) is written to the reference,
    so passing a different reference produces a real smoke FAILURE.
    """
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (manifest_dir / "smoke").mkdir(parents=True, exist_ok=True)
    (manifest_dir / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    (manifest_dir / "LICENSE").write_text("Verbatim MIT license text.", encoding="utf-8")
    (manifest_dir / "schemas" / "input.schema.json").write_text("{}", encoding="utf-8")
    (manifest_dir / "schemas" / "output.schema.json").write_text("{}", encoding="utf-8")

    observables = manifest_dict["capabilities"]["computed_observables"]
    observable_name = observables[0] if observables else "mean_observable"
    reference = observable_value if reference_value is None else reference_value
    (manifest_dir / "smoke" / "input.json").write_text(
        json.dumps(
            {
                "baseline_config": {
                    "observable_value": observable_value,
                    "metric_value": observable_value,
                },
                "seed": 0,
                "fidelity_tier": "dry_run",
            }
        ),
        encoding="utf-8",
    )
    (manifest_dir / "smoke" / "reference_output.json").write_text(
        json.dumps({"observables": {observable_name: reference}}),
        encoding="utf-8",
    )
    (manifest_dir / "smoke" / "tolerance.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "fields": [
                    {
                        "path": f"$.observables.{observable_name}",
                        "kind": tolerance_kind,
                        "tolerance": tolerance,
                    }
                ],
                "global": {
                    "max_field_residual": 1.0e-3,
                    "allow_extra_fields": True,
                    "allow_missing_fields": False,
                },
            }
        ),
        encoding="utf-8",
    )

    finalized = finalize_manifest_hash(manifest_dict)
    manifest_path = manifest_dir / "manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(finalized, sort_keys=True), encoding="utf-8")
    return manifest_path


__all__ = [
    "finalize_manifest_hash",
    "make_valid_manifest_dict",
    "write_manifest_tree",
]
