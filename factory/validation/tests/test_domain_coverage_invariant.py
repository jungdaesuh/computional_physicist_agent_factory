# test_domain_coverage_invariant.py — Per-active-domain cross-sim coverage (SPEC §8, §11).
#
# `Catalog.cross_simulator_coverage()` MEASURES the SPEC §11 predicate "≥1 cross-
# validatable observable per active domain"; `verify_domain_coverage` ENFORCES it as
# SPEC §8 prescribes: an allowed domain with NO cross-validatable observable is FLAGGED
# LOUD (a `factory.validation.domain_coverage_missing` event + a populated
# CheckOutcome) and REWEIGHTED, never hard-failed and never silently passed. These
# tests pin both halves of that contract against the REAL seeded catalog.

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts.specifications import DomainScope
from factory.catalog import Catalog
from factory.catalog.build import MockContainerRuntime
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.telemetry.api import EventRegistry, TelemetryEmitter, set_active_emitter
from factory.validation import verify_domain_coverage
from factory.validation.events import EVENT_DOMAIN_COVERAGE_MISSING

_LICENSE_DB = Path("factory/catalog/data")
# The three domains the six shipped manifests seed, each with a bidirectional
# cross-simulator equivalence pair on one shared observable.
_SEEDED_DOMAINS: tuple[str, ...] = ("classical-dynamics", "plasma-fieldline", "quantum-1d")


def _seed_real_catalog(tmp_path: Path) -> Catalog:
    """Onboard the six shipped manifests into a file-backed registry with REAL smoke."""
    catalog = Catalog(
        registry_path=tmp_path / "catalog" / "registry.sqlite",
        manifest_root=tmp_path / "catalog" / "manifests",
        license_db_path=_LICENSE_DB,
        builder_backend="mock",
        mock_mode=False,
        container_runtime=MockContainerRuntime(),
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )
    catalog.onboard_shipped_manifests()
    return catalog


def _scope(*allowed_domains: str) -> DomainScope:
    """A DomainScope whose `allowed_domains` is the operational coverage axis under test."""
    return DomainScope(
        artifact_type="DomainScope",
        created_at=datetime(2026, 5, 30, tzinfo=UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        allowed_domains=allowed_domains,
        allowed_simulator_ids=(),
        expansion_criteria=(),
    )


def test_all_seeded_domains_have_coverage(tmp_path: Path) -> None:
    """Every one of the three real seeded domains is cross-validatable (no flag).

    The shipped catalog pairs two simulators per domain on a shared observable, so a
    scope spanning all three seeded domains is fully covered: no domain is flagged,
    the report's coverage map carries one cross-validatable observable per domain, and
    the outcome is a clean (non-skipped, passed) pass."""
    catalog = _seed_real_catalog(tmp_path)
    report = verify_domain_coverage(catalog, _scope(*_SEEDED_DOMAINS))

    assert report.fully_covered is True
    assert report.uncovered_domains == ()
    assert report.absent_domains == ()
    assert set(report.coverage) == set(_SEEDED_DOMAINS)
    for observables in report.coverage.values():
        assert len(observables) >= 1
    assert report.outcome.passed is True
    assert report.outcome.skipped is False


def test_active_domain_without_coverage_is_flagged(tmp_path: Path) -> None:
    """An allowed domain with no cross-validatable observable is flagged + reweighted.

    A scope that allows a domain the catalog cannot cross-validate ("astrophysics-mhd",
    onboarded by no manifest) must: (1) emit one LOUD domain_coverage_missing event,
    (2) record the gap in the outcome details, and (3) STILL pass (reweight, not block)
    per SPEC §8 — never a FAIL, never a silent pass. The genuinely covered domain in
    the same scope is unaffected."""
    catalog = _seed_real_catalog(tmp_path)
    scope = _scope("classical-dynamics", "astrophysics-mhd")

    cycle_dir = tmp_path / "runs" / "cyc-coverage"
    emitter = TelemetryEmitter(cycle_dir, EventRegistry.build(), cycle_id="cyc-coverage")
    set_active_emitter(emitter)
    try:
        report = verify_domain_coverage(catalog, scope)
    finally:
        set_active_emitter(None)

    # The uncovered domain is flagged; the covered one is not.
    assert report.uncovered_domains == ("astrophysics-mhd",)
    assert report.absent_domains == ("astrophysics-mhd",)
    assert "classical-dynamics" in report.coverage
    assert "astrophysics-mhd" not in report.coverage

    # Reweight, never block: the outcome passes but is marked skipped-with-reason.
    assert report.outcome.passed is True
    assert report.outcome.skipped is True
    assert report.outcome.details["uncovered_domains"] == "astrophysics-mhd"

    # Exactly one LOUD event was emitted for the uncovered domain.
    events = [
        json.loads(line)
        for line in (cycle_dir / "cycle.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    flagged = [e for e in events if e["event"] == EVENT_DOMAIN_COVERAGE_MISSING]
    assert len(flagged) == 1
    assert flagged[0]["payload"]["domain"] == "astrophysics-mhd"
    assert flagged[0]["payload"]["reason"] == "absent_from_catalog"
