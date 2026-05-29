# candidates.py — adapter-driven candidate generation (spec 008 §5.4, G-01).
#
# This is the core retarget: the loop generates CANDIDATE BOUNDARIES that drive
# the spec-006 adapter for the selected simulator_id, NOT a generic harness.py.
#
# Two-stage, two-trust-level pipeline (the security split the brief mandates):
#
#   STAGE 1 (UNTRUSTED, sandboxed): the agent's run_python code runs in the
#     hardened genver sandbox under the UNCHANGED LLM-codegen allowlist
#     (config/sandbox_imports.yaml). The sandbox injects a trusted helper
#     ``propose_candidate(boundary: dict)`` that writes the proposed control-knob
#     dict to ``staging/_proposed/proposed_<n>.json`` (a write inside the sandbox
#     tree, allowed by the FS shim). The LLM proposes control knobs; it does NOT
#     run the simulator (the simulator's solvers are first-party + trusted and
#     must not be reachable from the widened-import untrusted child).
#
#   STAGE 2 (TRUSTED, in-parent): for each proposed boundary, the parent runs the
#     REAL adapter/simulator via ``factory.adapter.load(simulator_id).run(
#     experiment_spec_with_candidate_controls, sandbox/parents/<n>)`` — the
#     spec-006 abstract interface, the trusted-solver execution backend from W2.
#     The adapter produces RunArtifacts (the COMPUTED observable). The staged
#     ``candidate_<n>.json`` is the canonicalized control-knob dict plus the real
#     observable/residual the simulator produced — that is what promote_atomic
#     enqueues and what downstream G3/G4 grade.
#
# An adapter failure on one candidate drops THAT candidate (recorded ok=False)
# without crashing the loop; an unavailable backend (container w/o Docker)
# propagates as an adapter-failure terminal (never a fabricated pass).

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.adapter.errors import AdapterError
from factory.adapter.execution.backend import BackendUnavailable
from factory.adapter.types import RunArtifacts
from factory.artifacts import ControlDefinition, ExperimentSpec
from factory.genver.canonicalize import (
    CanonicalCandidate,
    canonicalize_candidate,
    sanitize_candidate,
)
from factory.genver.errors import CandidateValidationError, ToolError
from factory.genver.sandbox import run_in_sandbox
from factory.genver.types import SandboxLimits, SandboxResult

logger = logging.getLogger("factory.genver.candidates")

_PROPOSED_RELDIR = "_proposed"
_PROPOSED_GLOB = "proposed_*.json"

# The trusted helper prepended to the agent's run_python code. It is plain
# stdlib (json + pathlib, both allowlisted) and writes proposals INSIDE the
# sandbox tree, so the FS write shim permits it and no import is widened. The
# untrusted code calls propose_candidate({...}); the parent harvests the files.
_PROPOSE_PREAMBLE = (
    "import json as _gv_json\n"
    "from pathlib import Path as _GvPath\n"
    "_GV_PROPOSED = _GvPath('staging') / '_proposed'\n"
    "_GV_PROPOSED.mkdir(parents=True, exist_ok=True)\n"
    "_gv_counter = [0]\n"
    "def propose_candidate(boundary):\n"
    "    if not isinstance(boundary, dict):\n"
    "        raise TypeError('propose_candidate expects a dict of control knobs')\n"
    "    _i = _gv_counter[0]\n"
    "    _gv_counter[0] = _i + 1\n"
    "    _p = _GV_PROPOSED / ('proposed_%d.json' % _i)\n"
    "    _p.write_text(_gv_json.dumps(boundary, sort_keys=True), encoding='utf-8')\n"
    "    return str(_p)\n"
)


@dataclass(frozen=True)
class StagedCandidate:
    """One promoted-eligible candidate: its canonical boundary + the real run."""

    index: int
    sha256: str
    boundary: CanonicalCandidate
    best_feasibility: float
    staged_path: Path


def build_run_python_code(agent_code: str) -> str:
    """Prepend the trusted candidate-emit preamble to the agent's run_python code."""
    return f"{_PROPOSE_PREAMBLE}\n{agent_code}\n"


def run_codegen_in_sandbox(
    code_file: Path,
    sandbox_dir: Path,
    limits: SandboxLimits,
    *,
    allowlist_path: Path,
    isolation_level: str,
) -> SandboxResult:
    """Execute the agent's (preamble-wrapped) run_python code in the sandbox."""
    return run_in_sandbox(
        code_file,
        sandbox_dir,
        limits,
        allowlist_path=allowlist_path,
        isolation_level="kernel" if isolation_level == "kernel" else "degraded",
    )


def harvest_proposed_boundaries(sandbox_dir: Path) -> list[CanonicalCandidate]:
    """Collect + canonicalize the boundaries the sandboxed code proposed.

    Reads every ``staging/_proposed/proposed_<n>.json`` the run_python child
    wrote, in deterministic order, and canonicalizes each. A malformed proposal
    is dropped with a warning (the agent can retry) — STAGE 1 output is untrusted
    text; STAGE 2 (the adapter) is the real gate.
    """
    proposed_dir = sandbox_dir / "staging" / _PROPOSED_RELDIR
    if not proposed_dir.is_dir():
        return []
    boundaries: list[CanonicalCandidate] = []
    for path in sorted(proposed_dir.glob(_PROPOSED_GLOB)):
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            canonical = canonicalize_candidate(parsed)
            sanitize_candidate(canonical, name=path.name)
        except (json.JSONDecodeError, CandidateValidationError) as exc:
            logger.warning("genver run_python: dropping malformed proposal %s: %s", path.name, exc)
            continue
        boundaries.append(canonical)
    return boundaries


