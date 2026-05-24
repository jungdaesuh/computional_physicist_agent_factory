# mock.py — deterministic mock-mode for genver (no LLM, no real subprocess).
#
# Used by factory.genver.run(..., mock_mode=True) and by tests that need a valid
# GenVerResult without touching the network or spawning a sandbox subprocess.
# MockGenVerAgent satisfies the turn_loop.GenVerAgent Protocol with a scripted
# sequence of TurnRequests for tests that DO want to drive the real loop.

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator, Sequence
from pathlib import Path

from factory.artifacts import ArtifactHash, ExperimentSpec, HypothesisId
from factory.genver.result import GeneratedFile, GenVerOutcome, GenVerResult, StageOutcome
from factory.genver.tools import GenVerToolName, ToolCall
from factory.genver.turn_loop import TurnLoopState, TurnRequest

logger = logging.getLogger("factory.genver.mock")

_MOCK_HARNESS = (
    "import math\n"
    "print('mock harness feasible', math.sqrt(2.0))\n"
)
_HARNESS_FILENAME = "harness.py"


class MockGenVerAgent:
    """Scripted agent satisfying the turn_loop.GenVerAgent Protocol.

    Returns each queued TurnRequest in order; raises StopIteration-as-error only
    if the loop asks for more turns than were scripted (a test bug). Used to
    drive the REAL run_turn_loop deterministically (e.g. to exercise the
    max-turns / tool-rejected paths) without any LLM.
    """

    def __init__(self, requests: Sequence[TurnRequest]) -> None:
        self._requests = list(requests)
        self._iter: Iterator[TurnRequest] = iter(self._requests)

    def __call__(self, state: TurnLoopState) -> TurnRequest:
        del state
        try:
            return next(self._iter)
        except StopIteration:
            # The loop wants another turn but the script is exhausted. Re-issue
            # the final request so the loop terminates deterministically by its
            # own bound rather than raising into the harness.
            return self._requests[-1]


def write_file_request(thought: str, *, path: str, content: str) -> TurnRequest:
    """Build a WRITE_FILE TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(
            name=GenVerToolName.WRITE_FILE, arguments={"path": path, "content": content}
        ),
    )


def run_tests_request(thought: str, *, command: str = _HARNESS_FILENAME) -> TurnRequest:
    """Build a RUN_TESTS TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.RUN_TESTS, arguments={"command": command}),
    )


def finish_request(thought: str, *, summary: str = "done") -> TurnRequest:
    """Build a FINISH TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.FINISH, arguments={"summary": summary}),
    )


def run_mock(
    experiment_spec: ExperimentSpec,
    sandbox_dir: Path,
    *,
    experiment_spec_hash: ArtifactHash,
    parent_hashes: tuple[ArtifactHash, ...],
    sandbox_relpath: str,
) -> GenVerResult:
    """Deterministic mock genver run: writes a trivial harness, returns PROMOTED.

    No LLM call, no subprocess. Writes a real harness file into the sandbox so the
    generated-file manifest + on-disk genver_result.json are exercised, then
    returns a valid, content-addressed GenVerResult with outcome PROMOTED.
    """
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    harness_path = sandbox_dir / _HARNESS_FILENAME
    data = _MOCK_HARNESS.encode("utf-8")
    harness_path.write_bytes(data)

    generated = (GeneratedFile.build_entry(relpath=_HARNESS_FILENAME, data=data),)
    stage = StageOutcome.build_stage(
        stage_name=f"run_tests:{_HARNESS_FILENAME}",
        passed=True,
        exit_code=0,
        timed_out=False,
        truncated_stdout_sha256=hashlib.sha256(b"mock harness feasible\n").hexdigest(),
        isolation_level="degraded",
    )
    result = GenVerResult.build(
        hypothesis_id=HypothesisId(str(experiment_spec.hypothesis_id)),
        experiment_spec_hash=experiment_spec_hash,
        outcome=GenVerOutcome.PROMOTED,
        generated_files=generated,
        stage_outcomes=(stage,),
        iteration_count=2,
        cost_usd=0.0,
        total_tokens=0,
        sandbox_relpath=sandbox_relpath,
        diagnostic="mock mode: trivial harness written and verified",
        isolation_level="degraded",
        parent_hashes=parent_hashes,
    )
    (sandbox_dir / "genver_result.json").write_text(
        result.model_dump_json(indent=2), encoding="utf-8"
    )
    return result


__all__ = [
    "MockGenVerAgent",
    "finish_request",
    "run_mock",
    "run_tests_request",
    "write_file_request",
]
