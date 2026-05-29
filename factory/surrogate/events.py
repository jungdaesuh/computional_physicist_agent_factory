# events.py — Surrogate module telemetry events (spec 010 §LOCAL DEBUG; runbook §3).
#
# Every prediction / training / escalation writes a structured event to the active
# cycle's runs/<cycle-id>/cycle.jsonl under module=surrogate. The actual sink is the
# shared telemetry emitter (factory.telemetry), which is a NO-OP until the state
# machine binds an emitter for the cycle — so emitting here is always safe and never
# raises for a missing sink (soft-dependency contract). The full emitter wiring at
# the cycle boundary is owned by the telemetry/state-machine wave (W5).
#
# Event suffixes must be registered in REGISTERED_EVENTS (the telemetry registry
# validates this) and are emitted under the NAMESPACE-qualified name.

from __future__ import annotations

import logging
from typing import Any

from factory.telemetry import emit

logger = logging.getLogger("factory.surrogate.events")

NAMESPACE: str = "factory.surrogate"

# Suffixes (spec 010 §LOCAL DEBUG / runbook §3). Qualified names are NAMESPACE.<suffix>.
EVENT_TRAINED: str = f"{NAMESPACE}.trained"
EVENT_PREDICT: str = f"{NAMESPACE}.predict"
EVENT_ESCALATION: str = f"{NAMESPACE}.escalation"

REGISTERED_EVENTS: tuple[str, ...] = (
    "trained",
    "predict",
    "escalation",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}


def emit_event(event: str, payload: dict[str, Any]) -> None:
    """Emit a structured surrogate telemetry event (no-op when no emitter is bound).

    Delegates to the shared telemetry emitter; a missing sink degrades to a no-op so
    the surrogate path keeps working without observability (spec 010 soft dependency
    on spec 014).
    """
    emit(event, payload)


__all__ = [
    "EVENT_ESCALATION",
    "EVENT_PREDICT",
    "EVENT_TRAINED",
    "NAMESPACE",
    "PAYLOAD_SCHEMAS",
    "REGISTERED_EVENTS",
    "emit_event",
]
