# runner.py — the integrated factory.genver.run(...) entrypoint.
#
# The single composition point the W2-B G2.5/G4 dispatch adapter calls. Composes
# the existing primitives: run_turn_loop (the bounded ReAct loop) + the concrete
# LlmGenVerAgent (or the deterministic mock) + the hardened SandboxedExecutor +
# promote_candidate (atomic finalize) into a content-addressed GenVerResult.
#
# Layering: this module imports artifacts/llm_client/budget only; it does NOT
# import state_machine/operator (genver sits below them in the import-linter
# layer contract). It therefore exposes GenVerOutcome + terminal_status and lets
# the W2-B adapter own the GenVerOutcome -> GateOutcome mapping.

from __future__ import annotations

import logging
import os
from pathlib import Path

from factory.artifacts import ArtifactHash, ExperimentSpec, HypothesisSpec
from factory.budget import BudgetTracker
from factory.genver.agent import LlmGenVerAgent, _CostCapReached, _ToolParseError
from factory.genver.config import GenVerConfig, load_genver_config, load_import_allowlist
from factory.genver.errors import GenVerError, SandboxLaunchError
from factory.genver.result import GeneratedFile, GenVerOutcome, GenVerResult, StageOutcome
from factory.genver.sandbox import detect_isolation_level, run_in_sandbox
from factory.genver.tools import (
    GenVerToolName,
    ToolCall,
    validate_python_safety,
)
from factory.genver.turn_loop import (
    MAX_TURNS,
    TurnLoopResult,
    TurnObservation,
    TurnStatus,
    run_turn_loop,
)
from factory.genver.types import GenVerPurpose, SandboxLimits
from factory.llm_client import DecisionClient

logger = logging.getLogger("factory.genver.runner")

_HARNESS_FILENAME = "harness.py"
_RESULT_FILENAME = "genver_result.json"
_ZERO_HASH: ArtifactHash = "0" * 64


