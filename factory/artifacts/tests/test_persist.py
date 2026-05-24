# test_persist.py — Atomic write + verify-on-read integrity boundary tests
#
# Proves the durability/tamper-evidence guarantees of write_artifact_atomic and
# load_artifact_verified: a verified round-trip works, and a tampered, truncated,
# or wrong-type file is never returned as an authentic artifact.

from __future__ import annotations

from pathlib import Path

import pytest

from factory.artifacts.api import (
    ArtifactProvenanceMismatch,
    ArtifactValidationError,
    EvidenceLedgerEntry,
    GapCandidate,
    load_artifact_verified,
    write_artifact_atomic,
)


def test_write_then_load_round_trips_and_verifies(tmp_path: Path) -> None:
    """A written artifact loads back identical and passes verification."""
    entry = EvidenceLedgerEntry.from_fixture("typical")

    digest = write_artifact_atomic(tmp_path, entry)

    assert digest == entry.provenance_hash
    written = tmp_path / f"{digest}.json"
    assert written.exists()

    loaded = load_artifact_verified(written, EvidenceLedgerEntry)
    assert loaded.provenance_hash == entry.provenance_hash
    assert loaded.compute_hash() == entry.compute_hash()


def test_write_leaves_no_temp_files(tmp_path: Path) -> None:
    """Only the canonical file remains; the temp dir/file is cleaned up."""
    entry = EvidenceLedgerEntry.from_fixture("typical")
    write_artifact_atomic(tmp_path, entry)

    children = sorted(p.name for p in tmp_path.iterdir())
    assert children == [f"{entry.provenance_hash}.json"]


def test_load_rejects_tampered_content_as_inauthentic(tmp_path: Path) -> None:
    """A file whose content was changed (stale hash left in place) raises loudly.

    This is the core tamper-evidence guarantee: the bytes were edited but the
    provenance_hash was not, so recomputation must diverge and refuse the read.
    """
    entry = EvidenceLedgerEntry.from_fixture("typical")
    digest = write_artifact_atomic(tmp_path, entry)
    path = tmp_path / f"{digest}.json"

    tampered = path.read_text().replace('"HYP-001"', '"HYP-TAMPERED"')
    assert tampered != path.read_text()
    path.write_text(tampered)

    with pytest.raises(ArtifactProvenanceMismatch):
        load_artifact_verified(path, EvidenceLedgerEntry)


def test_load_rejects_half_written_file(tmp_path: Path) -> None:
    """A truncated artifact (crash mid-write simulated) is never read as authentic."""
    entry = EvidenceLedgerEntry.from_fixture("typical")
    digest = write_artifact_atomic(tmp_path, entry)
    path = tmp_path / f"{digest}.json"

    full = path.read_bytes()
    path.write_bytes(full[: len(full) // 2])

    with pytest.raises(ArtifactValidationError):
        load_artifact_verified(path, EvidenceLedgerEntry)


def test_load_rejects_wrong_artifact_type(tmp_path: Path) -> None:
    """Requesting the wrong type for a genuine artifact raises rather than mis-parsing."""
    entry = EvidenceLedgerEntry.from_fixture("typical")
    digest = write_artifact_atomic(tmp_path, entry)
    path = tmp_path / f"{digest}.json"

    with pytest.raises(ArtifactValidationError):
        load_artifact_verified(path, GapCandidate)


def test_load_missing_file_raises(tmp_path: Path) -> None:
    """Loading a path that does not exist is a loud validation error, not a crash."""
    with pytest.raises(ArtifactValidationError):
        load_artifact_verified(tmp_path / "deadbeef.json", EvidenceLedgerEntry)


def test_write_refuses_artifact_with_mismatched_hash(tmp_path: Path) -> None:
    """An artifact whose declared hash does not match its content is never persisted."""
    entry = EvidenceLedgerEntry.from_fixture("typical")
    # Construct an inconsistent artifact: content changed, stale hash retained.
    bad = entry.model_copy(update={"terminal_state": "terminate_falsified"})

    with pytest.raises(ArtifactProvenanceMismatch):
        write_artifact_atomic(tmp_path, bad)

    assert list(tmp_path.iterdir()) == []
