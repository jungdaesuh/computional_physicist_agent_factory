# __init__.py — Public exports for the genver module.
#
# Other modules import from `factory.genver`, not from internal files. The
# W2-B G2.5/G4 dispatch adapter consumes `run`, `GenVerResult`, and
# `GenVerOutcome` from here.

import logging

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
from factory.genver.result import (
    GeneratedFile,
    GenVerOutcome,
    GenVerResult,
    StageOutcome,
)
from factory.genver.runner import run
from factory.genver.turn_loop import GenVerAgent
from factory.genver.types import GenVerPurpose

logger = logging.getLogger("factory.genver")

__all__: list[str] = [
    "CandidateValidationError",
    "CompactionFailed",
    "GenVerAgent",
    "GenVerConfigError",
    "GenVerError",
    "GenVerOutcome",
    "GenVerPurpose",
    "GenVerResult",
    "GeneratedFile",
    "RollbackFailed",
    "SandboxLaunchError",
    "SandboxPolicyViolation",
    "StageOutcome",
    "StagingPromoteRaced",
    "ToolError",
    "run",
]
