"""Public implementation contract for the genver module."""

from __future__ import annotations

from factory.genver.canonicalize import (
    candidate_sha256,
    canonicalize_candidate,
    sanitize_candidate,
)
from factory.genver.compaction import (
    AUTO_COMPACT_TOKEN_LIMIT,
    CompactedContext,
    ContextBudget,
    ContextMessage,
    compact_messages,
    context_budget,
    should_auto_compact,
)
from factory.genver.errors import (
    CandidateValidationError,
    CompactionFailed,
    GenVerConfigError,
    GenVerError,
    RollbackFailed,
    SandboxLaunchError,
    SandboxPolicyViolation,
    StagingPromoteRaced,
    ToolError,
)
from factory.genver.promote import (
    PromotionResult,
    promote_atomic,
    wipe_staging,
)
from factory.genver.result import (
    GeneratedFile,
    GenVerOutcome,
    GenVerResult,
    StageOutcome,
    derive_progress_kind,
)
from factory.genver.runner import run
from factory.genver.tools import (
    GenVerToolName,
    ToolCall,
    ToolSpec,
    ToolValidation,
    react_tool_surface,
    validate_python_ast,
    validate_python_safety,
    validate_sql,
    validate_tool_call,
)
from factory.genver.turn_loop import (
    MAX_TURNS,
    GenVerAgent,
    TurnLoopResult,
    TurnLoopState,
    TurnObservation,
    TurnRecord,
    TurnRequest,
    TurnStatus,
    run_turn_loop,
)
from factory.genver.types import GenVerPurpose
from factory.module_contracts import ModuleContract

MODULE_CONTRACT = ModuleContract(
    module_name="genver",
    spec_id="008",
    responsibility="Coordinate bounded generator-verifier code attempts for an experiment.",
    required_inputs=(
        "ExperimentSpec",
        "Budget",
    ),
    produced_outputs=("GenVerResult",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


__all__ = [
    "AUTO_COMPACT_TOKEN_LIMIT",
    "CandidateValidationError",
    "CompactedContext",
    "CompactionFailed",
    "ContextBudget",
    "ContextMessage",
    "GenVerAgent",
    "GenVerConfigError",
    "GenVerError",
    "GenVerOutcome",
    "GenVerPurpose",
    "GenVerResult",
    "GenVerToolName",
    "GeneratedFile",
    "MAX_TURNS",
    "MODULE_CONTRACT",
    "PromotionResult",
    "RollbackFailed",
    "SandboxLaunchError",
    "SandboxPolicyViolation",
    "StageOutcome",
    "StagingPromoteRaced",
    "ToolCall",
    "ToolError",
    "ToolSpec",
    "ToolValidation",
    "TurnLoopResult",
    "TurnLoopState",
    "TurnObservation",
    "TurnRecord",
    "TurnRequest",
    "TurnStatus",
    "candidate_sha256",
    "canonicalize_candidate",
    "compact_messages",
    "context_budget",
    "derive_progress_kind",
    "describe_contract",
    "promote_atomic",
    "react_tool_surface",
    "run",
    "run_turn_loop",
    "sanitize_candidate",
    "should_auto_compact",
    "validate_python_ast",
    "validate_python_safety",
    "validate_sql",
    "validate_tool_call",
    "wipe_staging",
]
