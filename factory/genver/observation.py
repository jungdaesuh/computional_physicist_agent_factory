# observation.py — prompt construction and per-turn state rendering for the agent.
#
# Pure, deterministic, side-effect-free helpers (no LLM call, no I/O beyond a
# directory listing) so they are trivially testable offline. The system prompt
# declares the 8-tool surface + the ADAPTER-DRIVEN candidate-generation task (the
# agent proposes control-knob boundaries that drive the spec-006 adapter for the
# selected simulator; it does NOT write a generic harness). refresh_state
# re-renders live sandbox state + budget headroom before every LLM round-trip.

from __future__ import annotations

from pathlib import Path

from factory.artifacts import ExperimentSpec, HypothesisSpec
from factory.genver.tools import CANDIDATE_EMIT_NAME, react_tool_surface
from factory.genver.types import GenVerPurpose


def build_system_prompt(
    experiment_spec: ExperimentSpec,
    hypothesis_spec: HypothesisSpec | None,
    *,
    purpose: GenVerPurpose,
    allowed_imports: frozenset[str],
) -> str:
    """Render the system prompt: the task, the tool surface, and the sandbox contract."""
    tool_lines = [
        f"- {spec.name.value}({', '.join(spec.required_inputs)}): {spec.description}"
        for spec in react_tool_surface()
    ]
    if_then = hypothesis_spec.if_then if hypothesis_spec is not None else "(not provided)"
    kill_criteria = (
        ", ".join(hypothesis_spec.kill_criteria)
        if hypothesis_spec is not None and hypothesis_spec.kill_criteria
        else ", ".join(experiment_spec.kill_criteria)
    )
    sorted_imports = ", ".join(sorted(allowed_imports))
    baseline = ", ".join(sorted(experiment_spec.control_definition.baseline_config))
    purpose_line = (
        "This is a cheap DRY_RUN: propose ONE coarse candidate to confirm the "
        "simulator runs and emits non-trivial output."
        if purpose is GenVerPurpose.DRY_RUN
        else "Propose candidate boundaries (control-knob dicts) for this experiment."
    )
    return "\n".join(
        [
            "You are the generator-verifier agent. You propose CANDIDATE BOUNDARIES "
            "that drive a physics simulator through its abstract adapter interface.",
            "",
            purpose_line,
            "",
            "## Task",
            f"- hypothesis_id: {experiment_spec.hypothesis_id}",
            f"- simulator_id: {experiment_spec.simulator_id}",
            f"- success_metric: {experiment_spec.success_metric}",
            f"- if_then: {if_then}",
            f"- kill_criteria: {kill_criteria}",
            f"- tunable control knobs (baseline): {baseline or '(none)'}",
            "",
            "## How candidates work",
            "- A candidate is a JSON dict of control-knob values (a subset/override of "
            "the baseline above). The SIMULATOR computes the observable from it; you do "
            "NOT compute the science yourself, and you do NOT run the simulator.",
            f"- In run_python, call {CANDIDATE_EMIT_NAME}(boundary_dict) for each candidate. "
            "The adapter then runs the real simulator on each and stages it. You may also "
            "use write_candidate to stage one boundary directly.",
            "- Query prior candidates with query_db (read-only) before proposing new ones.",
            "",
            "## Tools (one tool call per turn)",
            *tool_lines,
            "",
            "## Sandbox contract (hard rules)",
            "- run_python code runs in an isolated sandbox. No network. No subprocess. No "
            "dynamic code execution (exec/eval/compile/__import__). All writes stay inside "
            "the sandbox.",
            f"- Only these top-level imports are permitted in run_python: {sorted_imports}.",
            "- Call done with a reason when you have staged your candidate(s); call stop_run "
            "to also halt continuous operation.",
            "",
            "## Non-goal",
            "- You are NOT proving the science is correct (that is decided downstream at "
            "G3/G4). You produce candidate boundaries that the simulator runs.",
        ]
    )


def render_state(
    *,
    sandbox_dir: Path,
    remaining_usd: float | None,
    iteration: int,
    max_turns: int,
    candidates_staged: int,
    best_feasibility: float | None,
) -> str:
    """Render the per-turn ## State message from the live cycle state (spec 008 §5.7)."""
    files = (
        sorted(p.name for p in sandbox_dir.iterdir() if p.is_file() and not p.name.startswith("."))
        if sandbox_dir.exists()
        else []
    )
    budget_line = (
        f"- budget remaining: ${remaining_usd:.4f}"
        if remaining_usd is not None
        else "- budget remaining: (untracked)"
    )
    feasibility_line = (
        f"- best feasibility so far: {best_feasibility}"
        if best_feasibility is not None
        else "- best feasibility so far: (none yet)"
    )
    files_line = ", ".join(files) if files else "(none)"
    return "\n".join(
        [
            "## State",
            f"- turn: {iteration}/{max_turns}",
            f"- candidates staged this cycle: {candidates_staged}",
            feasibility_line,
            f"- sandbox files: {files_line}",
            budget_line,
        ]
    )


__all__ = [
    "build_system_prompt",
    "render_state",
]
