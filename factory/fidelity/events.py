# events.py — Fidelity module event definitions (spec 017 §5.4)
#
# Declares the `factory.fidelity.*` telemetry suffixes the dispatching scheduler
# emits per tier transition. The telemetry EventRegistry.build() (spec 014) imports
# this module's NAMESPACE + REGISTERED_EVENTS to validate emits.
#
# Wiring note (W5): `factory.fidelity` is not yet in telemetry's KNOWN_NAMESPACES
# (spec 014 closes the namespace axis at code-review time via an ARCHITECTURE.md
# amendment, like `factory.strategy` in spec 016). Until W5 adds `factory.fidelity`
# to KNOWN_NAMESPACES, the scheduler's emits resolve to a no-op through the module-
# global `factory.telemetry.emit` (it catches the unknown-namespace taxonomy error
# and logs it rather than raising — callers never break on a missing sink). This
# registry is therefore correct-but-dormant by design; no scheduler change is needed
# when W5 opens the namespace.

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
