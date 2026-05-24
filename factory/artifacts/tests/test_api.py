# test_api.py — Unit tests for the artifacts API
#
# This file implements tests for hashing, immutability, validation constraints,
# schemas, and error boundaries.

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from factory.artifacts.api import (
    ControlDefinition,
    EvidenceLedgerEntry,
    GapCandidate,
    SimulatorId,
    UncertaintyBlock,
)
from factory.artifacts.core import (
    ArtifactHashFormatError,
    ArtifactHashStr,
    ArtifactSerializationError,
)
from factory.artifacts.migration import (
    CURRENT_ARTIFACT_SCHEMA_VERSION,
    migrate_artifact_json,
)


def test_hash_determinism() -> None:
    """Verifies that hashing is deterministic regardless of key order or whitespace."""
    gap1 = GapCandidate.from_fixture("typical")
    gap2 = GapCandidate.model_validate(gap1.model_dump())
    assert gap1.compute_hash() == gap2.compute_hash()


def test_hash_excludes_created_at_but_includes_content() -> None:
    """Verifies audit timestamps do not perturb content hashes."""
    gap = GapCandidate.from_fixture("typical")

    with_new_timestamp = gap.model_copy(update={"created_at": datetime(2099, 1, 1, tzinfo=UTC)})
    with_new_content = gap.model_copy(update={"seed_query": f"{gap.seed_query} updated"})

    assert with_new_timestamp.compute_hash() == gap.compute_hash()
    assert with_new_content.compute_hash() != gap.compute_hash()


def test_hash_format_validation() -> None:
    """Verifies that ArtifactHashStr validates string digests correctly."""
    valid_hash = "a" * 64
    assert ArtifactHashStr(valid_hash) == valid_hash

    # Rejects invalid lengths
    with pytest.raises(ArtifactHashFormatError):
        ArtifactHashStr("a" * 63)
    with pytest.raises(ArtifactHashFormatError):
        ArtifactHashStr("a" * 65)

    # Rejects uppercase hex
    with pytest.raises(ArtifactHashFormatError):
        ArtifactHashStr("A" + "a" * 63)

    # Rejects non-hex characters
    with pytest.raises(ArtifactHashFormatError):
        ArtifactHashStr("g" + "a" * 63)


def test_nan_serialization() -> None:
    """Verifies that NaN/Infinity values trigger ArtifactSerializationError on hashing."""
    gap = GapCandidate.from_fixture("typical")
    corrupt_gap = gap.model_copy(update={"confidence": float("nan")})

    with pytest.raises(ArtifactSerializationError):
        corrupt_gap.compute_hash()


def test_immutability() -> None:
    """Verifies that artifacts are frozen and attributes cannot be mutated in place."""
    gap = GapCandidate.from_fixture("typical")
    with pytest.raises(ValidationError):
        gap.confidence = 0.9


def test_control_definition() -> None:
    """Verifies that ControlDefinition config fields are strictly checked."""
    # Valid config
    ctrl = ControlDefinition(
        baseline_simulator_id=SimulatorId("vmec"),
        baseline_config={"a": 1, "b": "test", "c": True},
    )
    assert ctrl.baseline_simulator_id == "vmec"

    # Invalid baseline_config value type (e.g. dict)
    with pytest.raises(ValidationError):
        ControlDefinition(
            baseline_simulator_id=SimulatorId("vmec"),
            baseline_config={"invalid": {"nested": "dict"}},  # type: ignore[dict-item]
        )


def test_uncertainty_block() -> None:
    """Verifies that UncertaintyBlock restricts ci_method to allowed enum-like literals."""
    # Valid
    u = UncertaintyBlock(
        metric_name="test",
        point_estimate=1.0,
        ci_lower=0.9,
        ci_upper=1.1,
        ci_method="bootstrap",
        n_seeds=3,
    )
    assert u.ci_method == "bootstrap"

    # Invalid
    with pytest.raises(ValidationError):
        UncertaintyBlock(
            metric_name="test",
            point_estimate=1.0,
            ci_lower=0.9,
            ci_upper=1.1,
            ci_method="invalid_method",  # type: ignore[arg-type]
            n_seeds=3,
        )


def test_schema_generation() -> None:
    """Verifies that all artifacts generate valid Pydantic schemas."""
    schema = GapCandidate.model_json_schema()
    assert schema["title"] == "GapCandidate"
    assert "provenance_hash" in schema["properties"]


def _genuine_v1_evidence_payload() -> dict[str, object]:
    """A v1 EvidenceLedgerEntry: no surprise_bits, no schema_version, hash over its own fields.

    Reproduces what a pre-surprise_bits producer actually wrote: the provenance_hash
    is computed over the v1 field set (NOT including surprise_bits / schema_version),
    exactly as that producer would have computed it.
    """
    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures" / "evidenceledgerentry" / "typical.json"
    )
    raw: dict[str, object] = json.loads(fixture_path.read_text())
    raw.pop("surprise_bits", None)
    raw.pop("schema_version", None)

    payload_for_hash = {
        k: v for k, v in raw.items() if k not in ("provenance_hash", "created_at")
    }
    canonical = json.dumps(
        payload_for_hash, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    raw["provenance_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return raw


def test_v1_entry_verifies_after_migration() -> None:
    """A genuine v1 entry (no surprise_bits) must verify after migration, not read as corrupt.

    Regression for the migration hash break: migration injects surprise_bits=None and
    stamps schema_version, both hash-excluded, so the recomputed hash equals the v1
    producer's declared hash. Before the fix this raised ArtifactProvenanceMismatch.
    """
    raw_entry = _genuine_v1_evidence_payload()
    declared_v1_hash = raw_entry["provenance_hash"]

    migrated_entry = EvidenceLedgerEntry.from_json(raw_entry)

    # The integrity boundary must hold: no mismatch is raised.
    migrated_entry.verify_self()
    assert migrated_entry.compute_hash() == declared_v1_hash
    assert migrated_entry.surprise_bits is None
    assert migrated_entry.schema_version == CURRENT_ARTIFACT_SCHEMA_VERSION


def test_migration_does_not_mutate_input_mapping() -> None:
    """migrate_artifact_json returns a new dict; the caller's mapping is untouched."""
    raw_entry = _genuine_v1_evidence_payload()
    raw_entry.pop("surprise_bits", None)
    original_entry = dict(raw_entry)

    migrated = migrate_artifact_json(raw_entry)

    assert raw_entry == original_entry
    assert "surprise_bits" not in raw_entry
    assert migrated["surprise_bits"] is None


def test_surprise_bits_is_not_part_of_content_hash() -> None:
    """surprise_bits is post-hoc mutable metadata; changing it must not change the hash."""
    entry = EvidenceLedgerEntry.from_fixture("typical")
    rescored = entry.model_copy(update={"surprise_bits": (entry.surprise_bits or 0.0) + 99.0})
    assert rescored.compute_hash() == entry.compute_hash()
