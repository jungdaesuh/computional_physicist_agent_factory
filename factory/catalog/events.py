# events.py — Catalog module telemetry event definitions (spec 004 §5.4 / §5.5 step 7).
#
# Every catalog state-change writes a structured event to the active cycle's
# runs/<cycle-id>/cycle.jsonl under module=catalog. The actual sink is the shared
# telemetry emitter (factory.telemetry); it is a NO-OP until the state machine binds an
# emitter for the cycle, so emitting here is always safe and never raises for a missing
# sink (spec 004 soft dependency on spec 014). Catalog onboarding runs outside any cycle,
# so `entry_onboarded` is typically a no-op at emit time and exists for the operator's
# durable cycle log when onboarding is driven inside a bound context.
#
# Event suffixes must be registered in REGISTERED_EVENTS (the telemetry registry
# validates this) and are emitted under the NAMESPACE-qualified name.

from __future__ import annotations

import logging
from typing import Any

from factory.telemetry import emit

logger = logging.getLogger("factory.catalog.events")

NAMESPACE: str = "factory.catalog"

# Qualified names are NAMESPACE.<suffix>.
EVENT_SMOKE_TEST_PASSED: str = f"{NAMESPACE}.smoke_test_passed"
EVENT_SMOKE_TEST_FAILED: str = f"{NAMESPACE}.smoke_test_failed"
EVENT_ENTRY_ONBOARDED: str = f"{NAMESPACE}.entry_onboarded"

REGISTERED_EVENTS: tuple[str, ...] = (
    "smoke_test_passed",
    "smoke_test_failed",
    "entry_onboarded",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}


def emit_event(event: str, payload: dict[str, Any]) -> None:
    """Emit a structured catalog telemetry event (no-op when no emitter is bound).

    Delegates to the shared telemetry emitter; a missing sink degrades to a no-op so the
    onboarding path keeps working without observability (spec 004 soft dependency on
    spec 014).
    """
    emit(event, payload)


__all__ = [
    "EVENT_ENTRY_ONBOARDED",
    "EVENT_SMOKE_TEST_FAILED",
    "EVENT_SMOKE_TEST_PASSED",
    "NAMESPACE",
    "PAYLOAD_SCHEMAS",
    "REGISTERED_EVENTS",
    "emit_event",
]
