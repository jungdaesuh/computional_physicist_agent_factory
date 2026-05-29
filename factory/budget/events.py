# events.py — Budget module telemetry events (spec 013 §LOCAL DEBUG / §5.4 / §5.5).
#
# The Budget Tracker is an integrity boundary (real money), so every cap warning,
# cap breach, aggregate halt, and daily-window reset writes a structured event to
# the active cycle's runs/<cycle-id>/cycle.jsonl under module=budget. The actual
# sink is the shared telemetry emitter (factory.telemetry), which is a NO-OP until
# the state machine binds an emitter for the cycle — so emitting here is always safe
# and never raises for a missing sink (spec 013 soft-dependency on spec 014).
#
# Event suffixes must be registered in REGISTERED_EVENTS (the telemetry registry
# validates this) and are emitted under the NAMESPACE-qualified name.

from __future__ import annotations

import logging
from typing import Any

from factory.telemetry import emit
from factory.telemetry.api import EventLevel

logger = logging.getLogger("factory.budget.events")

NAMESPACE: str = "factory.budget"

# Qualified names are NAMESPACE.<suffix>.
EVENT_CAP_WARNING: str = f"{NAMESPACE}.cap_warning"
EVENT_CAP_EXHAUSTED: str = f"{NAMESPACE}.cap_exhausted"
EVENT_AGGREGATE_HALT: str = f"{NAMESPACE}.aggregate_halt"
EVENT_DAY_RESET: str = f"{NAMESPACE}.day_reset"

REGISTERED_EVENTS: tuple[str, ...] = (
    "cap_warning",
    "cap_exhausted",
    "aggregate_halt",
    "day_reset",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}


def emit_event(event: str, payload: dict[str, Any], level: EventLevel = "info") -> None:
    """Emit a structured budget telemetry event (no-op when no emitter is bound).

    Delegates to the shared telemetry emitter; a missing sink degrades to a no-op so
    the cost-enforcement path keeps working without observability (spec 013 soft
    dependency on spec 014). The emitter swallows taxonomy/schema errors itself, so a
    mistyped event never breaks the enforcement path.
    """
    emit(event, payload, level=level)


__all__ = [
    "EVENT_AGGREGATE_HALT",
    "EVENT_CAP_EXHAUSTED",
    "EVENT_CAP_WARNING",
    "EVENT_DAY_RESET",
    "NAMESPACE",
    "PAYLOAD_SCHEMAS",
    "REGISTERED_EVENTS",
    "emit_event",
]
