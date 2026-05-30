# events.py — State machine telemetry event suffixes (spec 003 §5).
#
# The EventRegistry (factory.telemetry) imports this module's NAMESPACE +
# REGISTERED_EVENTS at startup; the per-cycle TelemetryEmitter rejects any event
# not listed here. Suffixes are joined to NAMESPACE to form the dotted event name
# written into runs/<cycle-id>/cycle.jsonl.
#
# Use cases:
# 1. Gate transition events written on every state change (gate_enter/gate_exit).
# 2. Terminal cycle event (cycle_complete).
# 3. Operator control mutation recorded against a cycle (control_event).
# 4. C5 program-direction no-consensus signal (spec §5.5).
# 5. C5 measurable-decision telemetry (spec §5.5 / spec 012:677): the decision record was
#    persisted (c5_decision), a saturated gap-cluster was retired (c5_retire), and the
#    DomainScope changed on either axis or the per-hypothesis budget was reset
#    (c5_scope_change).

from __future__ import annotations

NAMESPACE: str = "factory.state_machine"

REGISTERED_EVENTS: tuple[str, ...] = (
    "gate_enter",
    "gate_exit",
    "cycle_complete",
    "control_event",
    "c5_no_consensus",
    "c5_decision",
    "c5_retire",
    "c5_scope_change",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}
