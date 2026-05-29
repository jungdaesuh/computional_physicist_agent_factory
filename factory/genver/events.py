# events.py — Genver module event definitions (spec 008 §4.2).
#
# Event suffixes under the factory.genver.* namespace, emitted per turn boundary,
# per tool dispatch, per compaction, per candidate promotion, and on stop_run.
# Spec 014's aggregator registers these at startup; events are no-op when spec 014
# is not wired.

from __future__ import annotations

NAMESPACE: str = "factory.genver"

REGISTERED_EVENTS: tuple[str, ...] = (
    # spec 008 §4.2 — the turn-architecture event set.
    "turn_start",
    "turn_end",
    "tool_call_start",
    "tool_call_end",
    "compaction_attempt",
    "compaction_succeeded",
    "compaction_failed",
    "cold_start_pre_stage",
    "promote_attempt",
    "promote_succeeded",
    "promote_failed",
    "stop_run",
    # Retained aliases for the spec-014 aggregator's cross-module event registry
    # (a turn IS the iteration unit; kept so existing telemetry consumers resolve).
    "iteration_start",
    "iteration_end",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}