class _ToolExecutor:
    """Stateful ToolExecutor dispatching the harness-authoring tool surface.

    Closes over the sandbox dir + the static safety gate + the hardened sandbox
    runner. Accumulates the generated-file manifest and verification stage
    outcomes that populate the GenVerResult. A WRITE_FILE of unsafe Python is
    rejected loudly via the static AST gate BEFORE it is written; RUN_TESTS runs
    only through the subprocess sandbox (never in-process).
    """

    def __init__(
        self,
        sandbox_dir: Path,
        *,
        allowed_imports: frozenset[str],
        limits: SandboxLimits,
        allowlist_path: Path,
        isolation_level: str,
    ) -> None:
        self._sandbox_dir = sandbox_dir
        self._allowed = allowed_imports
        self._limits = limits
        self._allowlist_path = allowlist_path
        self._isolation_level = isolation_level
        self.generated: dict[str, GeneratedFile] = {}
        self.stage_outcomes: list[StageOutcome] = []
        self.notes: str = ""
        self.last_run_failed: bool = False
        self.sandbox_failed: bool = False

    def __call__(self, call: ToolCall) -> TurnObservation:
        handler = {
            GenVerToolName.WRITE_FILE: self._write_file,
            GenVerToolName.READ_FILE: self._read_file,
            GenVerToolName.RUN_TESTS: self._run_tests,
            GenVerToolName.WRITE_NOTES: self._write_notes,
            GenVerToolName.FINISH: self._finish,
        }.get(call.name)
        if handler is None:
            return TurnObservation(content=f"tool '{call.name.value}' is not supported in run()")
        return handler(call)

    def _resolve_in_sandbox(self, relpath: str) -> Path | None:
        candidate = (self._sandbox_dir / relpath).resolve()
        if candidate == self._sandbox_dir or self._sandbox_dir in candidate.parents:
            return candidate
        return None

    def _write_file(self, call: ToolCall) -> TurnObservation:
        relpath = call.arguments.get("path", "")
        content = call.arguments.get("content", "")
        target = self._resolve_in_sandbox(relpath)
        if target is None:
            return TurnObservation(content=f"WRITE_FILE rejected: '{relpath}' escapes the sandbox")
        if relpath.endswith(".py"):
            safety = validate_python_safety(content, self._allowed)
            if not safety.valid:
                # Integrity boundary: loud, never silently written.
                logger.warning("genver WRITE_FILE blocked by safety gate: %s", safety.diagnostic)
                return TurnObservation(
                    content=f"WRITE_FILE rejected by safety gate: {safety.diagnostic}"
                )
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        self.generated[relpath] = GeneratedFile.build_entry(
            relpath=relpath, data=data
        )
        return TurnObservation(content=f"wrote {relpath} ({len(data)} bytes)")

    def _read_file(self, call: ToolCall) -> TurnObservation:
        relpath = call.arguments.get("path", "")
        target = self._resolve_in_sandbox(relpath)
        if target is None or not target.is_file():
            return TurnObservation(content=f"READ_FILE: '{relpath}' not found in sandbox")
        # O_NOFOLLOW: refuse to read through a symlink (escape defense).
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            return TurnObservation(content=f"READ_FILE refused for '{relpath}': {exc}")
        with os.fdopen(fd, "rb") as handle:
            text = handle.read(self._limits.output_byte_cap).decode("utf-8", errors="replace")
        return TurnObservation(content=text)

    def _run_tests(self, call: ToolCall) -> TurnObservation:
        relpath = call.arguments.get("command", _HARNESS_FILENAME)
        target = self._resolve_in_sandbox(relpath)
        if target is None or not target.is_file():
            self.last_run_failed = True
            return TurnObservation(content=f"RUN_TESTS: harness '{relpath}' not found")
        result = run_in_sandbox(
            target,
            self._sandbox_dir,
            self._limits,
            allowlist_path=self._allowlist_path,
            isolation_level="kernel" if self._isolation_level == "kernel" else "degraded",
        )
        self.stage_outcomes.append(
            StageOutcome.build_stage(
                stage_name=f"run_tests:{relpath}",
                passed=result.ok,
                exit_code=result.exit_code,
                timed_out=result.timed_out,
                truncated_stdout_sha256=result.stdout_sha256,
                isolation_level=result.isolation_level,
            )
        )
        self.last_run_failed = not result.ok
        if result.harden_failed:
            self.sandbox_failed = True
        status = "passed" if result.ok else "failed"
        return TurnObservation(
            content=(
                f"RUN_TESTS {status}: exit={result.exit_code} timed_out={result.timed_out} "
                f"stdout={result.stdout.strip()[:512]}"
            )
        )

    def _write_notes(self, call: ToolCall) -> TurnObservation:
        self.notes = call.arguments.get("content", "")
        (self._sandbox_dir / "notes.md").write_text(self.notes, encoding="utf-8")
        return TurnObservation(content=f"notes updated ({len(self.notes)} bytes)")

    def _finish(self, call: ToolCall) -> TurnObservation:
        return TurnObservation(content=call.arguments.get("summary", "finished"))


