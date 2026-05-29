"""LLM compaction summarizer (spec 008 §5.3) + the query_db read path (G-03)."""

from __future__ import annotations

from pathlib import Path

import factory.genver as genver
from factory.artifacts import ExperimentSpec
from factory.genver.compaction import (
    AUTO_COMPACT_TOKEN_LIMIT,
    ContextMessage,
    build_summarize_fn,
    compact_messages,
    estimate_context_tokens,
    should_auto_compact,
)

from .conftest import PROPOSE_ONE, ScriptedClient, fenced


def test_threshold_is_spec_value() -> None:
    """The compaction threshold is the spec-008 200_000, not the old 24_000."""
    assert AUTO_COMPACT_TOKEN_LIMIT == 200_000


def test_estimate_tokens_is_chars_over_four() -> None:
    """estimate_tokens == int(sum(len(content)) * 0.25) (spec §3)."""
    msgs = [ContextMessage(role="user", content="x" * 400)]
    assert estimate_context_tokens(msgs) == 100


def test_compaction_calls_llm_summarizer_and_preserves_tail() -> None:
    """compact_messages replaces the head with ONE LLM summary, keeps the recent tail.

    Uses a real summarize_fn backed by a scripted invoke (no network): the summary
    text it returns appears verbatim in the synthetic system message, and the last
    preserve_turns*2 messages survive unchanged. This proves the summarizer is a
    real LLM call, not the old string-concat.
    """
    calls: list[int] = []

    def invoke(wire: object) -> str:
        del wire
        calls.append(1)
        return "DENSE SUMMARY: omega=1.0 promoted, E0=0.5"

    # Build an over-budget transcript: system + many big turn-blocks.
    big = "q" * 40_000
    messages = [ContextMessage(role="system", content="instructions")]
    for i in range(20):
        messages.append(ContextMessage(role="assistant", content=f"turn {i} {big}"))
        messages.append(ContextMessage(role="user", content=f"observation {i}"))
    assert should_auto_compact(messages)

    compacted = compact_messages(
        messages, build_summarize_fn(invoke), preserve_turns=5, token_limit=AUTO_COMPACT_TOKEN_LIMIT
    )
    assert calls, "the LLM summarizer must be invoked"
    # The leading system instruction is preserved; the synthetic summary follows.
    assert compacted.messages[0].content == "instructions"
    assert "DENSE SUMMARY" in compacted.messages[1].content
    # The last 5 turn-blocks (10 messages) survive verbatim at the tail.
    assert compacted.messages[-1].content == "observation 19"
    assert compacted.messages[-2].content.startswith("turn 19")
    # Compaction reduced the message count.
    assert len(compacted.messages) < len(messages)


def test_compaction_noop_under_budget() -> None:
    """Under the token budget, compact_messages returns the messages unchanged."""
    messages = [ContextMessage(role="user", content="small")]

    def invoke(wire: object) -> str:  # pragma: no cover - must not be called
        del wire
        raise AssertionError("summarizer must not run under budget")

    out = compact_messages(messages, build_summarize_fn(invoke))
    assert out.messages == tuple(messages)


def test_query_db_reads_the_candidates_ledger(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """query_db returns {columns, rows} over the candidates a prior turn promoted (G-03).

    A two-cycle script: cycle 1 promotes one candidate; cycle 2 (same cycle dir, so
    same candidates.db) queries it back via query_db and reads a non-empty result.
    """
    # Cycle 1: stage + promote one candidate into runs/<cycle>/candidates.db.
    client1 = ScriptedClient(
        [fenced("run_python", {"code": PROPOSE_ONE}), fenced("done", {"reason": "staged"})]
    )
    r1 = genver.run(experiment_spec, sandbox_dir, client=client1, cost_cap_usd=1.0)
    assert r1.outcome is genver.GenVerOutcome.PROMOTED

    # Cycle 2 in a sibling sandbox under the SAME cycle dir -> same candidates.db.
    sandbox2 = sandbox_dir.parent / "001"
    import json as _json

    sql = "SELECT sha256, problem FROM candidates"
    captured: dict[str, object] = {}

    class _CaptureClient(ScriptedClient):
        def invoke(self, messages, *, model, max_tokens=4096, response_format=None):  # type: ignore[no-untyped-def]
            resp = super().invoke(
                messages, model=model, max_tokens=max_tokens, response_format=response_format
            )
            # After the query_db turn, the loop appends the observation to the next
            # prompt; capture the most recent observation text from the messages.
            for m in messages:
                if m["role"] == "user" and m["content"].startswith("observation: {"):
                    captured["obs"] = m["content"]
            return resp

    client2 = _CaptureClient([fenced("query_db", {"sql": sql}), fenced("done", {"reason": "read"})])
    genver.run(experiment_spec, sandbox2, client=client2, cost_cap_usd=1.0)

    obs = str(captured.get("obs", ""))
    assert "columns" in obs
    payload = _json.loads(obs[len("observation: ") :])
    assert payload["columns"] == ["sha256", "problem"]
    assert len(payload["rows"]) == 1
    assert payload["rows"][0][1] == str(experiment_spec.simulator_id)


def test_query_db_rejects_non_select(
    experiment_spec: ExperimentSpec, sandbox_dir: Path
) -> None:
    """query_db rejects a non-read statement (defense in depth before the ro connection)."""
    client = ScriptedClient(
        [
            fenced("query_db", {"sql": "DELETE FROM candidates"}),
            fenced("done", {"reason": "done"}),
        ]
    )
    result = genver.run(experiment_spec, sandbox_dir, client=client, cost_cap_usd=1.0)
    # The DELETE was rejected (tool failure), the agent then finished with no candidate.
    assert result.outcome is genver.GenVerOutcome.PROMOTED_NO_CANDIDATES
