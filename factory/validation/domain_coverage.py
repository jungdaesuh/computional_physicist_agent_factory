# domain_coverage.py — Per-active-domain cross-simulator coverage invariant (SPEC §8, §11).
#
# SPEC §11 Phase B requires cross-simulator validation enabled for ≥1 observable in
# each active domain. `Catalog.cross_simulator_coverage()` MEASURES that predicate;
# this module AUDITS it once per cycle: an operational domain
# (`DomainScope.allowed_domains`) with NO cross-validatable observable is FLAGGED
# LOUD (a `domain_coverage_missing` telemetry event + a populated `CheckOutcome`) — it
# is NEVER hard-failed/blocked and NEVER silently passed. The audit does NOT itself
# reweight: per SPEC §8 ("When cross-simulator validation is unavailable for an
# observable, the portfolio is reweighted toward refinement and symmetry") the
# per-hypothesis G4 portfolio reweights on its own (`ValidationResult.
# reweighted_for_missing_cross_sim`); this module makes the SCOPE-level gap auditable
# instead of silent. The production consumer is `run_live_cycle` (operator), which calls
# it as a per-cycle precondition; the typed `DomainCoverageReport` also exposes the
# per-domain coverage map so the C5 expansion scheduler (the `min_cross_sim_observables`
# criterion) reads the same SSOT measurement rather than re-deriving it.

from __future__ import annotations

from dataclasses import dataclass

from factory.artifacts import CheckId, CheckOutcome
from factory.artifacts.specifications import DomainScope
from factory.catalog import Catalog
from factory.catalog.api import DomainName, ObservableName
from factory.validation.checks.common import DetailValue, make_outcome
from factory.validation.events import EVENT_DOMAIN_COVERAGE_MISSING, emit_event


@dataclass(frozen=True)
class DomainCoverageReport:
    """The per-active-domain cross-simulator coverage verdict for a `DomainScope`.

    `coverage` is the SSOT measurement straight from `Catalog.cross_simulator_coverage()`,
    intersected to the scope's allowed domains: ``{domain -> cross-validatable
    observables}`` for every allowed domain that HAS coverage (the C5 expansion
    scheduler reads this map). `uncovered_domains` is the sorted tuple of allowed
    domains with NO cross-validatable observable — flagged, reweighted, never blocked.
    `absent_domains` ⊆ `uncovered_domains` are the allowed domains the catalog hosts no
    active entry for at all (an onboarding gap, distinct from a single-simulator
    catalog-growth gap). `fully_covered` is True iff every allowed domain is covered.
    """

    coverage: dict[DomainName, tuple[ObservableName, ...]]
    uncovered_domains: tuple[DomainName, ...]
    absent_domains: tuple[DomainName, ...]
    catalog_version_hash: str
    outcome: CheckOutcome

    @property
    def fully_covered(self) -> bool:
        """True when no allowed domain lacks a cross-validatable observable."""
        return not self.uncovered_domains


def verify_domain_coverage(catalog: Catalog, domain_scope: DomainScope) -> DomainCoverageReport:
    """Flag (don't block) any allowed domain with no cross-validatable observable.

    Consumes `Catalog.cross_simulator_coverage()` (the SPEC §11 SSOT predicate) and
    reconciles `domain_scope.allowed_domains` against both that coverage map and
    `Catalog.active_domains()` (what the catalog actually hosts). For each allowed
    domain WITHOUT a cross-validatable observable it emits one LOUD
    `factory.validation.domain_coverage_missing` event (level ``warn``) and records the
    gap in the returned `CheckOutcome.details`. The audit never blocks and never silently
    passes: the returned outcome is a non-blocking pass-with-flag (``passed=True``,
    ``skipped`` reflects whether any gap exists), never FAIL — per SPEC §8 the
    per-hypothesis G4 portfolio reweights toward refinement/symmetry independently
    (`ValidationResult.reweighted_for_missing_cross_sim`); this call only makes the
    scope-level gap auditable. Returns the full typed report (coverage map for T3, the
    uncovered/absent domain lists, and the outcome).
    """
    full_coverage = catalog.cross_simulator_coverage()
    hosted_domains = catalog.active_domains()
    version_hash = catalog.version_hash()

    allowed = tuple(domain_scope.allowed_domains)
    covered = {domain: full_coverage[domain] for domain in allowed if domain in full_coverage}
    uncovered = tuple(sorted(domain for domain in allowed if domain not in full_coverage))
    absent = tuple(d for d in uncovered if d not in hosted_domains)

    for domain in uncovered:
        emit_event(
            EVENT_DOMAIN_COVERAGE_MISSING,
            {
                "domain": domain,
                "reason": "absent_from_catalog" if domain in absent else "single_simulator",
                "allowed_domains": list(allowed),
                "covered_domains": sorted(covered),
                "catalog_version_hash": version_hash,
            },
            level="warn",
        )

    details: dict[str, DetailValue] = {
        "allowed_domain_count": len(allowed),
        "covered_domain_count": len(covered),
        "uncovered_domains": ",".join(uncovered),
        "absent_domains": ",".join(absent),
        "catalog_version_hash": version_hash,
    }
    if uncovered:
        details["reweight_reason"] = "cross_simulator_unavailable_reweight_refinement_symmetry"

    outcome = make_outcome(
        check_id=CheckId.CROSS_SIMULATOR,
        passed=True,
        skipped=bool(uncovered),
        skipped_reason="cross_simulator_coverage_incomplete_reweighted" if uncovered else None,
        duration_seconds=0.0,
        details=details,
        rationale=(
            "cross-simulator coverage incomplete for "
            f"{len(uncovered)} active domain(s); reweighted per SPEC §8 (not blocked)"
        )
        if uncovered
        else None,
    )
    return DomainCoverageReport(
        coverage=covered,
        uncovered_domains=uncovered,
        absent_domains=absent,
        catalog_version_hash=version_hash,
        outcome=outcome,
    )


__all__ = ["DomainCoverageReport", "verify_domain_coverage"]
