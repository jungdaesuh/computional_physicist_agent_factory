# migration.py — Typed JSON Artifact schema version migration utilities
#
# This file implements the version migration pipeline for typed JSON artifacts.
# Migration is keyed on the envelope `schema_version` field and steps an older
# payload forward one version at a time (v1 -> v2 -> ... -> current).
#
# Invariant: every field a migration ADDS or DEFAULTS must be excluded from the
# content hash (_HASH_EXCLUDED_FIELDS in core.py). A genuine older artifact was
# hashed by its original producer over its original field set; if migration
# perturbed a hashed field, that artifact would fail verify_self() and read as
# corrupt. Today the only migration-introduced field is `surprise_bits` (hash
# excluded), so a v1 EvidenceLedgerEntry round-trips and verifies after migration.
#
# Use cases:
# 1. Defaulting surprise_bits on a pre-surprise (v1) EvidenceLedgerEntry.
# 2. Normalizing legacy GapCandidate.gap_type names to their current form.

from __future__ import annotations

import logging
from collections.abc import Mapping

logger = logging.getLogger("factory.artifacts.migration")

# Highest envelope schema version this code writes/understands. A payload with no
# `schema_version` key predates the field and is treated as version 1.
CURRENT_ARTIFACT_SCHEMA_VERSION = 2


def _migrate_v1_to_v2(artifact_type: str, data: dict[str, object]) -> None:
    """Apply the v1 -> v2 transforms in place (no hashed field may change)."""
    if artifact_type == "EvidenceLedgerEntry":
        # surprise_bits was added in v2; it is post-hoc mutable, hash-excluded metadata.
        if "surprise_bits" not in data:
            data["surprise_bits"] = None
            logger.info("Added default surprise_bits to EvidenceLedgerEntry (v1->v2).")
    elif artifact_type == "GapCandidate" and data.get("gap_type") == "methodology":
        data["gap_type"] = "methodology_transfer"
        logger.info("Normalized GapCandidate gap_type to methodology_transfer (v1->v2).")


# Ordered migration steps, indexed by the source version they upgrade FROM.
_MIGRATION_STEPS = {1: _migrate_v1_to_v2}


def migrate_artifact_json(data: Mapping[str, object]) -> dict[str, object]:
    """Migrate raw JSON artifact data forward to the current schema version.

    Steps the payload one version at a time starting from its declared
    `schema_version` (absent => 1) and stamps the final version on the result.
    Returns a new dict; the input mapping is not mutated.

    Args:
        data: The raw JSON representation of an artifact.

    Returns:
        The migrated dictionary conforming to the latest Pydantic schemas.
    """
    logger.debug("migrate_artifact_json called")

    migrated = dict(data)

    artifact_type = migrated.get("artifact_type")
    if not isinstance(artifact_type, str) or not artifact_type:
        # Not an identifiable artifact envelope; pass through untouched.
        return migrated

    raw_version = migrated.get("schema_version", 1)
    version = raw_version if isinstance(raw_version, int) else 1

    while version < CURRENT_ARTIFACT_SCHEMA_VERSION:
        step = _MIGRATION_STEPS.get(version)
        if step is None:
            break
        step(artifact_type, migrated)
        version += 1

    migrated["schema_version"] = max(version, CURRENT_ARTIFACT_SCHEMA_VERSION)
    return migrated