def spec_with_candidate(
    experiment_spec: ExperimentSpec,
    boundary: CanonicalCandidate,
) -> ExperimentSpec:
    """Return a copy of the ExperimentSpec whose baseline_config is the candidate.

    The candidate boundary IS the control-knob set the adapter runs the simulator
    on (spec 006: control_definition.baseline_config). Existing baseline knobs are
    overlaid by the candidate so the agent can mutate a subset.
    """
    merged: dict[str, str | int | float | bool] = dict(
        experiment_spec.control_definition.baseline_config
    )
    merged.update(boundary)
    control = ControlDefinition(
        baseline_simulator_id=experiment_spec.control_definition.baseline_simulator_id,
        baseline_config=merged,
    )
    # ExperimentSpec is a frozen pydantic model — model_copy(update=...) is the
    # value-copy idiom (dataclasses.replace does not apply to pydantic models).
    return experiment_spec.model_copy(update={"control_definition": control})


def _best_feasibility(artifacts: RunArtifacts, success_metric: str) -> float:
    """Derive a scalar feasibility from the real run (higher == better).

    Uses the success-metric observable when present, else the pre-registered
    metric the adapter always populates. The loop owns no science — this is only
    the progress signal feeding progress_kind (spec 008 §4.6); the actual
    pass/fail verdict is the downstream portfolio's job.
    """
    if success_metric in artifacts.observables:
        return float(artifacts.observables[success_metric])
    if artifacts.observables:
        # Deterministic: the lowest-keyed observable is the pre-registered metric
        # the adapter emits first; any single real value is a valid progress hook.
        first_key = sorted(artifacts.observables)[0]
        return float(artifacts.observables[first_key])
    return float(artifacts.residuals.get("solver_residual_norm", 0.0))


def run_adapter_on_boundary(
    experiment_spec: ExperimentSpec,
    boundary: CanonicalCandidate,
    *,
    index: int,
    staging_dir: Path,
    parents_dir: Path,
    mock_mode: bool,
) -> StagedCandidate:
    """Run the REAL adapter/simulator on one candidate boundary; stage it.

    This is STAGE 2 (trusted): ``factory.adapter.load(simulator_id).run(...)``
    executes the spec-006 interface on the candidate's control knobs, producing
    RunArtifacts (the computed observable). The staged ``candidate_<n>.json`` is
    the canonical boundary plus the real observable/residual — promote_atomic
    enqueues it and G3/G4 grade it.

    Raises ``ToolError`` (caught by the dispatcher -> ok=False, loop continues) on
    a per-candidate adapter failure, so one bad boundary does not abort the cycle.
    The adapter import is function-local: factory.adapter transitively imports
    factory.genver.sandbox, so a module-level import here would create a load
    cycle. This is a normal deferred import, NOT a dynamic ``await import``.
    """
    from factory.adapter import load as load_adapter

    candidate_spec = spec_with_candidate(experiment_spec, boundary)
    candidate_run_dir = parents_dir / f"candidate_{index}"
    candidate_run_dir.mkdir(parents=True, exist_ok=True)
    try:
        adapter = load_adapter(str(experiment_spec.simulator_id), mock_mode=mock_mode)
        artifacts = adapter.run(candidate_spec, candidate_run_dir)
    except BackendUnavailable:
        # An absent backend (container w/o Docker) is NOT a per-candidate failure
        # to swallow — re-raise so the caller maps it to an adapter-failure
        # terminal (never a fabricated pass).
        raise
    except AdapterError as exc:
        raise ToolError(f"adapter run for candidate_{index} failed: {exc}") from exc

    best = _best_feasibility(artifacts, experiment_spec.success_metric)
    staged_boundary: CanonicalCandidate = dict(boundary)
    staged_boundary["__observable__"] = best
    staged_boundary["__simulator_id__"] = str(experiment_spec.simulator_id)
    staged_boundary["__fidelity_tier__"] = artifacts.fidelity_tier
    sanitize_candidate(staged_boundary, name=f"candidate_{index}")

    staged_path = staging_dir / f"candidate_{index}.json"
    staged_path.parent.mkdir(parents=True, exist_ok=True)
    staged_path.write_text(
        json.dumps(staged_boundary, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    from factory.genver.canonicalize import candidate_sha256

    return StagedCandidate(
        index=index,
        sha256=candidate_sha256(staged_boundary),
        boundary=staged_boundary,
        best_feasibility=best,
        staged_path=staged_path,
    )


def stage_boundaries(
    experiment_spec: ExperimentSpec,
    boundaries: Sequence[CanonicalCandidate],
    *,
    start_index: int,
    staging_dir: Path,
    parents_dir: Path,
    mock_mode: bool,
) -> tuple[list[StagedCandidate], list[str]]:
    """Run the adapter on each boundary; return (staged, per-candidate errors).

    Re-indexes candidates under a running counter so multiple run_python turns
    accumulate distinct ``candidate_<n>.json`` files. Per-candidate adapter
    failures are collected as error strings (the loop continues); a
    BackendUnavailable propagates (terminal).
    """
    staged: list[StagedCandidate] = []
    errors: list[str] = []
    for offset, boundary in enumerate(boundaries):
        index = start_index + offset
        try:
            staged.append(
                run_adapter_on_boundary(
                    experiment_spec,
                    boundary,
                    index=index,
                    staging_dir=staging_dir,
                    parents_dir=parents_dir,
                    mock_mode=mock_mode,
                )
            )
        except ToolError as exc:
            errors.append(str(exc))
    return staged, errors


__all__ = [
    "StagedCandidate",
    "build_run_python_code",
    "harvest_proposed_boundaries",
    "run_adapter_on_boundary",
    "run_codegen_in_sandbox",
    "spec_with_candidate",
    "stage_boundaries",
]
