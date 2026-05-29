# mock.py — TEST-ONLY scripted helpers for driving the REAL genver loop.
#
# There is deliberately NO always-pass run_mock here anymore: the deterministic
# mock CYCLE lives out-of-line in runner._run_mock_cycle and drives the REAL
# promotion pipeline (mock adapter + promote_atomic), so the synthetic-pass
# hazard cannot leak into the production path. The helpers below let a unit test
# drive the real run_turn_loop with a scripted agent (no LLM) to exercise the
# tool surface, max-turns, and terminal paths.

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Sequence

from factory.genver.tools import GenVerToolName, ToolCall
from factory.genver.turn_loop import TurnLoopState, TurnRequest

logger = logging.getLogger("factory.genver.mock")


class MockGenVerAgent:
    """Scripted agent satisfying the turn_loop.GenVerAgent Protocol.

    Returns each queued TurnRequest in order. If the loop asks for more turns
    than scripted it re-issues the final request so the loop terminates by its
    own bound rather than raising into the harness. Used to drive the REAL loop
    deterministically (e.g. to exercise max-turns / terminal paths) without any
    LLM.
    """

    def __init__(self, requests: Sequence[TurnRequest]) -> None:
        self._requests = list(requests)
        self._iter: Iterator[TurnRequest] = iter(self._requests)

    def __call__(self, state: TurnLoopState) -> TurnRequest:
        del state
        try:
            return next(self._iter)
        except StopIteration:
            return self._requests[-1]


def run_python_request(thought: str, *, code: str) -> TurnRequest:
    """Build a run_python TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.RUN_PYTHON, arguments={"code": code}),
    )


def write_candidate_request(thought: str, *, boundary: dict[str, object]) -> TurnRequest:
    """Build a write_candidate TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(
            name=GenVerToolName.WRITE_CANDIDATE,
            arguments={"boundary": json.dumps(boundary)},
        ),
    )


def query_db_request(thought: str, *, sql: str) -> TurnRequest:
    """Build a query_db TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.QUERY_DB, arguments={"sql": sql}),
    )


def done_request(thought: str, *, reason: str = "done") -> TurnRequest:
    """Build a done TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.DONE, arguments={"reason": reason}),
    )


def stop_run_request(thought: str, *, reason: str = "stop") -> TurnRequest:
    """Build a stop_run TurnRequest (test/scripting helper)."""
    return TurnRequest(
        thought=thought,
        tool_call=ToolCall(name=GenVerToolName.STOP_RUN, arguments={"reason": reason}),
    )


__all__ = [
    "MockGenVerAgent",
    "done_request",
    "query_db_request",
    "run_python_request",
    "stop_run_request",
    "write_candidate_request",
]
