# events.py — Writer module event definitions (spec 011, LOCAL_DEBUG line 26).
#
# Every write emits, in order: bundle_assembled, section_drafted (one per section),
# audit_passed or audit_failed, and report_emitted. The namespace is registered in
# telemetry.KNOWN_NAMESPACES; these suffixes are what the TelemetryEmitter validates
# a writer event against (an unregistered suffix raises EventTaxonomyViolation).

from __future__ import annotations

NAMESPACE: str = "factory.writer"

REGISTERED_EVENTS: tuple[str, ...] = (
    "bundle_assembled",
    "section_drafted",
    "audit_passed",
    "audit_failed",
    "report_emitted",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}
