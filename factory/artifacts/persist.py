# persist.py — Atomic, verify-on-read persistence for typed artifacts (SSOT)
#
# Canonical helpers every writer of a content-addressed artifact should use.
# The factory's tamper-evidence guarantee depends on two properties holding
# EVERYWHERE an artifact is written or read:
#
#   1. Atomic write — a reader never observes a half-written file. We write to a
#      temp file in the destination directory, fsync the file, os.replace it into
#      place (atomic on POSIX), then fsync the directory so the rename is durable
#      across a crash. A process kill mid-write leaves the temp file, never a torn
#      artifact at the canonical path.
#
#   2. Verify on read — the declared provenance_hash is recomputed and compared
#      before the bytes are trusted. A tampered file (content changed, stale hash
#      left in place) raises loudly rather than being served as authentic.
#
# These replace the bare open(path,"w").write(model_dump_json()) pattern that the
# operator/state-machine artifact writers used, and are the writer W2-A (the
# state-machine core) imports to persist a cycle's artifacts and MANIFEST.

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

from factory.artifacts.core import (
    ArtifactValidationError,
    _ArtifactBase,
)

logger = logging.getLogger("factory.artifacts.persist")


def write_artifact_atomic(directory: Path, artifact: _ArtifactBase) -> str:
    """Persist a content-addressed artifact to ``directory`` atomically and durably.

    The file is named ``<provenance_hash>.json`` (full 64-char digest — the
    addressable key; truncation invites silent collisions). The artifact is
    integrity-checked before any bytes hit disk, so a record whose declared hash
    does not match its content is never persisted.

    Durability: temp file -> flush -> fsync(file) -> os.replace -> fsync(dir).

    Args:
        directory: Destination directory (created if absent).
        artifact: A frozen artifact carrying a valid ``provenance_hash``.

    Returns:
        The artifact's ``provenance_hash`` (also the written filename stem).

    Raises:
        ArtifactProvenanceMismatch: ``artifact`` content does not match its hash.
        ArtifactSerializationError: the artifact contains NaN/Infinity.
    """
    logger.debug(
        "write_artifact_atomic(directory=%s, artifact_type=%s)",
        directory,
        artifact.artifact_type,
    )
    # Integrity boundary: refuse to persist an artifact that fails self-verification
    # (also forces canonical serialization, surfacing NaN/Inf before the write).
    artifact.verify_self()

    digest = artifact.provenance_hash
    final_path = directory / f"{digest}.json"
    payload = artifact.model_dump_json(indent=2).encode("utf-8")

    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory, prefix=f".{digest}.") as temp_dir:
        temp_path = Path(temp_dir) / f"{digest}.json"
        with temp_path.open("xb") as temp_file:
            temp_file.write(payload)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, final_path)

    _fsync_dir(directory)
    return digest


def load_artifact_verified[T: _ArtifactBase](path: Path, expected: type[T]) -> T:
    """Load ``path`` as ``expected``, validating schema then verifying provenance.

    This is the integrity boundary on read: it parses (running schema migration),
    confirms the artifact is the requested type, and recomputes the provenance
    hash. Any failure raises loudly — a half-written or tampered file is never
    returned as an authentic artifact.

    Args:
        path: Path to a JSON artifact written by ``write_artifact_atomic``.
        expected: The artifact subclass the caller requires.

    Returns:
        The validated, verified artifact.

    Raises:
        ArtifactValidationError: file missing, unparseable, or the wrong type.
        ArtifactProvenanceMismatch: recomputed hash != stored provenance_hash.
    """
    logger.debug("load_artifact_verified(path=%s, expected=%s)", path, expected.__name__)
    if not path.exists():
        raise ArtifactValidationError(f"Artifact file not found: {path}")

    # from_json applies schema migration then model_validate; it raises
    # ArtifactValidationError on parse/type failure (e.g. a torn write).
    artifact = expected.from_json(path.read_bytes())
    if artifact.artifact_type != expected.__name__:
        raise ArtifactValidationError(
            f"Artifact at {path} is {artifact.artifact_type!r}, expected {expected.__name__!r}"
        )

    # verify_self raises ArtifactProvenanceMismatch on any content/hash divergence.
    artifact.verify_self()
    return artifact


def write_json_atomic(path: Path, data: Mapping[str, object]) -> None:
    """Write ``data`` as JSON to ``path`` atomically and durably.

    The non-artifact companion to ``write_artifact_atomic`` for index/manifest
    files (``MANIFEST.json``, ``artifacts/INDEX.json``) that are plain mappings,
    not content-addressed ``_ArtifactBase`` records. Same durability contract:
    temp -> flush -> fsync(file) -> os.replace -> fsync(dir), so a reader never
    observes a half-written index and the rename survives a crash.

    Args:
        path: Destination file path; its parent directory is created if absent.
        data: A JSON-serializable mapping. Non-finite floats (NaN/Infinity) are
            rejected so the on-disk JSON stays spec-compliant.

    Raises:
        ValueError: ``data`` contains a non-finite float.
        TypeError: ``data`` contains a non-JSON-serializable value.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, allow_nan=False).encode("utf-8")
    with tempfile.TemporaryDirectory(dir=directory, prefix=f".{path.name}.") as temp_dir:
        temp_path = Path(temp_dir) / path.name
        with temp_path.open("xb") as temp_file:
            temp_file.write(payload)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
    _fsync_dir(directory)


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so a contained rename survives a crash (POSIX)."""
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
