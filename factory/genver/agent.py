# agent.py — concrete LLM-driven generator-verifier agent.
#
# LlmGenVerAgent satisfies the structural turn_loop.GenVerAgent Protocol
# (__call__(state) -> TurnRequest) WITHOUT coupling the loop to a concrete
# client. It drives the shared DecisionClient (spec 018), is fully MOCKABLE
# (inject a FileClient transcript or a MockGenVerAgent), and never hits the
# network in tests.
#
# Boundary adaptations (genver-design RISK-5): OpenRouterResponse has no
# wall_clock_seconds, so the agent measures wall-clock itself with
# time.monotonic() around invoke() and passes it to budget_tracker.record(...).

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence

from factory.artifacts import HypothesisId
from factory.budget import BudgetTracker
from factory.genver.compaction import (
    ContextMessage,
    compact_messages,
    should_auto_compact,
)
from factory.genver.tools import GenVerToolName, ToolCall
from factory.genver.turn_loop import TurnLoopState, TurnRequest
from factory.llm_client import DecisionClient, OpenRouterMessage

logger = logging.getLogger("factory.genver.agent")

# A fenced tool_call block: ```tool_call\n{json}\n```
_TOOL_CALL_RE = re.compile(r"```tool_call\s*\n(.*?)```", re.DOTALL)


class _CostCapReached(Exception):
    """Internal signal: the soft per-run cost_cap_usd would be breached.

    Caught by factory.genver.run and mapped to GenVerOutcome.COST_CAPPED. NOT a
    GenVerError — it is a normal, expected halt, not an integrity failure. The
    HARD budget exceptions (BudgetExhausted / AggregateCapTriggered /
    ReservationExpired) are NOT this type and propagate uncaught per the W1-C
    contract.
    """


class _ToolParseError(Exception):
    """Internal signal: the model response carried no parseable tool call."""


def _parse_tool_call(text: str) -> ToolCall:
    """Extract the FIRST fenced tool_call block and build a ToolCall.

    Tool arguments are coerced to strings (the ToolCall.arguments contract is
    Mapping[str, str]); nested JSON values are re-serialized so WRITE_FILE
    content survives verbatim.
    """
    match = _TOOL_CALL_RE.search(text)
    if match is None:
        raise _ToolParseError("no ```tool_call``` block in model response")
    try:
        body = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise _ToolParseError(f"tool_call body is not valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise _ToolParseError("tool_call body must be a JSON object")
    name = body.get("name")
    if not isinstance(name, str):
        raise _ToolParseError("tool_call.name must be a string")
    try:
        tool_name = GenVerToolName(name)
    except ValueError as exc:
        raise _ToolParseError(f"unknown tool '{name}'") from exc
    raw_args = body.get("args", {})
    if not isinstance(raw_args, dict):
        raise _ToolParseError("tool_call.args must be a JSON object")
    arguments = {
        str(key): value if isinstance(value, str) else json.dumps(value)
        for key, value in raw_args.items()
    }
    return ToolCall(name=tool_name, arguments=arguments)


def _transcript_messages(
    system_prompt: str,
    state: TurnLoopState,
) -> list[ContextMessage]:
    """Flatten the system prompt + prior turn records + current prompt to messages."""
    messages: list[ContextMessage] = [ContextMessage(role="system", content=system_prompt)]
    for record in state.records:
        messages.append(
            ContextMessage(
                role="assistant",
                content=f"{record.thought}\n```tool_call\n"
                f'{{"name": "{record.tool_call.name.value}"}}\n```',
            )
        )
        messages.append(
            ContextMessage(role="user", content=f"observation: {record.observation.content}")
        )
    messages.append(ContextMessage(role="user", content=state.prompt))
    return messages


class LlmGenVerAgent:
    """Concrete LLM agent satisfying the turn_loop.GenVerAgent Protocol."""

    def __init__(
        self,
        client: DecisionClient,
        *,
        system_prompt: str,
        model: str,
        hypothesis_id: HypothesisId,
        max_tokens_per_call: int,
        token_limit: int,
        budget_tracker: BudgetTracker | None = None,
        cost_cap_usd: float | None = None,
    ) -> None:
        self._client = client
        self._system_prompt = system_prompt
        self._model = model
        self._hypothesis_id = hypothesis_id
        self._max_tokens = max_tokens_per_call
        self._token_limit = token_limit
        self._budget_tracker = budget_tracker
        self._cost_cap_usd = cost_cap_usd
        self._spent_usd = 0.0
        self._spent_tokens = 0

    @property
    def spent_usd(self) -> float:
        """Total cost recorded across this agent's invocations."""
        return self._spent_usd

    @property
    def spent_tokens(self) -> int:
        """Total input+output tokens consumed across this agent's invocations."""
        return self._spent_tokens

    def _check_cost_cap(self) -> None:
        if self._cost_cap_usd is not None and self._spent_usd >= self._cost_cap_usd:
            raise _CostCapReached(
                f"cost cap ${self._cost_cap_usd:.4f} reached "
                f"(spent ${self._spent_usd:.4f}) before next LLM call"
            )
        if self._budget_tracker is not None:
            remaining = self._budget_tracker.remaining(self._hypothesis_id)
            if remaining.hypothesis.dollars <= 0.0:
                raise _CostCapReached(
                    f"hypothesis budget exhausted (remaining "
                    f"${remaining.hypothesis.dollars:.4f}) before next LLM call"
                )

    def __call__(self, state: TurnLoopState) -> TurnRequest:
        """Render context, (optionally) compact, invoke the LLM, parse one tool call."""
        self._check_cost_cap()

        messages = _transcript_messages(self._system_prompt, state)
        if should_auto_compact(messages, token_limit=self._token_limit):
            compacted = compact_messages(messages, token_limit=self._token_limit)
            messages = list(compacted.messages)

        wire: Sequence[OpenRouterMessage] = [
            {"role": m.role, "content": m.content} for m in messages
        ]
        started = time.monotonic()
        response = self._client.invoke(wire, model=self._model, max_tokens=self._max_tokens)
        wall_clock_seconds = time.monotonic() - started

        self._spent_usd += response.cost_usd
        self._spent_tokens += response.input_tokens + response.output_tokens
        if self._budget_tracker is not None:
            # Hard budget exceptions (BudgetExhausted/AggregateCapTriggered/
            # ReservationExpired) propagate UNCAUGHT out of run() per W1-C #2.
            self._budget_tracker.record(
                hypothesis_id=self._hypothesis_id,
                module="genver",
                cost_usd=response.cost_usd,
                tokens=response.input_tokens + response.output_tokens,
                wall_clock_seconds=wall_clock_seconds,
                description=f"genver turn {len(state.records)}",
            )

        tool_call = _parse_tool_call(response.text)
        thought = _TOOL_CALL_RE.sub("", response.text).strip()
        return TurnRequest(thought=thought, tool_call=tool_call)


__all__ = [
    "LlmGenVerAgent",
]
