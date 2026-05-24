# observation.py — prompt construction and per-turn state rendering for the agent.
#
# Pure, deterministic, side-effect-free helpers (no LLM call, no I/O beyond a
# directory listing) so they are trivially testable offline. The system prompt
# declares the tool surface + the task + the sandbox contract; refresh_state
# re-renders the live sandbox file listing + budget headroom before every LLM
# round-trip so the agent never acts on stale state.

from __future__ import annotations

from pathlib import Path

from factory.artifacts import ExperimentSpec, HypothesisSpec
from factory.genver.tools import react_tool_surface
from factory.genver.types import GenVerPurpose

_HARNESS_FILENAME = "harness.py"


def build_system_prompt(
    experiment_spec: ExperimentSpec,
    hypothesis_spec: HypothesisSpec | None,
    *,
    purpose: GenVerPurpose,
    allowed_imports: frozenset[str],
) -> str:
    """Render the system prompt declaring the task, tools, and sandbox contract."""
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
    purpose_line = (
        "This is a cheap DRY_RUN: write a minimal harness that produces non-trivial output."
        if purpose is GenVerPurpose.DRY_RUN
        else "Write a runnable simulation harness for this experiment."
    )
    return "\n".join(
        [
            "You are the generator-verifier agent. You write and verify a runnable "
            "Python simulation harness inside a sandbox.",
            "",
            purpose_line,
            "",
            "## Task",
            f"- hypothesis_id: {experiment_spec.hypothesis_id}",
            f"- simulator_id: {experiment_spec.simulator_id}",
            f"- success_metric: {experiment_spec.success_metric}",
            f"- if_then: {if_then}",
            f"- kill_criteria: {kill_criteria}",
            "",
            "## Tools (one tool call per turn)",
            *tool_lines,
            "",
            "## Sandbox contract (hard rules)",
            f"- Write the harness to '{_HARNESS_FILENAME}' via WRITE_FILE, then verify "
            "with RUN_TESTS.",
            "- All file writes are confined to the sandbox directory; absolute or '..' "
            "paths are rejected.",
            "- No network. No subprocess. No dynamic code execution "
            "(exec/eval/compile/__import__).",
            f"- Only these top-level imports are permitted: {sorted_imports}.",
            "- Call FINISH with a summary when the harness is written and verified.",
            "",
            "## Non-goal",
            "- You are NOT proving the science is correct (that is decided downstream at "
            "G3/G4). You only produce a harness that runs and emits non-trivial output.",
        ]
    )


def render_state(
    *,
    sandbox_dir: Path,
    remaining_usd: float | None,
    iteration: int,
    max_turns: int,
) -> str:
    """Render the per-turn ## State message from the live sandbox state."""
    files = sorted(
        p.name for p in sandbox_dir.iterdir() if p.is_file() and not p.name.startswith(".")
    ) if sandbox_dir.exists() else []
    budget_line = (
        f"- budget remaining: ${remaining_usd:.4f}"
        if remaining_usd is not None
        else "- budget remaining: (untracked)"
    )
    files_line = ", ".join(files) if files else "(none)"
    return "\n".join(
        [
            "## State",
            f"- turn: {iteration}/{max_turns}",
            f"- sandbox files: {files_line}",
            budget_line,
        ]
    )


__all__ = [
    "build_system_prompt",
    "render_state",
]
