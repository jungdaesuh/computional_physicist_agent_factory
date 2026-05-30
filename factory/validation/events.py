# events.py — Validation module event definitions (spec 009 §5.10, runbook §2.2).
#
# Telemetry event suffixes the portfolio emits (graceful no-op if telemetry is
# unavailable). Per-check traces are written to
# runs/<cycle>/validation/<candidate>/portfolio.jsonl by the orchestrator.

from __future__ import annotations

from typing import Any

from factory.telemetry import EventLevel, emit

NAMESPACE: str = "factory.validation"

# Qualified names are NAMESPACE.<suffix>.
#
# `domain_coverage_missing` is the LOUD signal `verify_domain_coverage` emits, once
# per active domain that has NO cross-validatable observable (SPEC §8: such a domain
# is reweighted toward refinement/symmetry by the per-hypothesis G4 portfolio, never
# hard-failed — the event makes the scope-level gap auditable rather than silent).
# Payload: {domain, reason ("absent_from_catalog"|"single_simulator"), allowed_domains,
# covered_domains, catalog_version_hash}.
EVENT_DOMAIN_COVERAGE_MISSING: str = f"{NAMESPACE}.domain_coverage_missing"

REGISTERED_EVENTS: tuple[str, ...] = (
    "portfolio_passed",
    "portfolio_failed",
    "portfolio_inconclusive",
    "holdout_leak_detected",
    "check_completed",
    "domain_coverage_missing",
)

PAYLOAD_SCHEMAS: dict[str, type] = {}


def emit_event(event: str, payload: dict[str, Any], *, level: EventLevel = "info") -> None:
    """Emit a structured validation telemetry event (no-op when no emitter is bound).

    Delegates to the shared telemetry emitter; a missing sink degrades to a no-op so
    the validation path keeps working without observability (spec 009 soft dependency
    on spec 014).
    """
    emit(event, payload, level=level)
