"""Smoke-test baseline comparison for cataloged simulator images.

The smoke test proves a catalog entry's OWN solver still computes a reference
observable correctly. It runs the manifest's declared solver via the execution
seam (`SmokeRuntime`) on the manifest's smoke input, then compares the produced
observable to a pinned analytic reference under the manifest's `tolerance.yaml`.
There is NO canned pass/fail — `passed` is a function of the measured residual.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import yaml

from factory.catalog.api import ImageSha, SimulatorManifest, SmokeTestRecord
from factory.catalog.errors import ManifestValidationError, SmokeTestFailed

JsonScalar = str | int | float | bool | None
# A smoke output is a JSON object that may nest (e.g. {"observables": {...}}); the
# value type is therefore the general JSON value, not just a scalar.
JsonValue = JsonScalar | Mapping[str, "JsonValue"] | list["JsonValue"]
JsonObject = Mapping[str, JsonValue]
ToleranceKind = Literal["relative", "absolute"]


@dataclass(frozen=True)
class SmokeExecutionRequest:
    """Input passed to a runtime capable of executing one smoke target."""

    image_sha: ImageSha
    smoke_test_target: str


@dataclass(frozen=True)
class SmokeExecutionResult:
    """Raw smoke-test output returned by the runtime."""

    output: JsonObject
    runtime_seconds: float


@dataclass(frozen=True)
class SmokeBaseline:
    """Reference-output contract for one smoke-test comparison."""

    reference_path: Path
    residual_tolerance: float


class SmokeRuntime(Protocol):
    """Explicit interface for executing a smoke target in a built image."""

    def run_smoke(self, request: SmokeExecutionRequest) -> SmokeExecutionResult:
        """Execute the smoke target and return parsed output."""
        ...


class StaticSmokeRuntime:
    """Deterministic smoke runtime for tests."""

    def __init__(self, output: JsonObject, runtime_seconds: float = 0.5) -> None:
        self.output = output
        self.runtime_seconds = runtime_seconds

    def run_smoke(self, request: SmokeExecutionRequest) -> SmokeExecutionResult:
        del request
        return SmokeExecutionResult(output=self.output, runtime_seconds=self.runtime_seconds)


def run_smoke_against_baseline(
    runtime: SmokeRuntime,
    image_sha: ImageSha,
    smoke_test_target: str,
    baseline: SmokeBaseline,
    actual_output_path: Path,
    diff_path: Path,
) -> SmokeTestRecord:
    """Run a smoke test and compare numeric output against the reference JSON."""

    execution = runtime.run_smoke(
        SmokeExecutionRequest(image_sha=image_sha, smoke_test_target=smoke_test_target)
    )
    reference_output = _read_json_object(baseline.reference_path)
    comparison = compare_smoke_outputs(
        reference=reference_output,
        actual=execution.output,
        residual_tolerance=baseline.residual_tolerance,
    )

    actual_output_path.parent.mkdir(parents=True, exist_ok=True)
    actual_output_path.write_text(
        json.dumps(dict(execution.output), indent=2, sort_keys=True),
        encoding="utf-8",
    )

    written_diff_path: str | None = None
    if not comparison.passed:
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff_path.write_text(
            json.dumps(comparison.differences, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        written_diff_path = str(diff_path)

    return SmokeTestRecord(
        ran_at=datetime.datetime.now(datetime.UTC),
        image_sha=image_sha,
        reference_path=str(baseline.reference_path),
        actual_output_path=str(actual_output_path),
        diff_path=written_diff_path,
        max_field_residual=comparison.max_residual,
        passed=comparison.passed,
        runtime_seconds=execution.runtime_seconds,
    )


@dataclass(frozen=True)
class SmokeComparison:
    """Baseline diff summary for one smoke-test run."""

    passed: bool
    max_residual: float
    differences: dict[str, float | str]


def compare_smoke_outputs(
    reference: JsonObject,
    actual: JsonObject,
    residual_tolerance: float,
) -> SmokeComparison:
    """Compare scalar JSON outputs and fail on missing keys or numeric drift."""

    differences: dict[str, float | str] = {}
    max_residual = 0.0
    for key, reference_value in reference.items():
        if key not in actual:
            differences[key] = "missing"
            continue
        actual_value = actual[key]
        if isinstance(reference_value, (int, float)) and isinstance(actual_value, (int, float)):
            residual = abs(float(actual_value) - float(reference_value))
            max_residual = max(max_residual, residual)
            if residual > residual_tolerance:
                differences[key] = residual
        elif actual_value != reference_value:
            differences[key] = "mismatch"

    extra_keys = sorted(key for key in actual if key not in reference)
    for key in extra_keys:
        differences[key] = "extra"

    return SmokeComparison(
        passed=not differences,
        max_residual=max_residual,
        differences=differences,
    )


# --------------------------------------------------------------------------
# Tolerance-aware smoke comparison (spec-004 §4.4 / §5.4) — drives onboard().
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SmokeToleranceField:
    """One per-field tolerance rule from a manifest's smoke/tolerance.yaml.

    `path` is a JSONPath-lite selector ("$.observables.<key>"); `kind` chooses
    the residual formula; `tolerance` is the threshold that field must satisfy.
    """

    path: str
    kind: ToleranceKind
    tolerance: float


@dataclass(frozen=True)
class SmokeTolerance:
    """Loaded smoke/tolerance.yaml: per-field rules + global guards."""

    fields: tuple[SmokeToleranceField, ...]
    max_field_residual: float
    allow_extra_fields: bool
    allow_missing_fields: bool


def load_smoke_tolerance(path: Path) -> SmokeTolerance:
    """Parse a manifest's smoke/tolerance.yaml into a typed SmokeTolerance."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ManifestValidationError(f"tolerance.yaml must be a YAML object: {path}")
    fields_raw = raw.get("fields")
    if not isinstance(fields_raw, list) or not fields_raw:
        raise ManifestValidationError(f"tolerance.yaml requires a non-empty 'fields' list: {path}")
    fields: list[SmokeToleranceField] = []
    for entry in fields_raw:
        kind = entry["kind"]
        if kind not in ("relative", "absolute"):
            raise ManifestValidationError(
                f"tolerance.yaml field kind must be relative|absolute, got {kind!r}: {path}"
            )
        fields.append(
            SmokeToleranceField(
                path=str(entry["path"]),
                kind=kind,
                tolerance=float(entry["tolerance"]),
            )
        )
    global_section = raw.get("global", {})
    return SmokeTolerance(
        fields=tuple(fields),
        max_field_residual=float(global_section.get("max_field_residual", float("inf"))),
        allow_extra_fields=bool(global_section.get("allow_extra_fields", False)),
        allow_missing_fields=bool(global_section.get("allow_missing_fields", False)),
    )


