# events.py — Fidelity module event definitions (spec 017 §5.4)
#
# Declares the `factory.fidelity.*` telemetry suffixes the dispatching scheduler
# emits per tier transition. The telemetry EventRegistry.build() (spec 014) imports
# this module's NAMESPACE + REGISTERED_EVENTS to validate emits.
#
# Wiring (W5 closed): `factory.fidelity` is registered in telemetry's KNOWN_NAMESPACES
# (spec 014 / spec 017 amendment), so the dispatching scheduler's per-tier emits are
# validated against REGISTERED_EVENTS below and recorded to cycle.jsonl rather than
# resolving to the unknown-namespace no-op. EventRegistry.build() imports NAMESPACE +
# REGISTERED_EVENTS at telemetry startup; an emit of an unlisted suffix raises the
# taxonomy violation loudly, exactly as for every other registered namespace.

from __future__ import annotations

NAMESPACE: str = "factory.fidelity"

REGISTERED_EVENTS: tuple[str, ...] = (
    "tier_started",
    "tier_promoted",
    "tier_killed",
    "ladder_complete",
    "ladder_warning",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}


__all__ = ["NAMESPACE", "PAYLOAD_SCHEMAS", "REGISTERED_EVENTS"]