def run(
    experiment_spec: ExperimentSpec,
    sandbox_dir: Path,
    *,
    hypothesis_spec: HypothesisSpec | None = None,
    client: DecisionClient | None = None,
    budget_tracker: BudgetTracker | None = None,
    cost_cap_usd: float | None = None,
    max_turns: int = MAX_TURNS,
    mock_mode: bool = False,
    purpose: GenVerPurpose = GenVerPurpose.BUILD_HARNESS,
    config: GenVerConfig | None = None,
) -> GenVerResult:
    """Run the generator-verifier loop for an ExperimentSpec and return a GenVerResult.

    Drives an LLM agent (mockable; never hits the network in tests) over the
    bounded ReAct loop + the WRITE_FILE/RUN_TESTS/READ_FILE/WRITE_NOTES/FINISH
    tool surface, executing untrusted code only inside the hardened sandbox, and
    assembles a content-addressed GenVerResult (file manifest + stage outcomes +
    outcome + cost + sandbox path + iteration count + isolation level).

    Does NOT raise for normal failure modes (max-turns, tool-rejected, stage
    failure, cost-capped): those are encoded in GenVerResult.outcome. Raises only
    for unrecoverable infrastructure (SandboxLaunchError) or a re-raised hard
    budget exception (BudgetExhausted / AggregateCapTriggered / ReservationExpired),
    which the W2-B adapter maps to TerminalState.INTRACTABLE.

    When ``mock_mode`` is True (or no ``client`` is given and mock_mode requested),
    a deterministic mock path runs with no LLM and no real subprocess.
    """
    resolved_config = config if config is not None else load_genver_config()
    sandbox_dir = _prepare_sandbox_dir(sandbox_dir)
    sandbox_relpath = _sandbox_relpath(sandbox_dir)
    experiment_spec_hash = _spec_hash(experiment_spec)
    parent_hashes = _parent_hashes(experiment_spec_hash, hypothesis_spec)

    if mock_mode:
        # Imported lazily-free: mock lives in the same package, no dynamic import.
        from factory.genver.mock import run_mock

        return run_mock(
            experiment_spec,
            sandbox_dir,
            experiment_spec_hash=experiment_spec_hash,
            parent_hashes=parent_hashes,
            sandbox_relpath=sandbox_relpath,
        )

    if client is None:
        raise GenVerError(
            "factory.genver.run requires a DecisionClient when mock_mode is False; "
            "inject a client (or pass mock_mode=True)."
        )

    allowed_imports = load_import_allowlist(resolved_config.sandbox_imports_path)
    limits = _build_limits(resolved_config)
    isolation_level = detect_isolation_level()

    executor = _ToolExecutor(
        sandbox_dir,
        allowed_imports=allowed_imports,
        limits=limits,
        allowlist_path=resolved_config.sandbox_imports_path,
        isolation_level=isolation_level,
    )
    agent = _build_agent(
        experiment_spec,
        hypothesis_spec,
        client=client,
        config=resolved_config,
        budget_tracker=budget_tracker,
        cost_cap_usd=cost_cap_usd,
        allowed_imports=allowed_imports,
        purpose=purpose,
    )

    cost_capped = False
    try:
        loop_result = run_turn_loop(
            _initial_prompt(experiment_spec, purpose),
            agent,
            executor,
            max_turns=max_turns,
        )
    except _CostCapReached as halt:
        logger.warning("genver run cost-capped: %s", halt)
        cost_capped = True
        loop_result = TurnLoopResult(TurnStatus.MAX_TURNS_EXHAUSTED, (), str(halt))
    except _ToolParseError as exc:
        # The agent produced an unparseable response — treat as tool rejection.
        loop_result = TurnLoopResult(TurnStatus.TOOL_REJECTED, (), f"unparseable response: {exc}")

    outcome, diagnostic = _classify(loop_result, executor, cost_capped=cost_capped)
    result = GenVerResult.build(
        hypothesis_id=experiment_spec.hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        outcome=outcome,
        generated_files=tuple(executor.generated.values()),
        stage_outcomes=tuple(executor.stage_outcomes),
        iteration_count=len(loop_result.records),
        cost_usd=agent.spent_usd,
        total_tokens=agent.spent_tokens,
        sandbox_relpath=sandbox_relpath,
        diagnostic=diagnostic,
        isolation_level="kernel" if isolation_level == "kernel" else "degraded",
        parent_hashes=parent_hashes,
    )
    _persist_result(sandbox_dir, result)
    return result


def _classify(
    loop_result: TurnLoopResult,
    executor: _ToolExecutor,
    *,
    cost_capped: bool,
) -> tuple[GenVerOutcome, str]:
    """Derive the terminal GenVerOutcome from the loop status + executor state."""
    if cost_capped:
        return GenVerOutcome.COST_CAPPED, loop_result.diagnostic
    if executor.sandbox_failed:
        return GenVerOutcome.INTRACTABLE_SANDBOX_FAILED, "sandbox could not execute the harness"
    if loop_result.status is TurnStatus.TOOL_REJECTED:
        return GenVerOutcome.INTRACTABLE_TOOL_REJECTED, loop_result.diagnostic
    if loop_result.status is TurnStatus.MAX_TURNS_EXHAUSTED:
        return GenVerOutcome.INTRACTABLE_MAX_TURNS, loop_result.diagnostic
    # FINISHED:
    if not executor.generated:
        return GenVerOutcome.PROMOTED_NO_CANDIDATES, "agent finished with no harness files"
    if executor.last_run_failed:
        return GenVerOutcome.INTRACTABLE_STAGE_FAILED, "final verification stage failed"
    if not executor.stage_outcomes:
        return GenVerOutcome.PROMOTED_NO_CANDIDATES, "harness written but never verified"
    return GenVerOutcome.PROMOTED, "harness written and verified"