def compare_against_tolerance(
    reference: Mapping[str, object],
    actual: Mapping[str, object],
    tolerance: SmokeTolerance,
) -> SmokeComparison:
    """Compare actual smoke output to a reference under per-field tolerance rules.

    Each tolerance field projects a `$.observables.<key>`-style path against both
    documents and computes a relative or absolute residual. A field exceeding its
    own tolerance, the global max-field-residual guard, or a missing required
    field all fail the comparison. `passed` is purely a function of the measured
    residuals — never a constant.
    """
    differences: dict[str, float | str] = {}
    max_residual = 0.0
    for field in tolerance.fields:
        reference_value = _project_path(reference, field.path)
        actual_value = _project_path(actual, field.path)
        if actual_value is None:
            if not tolerance.allow_missing_fields:
                differences[field.path] = "missing"
            continue
        if reference_value is None:
            if not tolerance.allow_extra_fields:
                differences[field.path] = "no_reference"
            continue
        if not isinstance(reference_value, (int, float)) or not isinstance(
            actual_value, (int, float)
        ):
            if actual_value != reference_value:
                differences[field.path] = "mismatch"
            continue
        residual = _residual(
            float(actual_value), float(reference_value), field.kind
        )
        max_residual = max(max_residual, residual)
        if residual > field.tolerance:
            differences[field.path] = residual

    if max_residual > tolerance.max_field_residual:
        differences["$.global.max_field_residual"] = max_residual

    return SmokeComparison(
        passed=not differences,
        max_residual=max_residual,
        differences=differences,
    )


