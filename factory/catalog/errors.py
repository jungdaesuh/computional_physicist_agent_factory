# errors.py — Module-specific errors for catalog
#
# Defines the exception hierarchy for catalog. All exceptions inherit from the
# CANONICAL factory.artifacts.FactoryError (single root) so the state machine and
# telemetry pipeline's `except FactoryError` dispatch catches catalog errors. A
# locally re-declared FactoryError would be a distinct class and silently escape
# that dispatch (the SSOT integrity defect G-03).

from factory.artifacts import FactoryError


class CatalogError(FactoryError):
    """Base exception for the catalog module."""

    pass


class ManifestValidationError(CatalogError):
    """Raised when manifest validation fails."""

    pass


class StaleMaintenanceSignal(ManifestValidationError):
    """Raised when a manifest's upstream is stale beyond the §5.1 recency bound.

    A last_commit_date older than the maintenance-recency window (relative to the
    manifest's last_observed_at) with NO latest_stable_tag fails onboarding loudly.
    Subtypes ManifestValidationError so the existing `except ManifestValidationError`
    onboarding-rejection dispatch (spec 004 §6) still catches a stale entry.
    """

    pass


class OnboardingNotApproved(CatalogError):
    """Raised when a human-gated onboard() finds no standing approval for the manifest.

    The §5.4/§5.9 human gate: when a catalog is constructed with
    ``require_human_approval=True`` (the live Phase-B/C onboarding path), ``onboard``
    consults the content-addressed onboarding-decision ledger for the candidate's
    ``manifest_hash`` BEFORE persisting the entry ACTIVE. If the latest standing
    decision is absent or is a ``reject``, activation is refused loudly and the entry
    is never written. A standing ``approve`` for the exact manifest content is the
    only state that lets onboarding proceed. This is an integrity boundary: an
    un-approved or rejected simulator must never reach ACTIVE.
    """

    pass


class OnboardingDecisionLedgerCorrupted(CatalogError):
    """Raised when a persisted onboarding-decision line fails verify-on-read.

    The decision ledger is content-addressed (each line carries the SHA-256 of its
    canonical-JSON body). A recomputed-hash mismatch means the audit record was
    tampered with or truncated; this is an integrity boundary, so it raises loudly
    rather than skipping the poisoned line.
    """

    pass


class CatalogLicenseViolation(CatalogError):
    """Raised when simulator dependency graph contains license violations."""

    pass


class ContainerBuildFailed(CatalogError):
    """Raised when container image build fails."""

    pass


class SmokeTestFailed(CatalogError):
    """Raised when the container smoke test fails or residuals exceed tolerance."""

    pass


class EntryQuarantined(CatalogError):
    """Raised when trying to retrieve/use a quarantined simulator entry."""

    pass


class ManifestRegistryDrift(CatalogError):
    """Raised when the registry database index drifts from manifest files on disk."""

    pass


class CatalogLookupError(CatalogError):
    """Raised when looking up a non-existent simulator entry in the catalog."""

    pass