def _build_agent(
    experiment_spec: ExperimentSpec,
    hypothesis_spec: HypothesisSpec | None,
    *,
    client: DecisionClient,
    config: GenVerConfig,
    budget_tracker: BudgetTracker | None,
    cost_cap_usd: float | None,
    allowed_imports: frozenset[str],
    purpose: GenVerPurpose,
) -> LlmGenVerAgent:
    from factory.genver.observation import build_system_prompt

    system_prompt = build_system_prompt(
        experiment_spec,
        hypothesis_spec,
        purpose=purpose,
        allowed_imports=allowed_imports,
    )
    return LlmGenVerAgent(
        client,
        system_prompt=system_prompt,
        model=config.model_id,
        hypothesis_id=experiment_spec.hypothesis_id,
        max_tokens_per_call=config.max_tokens_per_call,
        token_limit=config.auto_compact_token_limit,
        budget_tracker=budget_tracker,
        cost_cap_usd=cost_cap_usd,
    )


def _initial_prompt(experiment_spec: ExperimentSpec, purpose: GenVerPurpose) -> str:
    return (
        f"Begin. Build a {purpose.value} harness for hypothesis "
        f"{experiment_spec.hypothesis_id} (success_metric: {experiment_spec.success_metric}). "
        f"Write '{_HARNESS_FILENAME}', verify with RUN_TESTS, then FINISH."
    )


def _build_limits(config: GenVerConfig) -> SandboxLimits:
    return SandboxLimits(
        cpu_seconds=config.cpu_seconds,
        address_space_bytes=config.address_space_bytes,
        file_size_bytes=config.file_size_bytes,
        open_files=config.open_files,
        max_processes=config.max_processes,
        wall_clock_seconds=float(config.run_python_timeout_s),
        output_byte_cap=config.output_byte_cap,
    )


def _prepare_sandbox_dir(sandbox_dir: Path) -> Path:
    """Validate + create the sandbox dir. Refuse symlinks; record realpath."""
    if sandbox_dir.is_symlink():
        raise SandboxLaunchError(f"sandbox_dir must not be a symlink: {sandbox_dir}")
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    resolved = sandbox_dir.resolve()
    if resolved.is_symlink():  # pragma: no cover - resolve() already canonicalizes
        raise SandboxLaunchError(f"sandbox_dir resolved to a symlink: {resolved}")
    return resolved


def _sandbox_relpath(sandbox_dir: Path) -> str:
    """Return 'sandbox/NNN' relative to runs/<cycle-id>/ when discernible, else the dir name."""
    parts = sandbox_dir.parts
    if "sandbox" in parts:
        idx = len(parts) - 1 - parts[::-1].index("sandbox")
        return "/".join(parts[idx:])
    return sandbox_dir.name


def _spec_hash(experiment_spec: ExperimentSpec) -> ArtifactHash:
    if experiment_spec.provenance_hash and experiment_spec.provenance_hash != _ZERO_HASH:
        return experiment_spec.provenance_hash
    return experiment_spec.compute_hash()


def _parent_hashes(
    experiment_spec_hash: ArtifactHash,
    hypothesis_spec: HypothesisSpec | None,
) -> tuple[ArtifactHash, ...]:
    if hypothesis_spec is not None and hypothesis_spec.provenance_hash != _ZERO_HASH:
        return (experiment_spec_hash, hypothesis_spec.provenance_hash)
    return (experiment_spec_hash,)


def _persist_result(sandbox_dir: Path, result: GenVerResult) -> None:
    (sandbox_dir / _RESULT_FILENAME).write_text(
        result.model_dump_json(indent=2), encoding="utf-8"
    )


__all__ = ["run"]