def _residual(actual: float, reference: float, kind: ToleranceKind) -> float:
    if kind == "relative":
        return abs(actual - reference) / max(abs(reference), 1e-12)
    return abs(actual - reference)


def _project_path(document: Mapping[str, object], path: str) -> object:
    """Resolve a JSONPath-lite selector ("$.a.b.c") against a nested mapping."""
    if not path.startswith("$."):
        raise ManifestValidationError(f"tolerance path must start with '$.': {path!r}")
    node: object = document
    for segment in path[2:].split("."):
        if not isinstance(node, Mapping) or segment not in node:
            return None
        node = node[segment]
    return node


def run_manifest_smoke(
    *,
    manifest: SimulatorManifest,
    image_sha: ImageSha,
    reference_output_path: Path,
    tolerance_path: Path,
    actual_output_path: Path,
    diff_path: Path,
    runtime: SmokeRuntime,
    raise_on_failure: bool,
) -> SmokeTestRecord:
    """Run one manifest's smoke target and compare to its analytic reference.

    Executes the manifest's solver via `runtime` (the execution seam), loads the
    pinned reference + tolerance.yaml, and records the measured residual. With
    `raise_on_failure=True` (onboarding) a divergence raises SmokeTestFailed; with
    False (reverification) the caller quarantines instead.
    """
    execution = runtime.run_smoke(
        SmokeExecutionRequest(
            image_sha=image_sha,
            smoke_test_target=manifest.container_recipe.smoke_test_target,
        )
    )
    reference = _read_nested_json_object(reference_output_path)
    tolerance = load_smoke_tolerance(tolerance_path)
    comparison = compare_against_tolerance(
        reference=reference,
        actual=dict(execution.output),
        tolerance=tolerance,
    )

    actual_output_path.parent.mkdir(parents=True, exist_ok=True)
    actual_output_path.write_text(
        json.dumps(dict(execution.output), indent=2, sort_keys=True),
        encoding="utf-8",
    )
    written_diff_path: str | None = None
    if not comparison.passed:
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff_path.write_text(
            json.dumps(comparison.differences, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        written_diff_path = str(diff_path)

    record = SmokeTestRecord(
        ran_at=datetime.datetime.now(datetime.UTC),
        image_sha=image_sha,
        reference_path=str(reference_output_path),
        actual_output_path=str(actual_output_path),
        diff_path=written_diff_path,
        max_field_residual=comparison.max_residual,
        passed=comparison.passed,
        runtime_seconds=execution.runtime_seconds,
    )
    if not record.passed and raise_on_failure:
        raise SmokeTestFailed(
            f"Smoke test failed for {manifest.simulator_id}: "
            f"max_field_residual={comparison.max_residual:.3e}, "
            f"differences={comparison.differences}"
        )
    return record


def _read_nested_json_object(path: Path) -> dict[str, object]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ManifestValidationError(f"Smoke reference must be a JSON object: {path}")
    return raw


def _read_json_object(path: Path) -> JsonObject:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Smoke baseline must be a JSON object: {path}")
    output: dict[str, JsonScalar] = {}
    for key, value in raw.items():
        if isinstance(key, str) and _is_json_scalar(value):
            output[key] = value
        else:
            raise ValueError(f"Smoke baseline contains non-scalar field: {key}")
    return output


def _is_json_scalar(value: object) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))
