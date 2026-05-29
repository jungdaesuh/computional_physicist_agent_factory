# cli.py — CLI Entry Point for Typed Artifacts
#
# This file implements the command-line interface for validating, hashing,
# displaying, and verifying chains of artifacts. It also supports schema
# generation and deep immutability auditing.
#
# Use cases:
# 1. Validating a JSON file against an artifact schema.
# 2. Hashing an artifact file deterministically.
# 3. Auditing the Pydantic schemas in CI for mutable sequence fields.

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

import factory.artifacts.api as api
from factory.artifacts.core import (
    ArtifactProvenanceMismatch,
    ArtifactValidationError,
    _ArtifactBase,
)
from factory.artifacts.persist import load_artifact_verified

logger = logging.getLogger("factory.artifacts.cli")

# A content-addressed artifact file is exactly ``<64-lowercase-hex>.json``.
_CONTENT_ADDRESSED_NAME = re.compile(r"^[0-9a-f]{64}\.json$")


def get_artifact_class(type_name: str) -> type[_ArtifactBase]:
    """Resolves an artifact class by its class name.

    Args:
        type_name: The name of the artifact class.

    Returns:
        The Pydantic class.
    """
    logger.info("get_artifact_class(type_name=%s)", type_name)
    cls: object = getattr(api, type_name, None)
    if not (isinstance(cls, type) and issubclass(cls, _ArtifactBase)):
        raise ValueError(f"Unknown or invalid artifact type: {type_name}")
    return cls


def audit_immutability(model: type[BaseModel]) -> bool:
    """Verifies that a model only uses deeply immutable fields.

    Fails if lists, sets, or untyped dicts are used in field definitions.
    """
    logger.info("audit_immutability(model=%s)", model.__name__)
    valid = True
    for field_name, field_info in model.model_fields.items():
        annotation = field_info.annotation
        if annotation is None:
            continue
        annotation_str = str(annotation)

        # Check for list
        if "list" in annotation_str or "List" in annotation_str:
            logger.error("Model %s field %s is mutable: uses list type", model.__name__, field_name)
            valid = False

        # Check for set (but exclude frozenset)
        if (
            ("set" in annotation_str or "Set" in annotation_str)
            and "frozenset" not in annotation_str
            and "FrozenSet" not in annotation_str
        ):
            logger.error("Model %s field %s is mutable: uses set type", model.__name__, field_name)
            valid = False

        # Check for untyped or loosely typed dict (only allow dict[str, ...] or dict[enum, ...])
        if "dict" in annotation_str or "Dict" in annotation_str:
            # Check key constraint: key must be str or Enum subclass
            # Pydantic fields can have complex origins, let's inspect the type arguments
            args = getattr(annotation, "__args__", None)
            if args:
                key_type = args[0]
                if key_type is not str and not (
                    isinstance(key_type, type) and issubclass(key_type, str)
                ):
                    logger.error(
                        "Model %s field %s uses dict with non-string/non-enum key: %s",
                        model.__name__,
                        field_name,
                        key_type,
                    )
                    valid = False
            else:
                # Raw dict without type arguments
                logger.error(
                    "Model %s field %s is mutable: uses untyped dict", model.__name__, field_name
                )
                valid = False

    return valid


def cmd_validate(file_path: str, type_name: str | None = None) -> int:
    """Validates an artifact JSON file against its schema."""
    logger.info("cmd_validate(file_path=%s, type_name=%s)", file_path, type_name)
    try:
        path = Path(file_path)
        with open(path, "rb") as f:
            data = json.load(f)

        resolved_type = type_name or data.get("artifact_type")
        if not resolved_type:
            print("Error: Could not determine artifact type from file. Provide --type.")
            return 1

        cls = get_artifact_class(resolved_type)
        artifact = cls.from_json(data)
        artifact.verify_self()
        print(f"Success: {file_path} is a valid {resolved_type} with correct integrity hash.")
        return 0
    except Exception as e:
        print(f"Validation Error: {e}", file=sys.stderr)
        return 1


def cmd_hash(file_path: str) -> int:
    """Computes and compares the canonical-JSON hash of an artifact."""
    logger.info("cmd_hash(file_path=%s)", file_path)
    try:
        path = Path(file_path)
        with open(path, "rb") as f:
            data = json.load(f)

        resolved_type = data.get("artifact_type")
        if not resolved_type:
            print("Error: JSON missing 'artifact_type' field.")
            return 1

        cls = get_artifact_class(resolved_type)
        artifact = cls.from_json(data)
        computed = artifact.compute_hash()
        declared = artifact.provenance_hash

        print(f"Declared Hash: {declared}")
        print(f"Computed Hash: {computed}")

        if computed == declared:
            print("Integrity check: PASS")
            return 0
        else:
            print("Integrity check: FAIL (provenance hash mismatch)", file=sys.stderr)
            return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_show(type_name: str, fixture_name: str) -> int:
    """Loads and displays an artifact fixture."""
    logger.info("cmd_show(type_name=%s, fixture_name=%s)", type_name, fixture_name)
    try:
        cls = get_artifact_class(type_name)
        artifact = cls.from_fixture(fixture_name)
        print(artifact.model_dump_json(indent=2))
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


@dataclass(frozen=True)
class _IndexedArtifact:
    """One on-disk artifact located by the content-addressed index."""

    path: Path
    artifact_type: str
    provenance_hash: str
    hypothesis_id: str | None


@dataclass(frozen=True)
class ChainVerificationReport:
    """Outcome of a provenance-chain walk for a single hypothesis."""

    hypothesis_id: str
    verified_hashes: tuple[str, ...]  # artifacts whose content hash re-verified
    artifact_types: tuple[str, ...]  # distinct types reached, sorted


def _index_run_artifacts(runs_dir: Path) -> dict[str, _IndexedArtifact]:
    """Index every ``<hash>.json`` under ``runs_dir`` by its declared provenance_hash.

    Scans ``runs/<cycle-id>/artifacts/*.json`` (the spec §4 layout). The filename
    stem is the addressable key; a file whose declared ``provenance_hash`` does not
    equal its filename stem is a corrupt index entry and is rejected LOUD — the
    index itself is an integrity surface.
    """
    logger.info("_index_run_artifacts(runs_dir=%s)", runs_dir)
    index: dict[str, _IndexedArtifact] = {}
    for path in sorted(runs_dir.glob("*/artifacts/*.json")):
        # Only ``<64-hex>.json`` files are content-addressed artifacts. Sidecars
        # (``<hash>.trace.json``) and named projections (``<Type>_<id>.json``) are
        # out-of-band and never part of the provenance graph — skip, don't reject.
        if not _CONTENT_ADDRESSED_NAME.match(path.name):
            continue
        try:
            data = json.loads(path.read_bytes())
        except (ValueError, OSError) as e:
            raise ArtifactValidationError(f"Unreadable artifact at {path}: {e}") from e
        if not isinstance(data, dict):
            raise ArtifactValidationError(f"Artifact at {path} is not a JSON object")
        digest = data.get("provenance_hash")
        artifact_type = data.get("artifact_type")
        if not isinstance(digest, str) or not isinstance(artifact_type, str):
            raise ArtifactValidationError(
                f"Artifact at {path} missing provenance_hash/artifact_type"
            )
        if path.stem != digest:
            raise ArtifactValidationError(
                f"Index corruption: file {path.name} declares provenance_hash {digest!r} "
                f"(filename must equal the content hash)"
            )
        raw_hyp = data.get("hypothesis_id")
        index[digest] = _IndexedArtifact(
            path=path,
            artifact_type=artifact_type,
            provenance_hash=digest,
            hypothesis_id=raw_hyp if isinstance(raw_hyp, str) else None,
        )
    return index


def verify_chain(runs_dir: Path, hypothesis_id: str) -> ChainVerificationReport:
    """Walk + verify the provenance graph for ``hypothesis_id`` under ``runs_dir``.

    Builds the content-addressed index, seeds the walk from every artifact tagged
    with ``hypothesis_id`` (RunReport / EvidenceLedgerEntry / ValidationResult /
    ExperimentSpec / ... per spec §5.4), then BFS-walks the FULL typed provenance
    graph: ``parent_hashes`` plus every other ``ArtifactHash``-typed edge each
    artifact exposes via ``provenance_edge_hashes()`` (e.g. EvidenceLedgerEntry→
    CouncilVerdicts via ``council_verdict_hashes``, ValidationResult→ExperimentSpec
    via ``experiment_spec_hash``). Each reached artifact is loaded via
    ``load_artifact_verified`` (recomputing its content hash), and every edge hash
    MUST resolve to a present artifact. Any hash mismatch or dangling edge raises
    LOUD — a broken chain is never silently reported as intact. This closes the
    false-assurance gap where tampering an artifact referenced only by a typed edge
    (not ``parent_hashes``) still verified PASS.

    Raises:
        ArtifactValidationError: no artifacts for the hypothesis, a dangling
            provenance edge, an unknown artifact_type, or an unreadable/corrupt
            index entry.
        ArtifactProvenanceMismatch: a reached artifact's content hash != its
            declared provenance_hash.
    """
    logger.info("verify_chain(runs_dir=%s, hypothesis_id=%s)", runs_dir, hypothesis_id)
    if not runs_dir.exists():
        raise ArtifactValidationError(f"Runs directory not found: {runs_dir}")

    index = _index_run_artifacts(runs_dir)
    seeds = [a.provenance_hash for a in index.values() if a.hypothesis_id == hypothesis_id]
    if not seeds:
        raise ArtifactValidationError(
            f"No artifacts found for hypothesis {hypothesis_id!r} under {runs_dir}"
        )

    verified: list[str] = []
    types_seen: set[str] = set()
    queue: list[str] = list(seeds)
    visited: set[str] = set()
    while queue:
        digest = queue.pop()
        if digest in visited:
            continue
        visited.add(digest)
        entry = index.get(digest)
        if entry is None:
            # Reached via a provenance edge but absent from the index: broken chain.
            raise ArtifactValidationError(
                f"Dangling provenance link: artifact {digest} is referenced as a "
                f"provenance edge but is not present under {runs_dir}"
            )
        cls = get_artifact_class(entry.artifact_type)
        # Recomputes the content hash and confirms the on-disk type; raises LOUD.
        artifact = load_artifact_verified(entry.path, cls)
        verified.append(digest)
        types_seen.add(entry.artifact_type)
        # Enqueue EVERY outgoing typed provenance edge (parent_hashes + per-artifact
        # ArtifactHash fields), so a tampered artifact reachable only via a typed link
        # is still loaded + hash-verified. The artifact owns its edge set (SSOT).
        for edge in artifact.provenance_edge_hashes():
            if edge not in visited:
                queue.append(edge)

    return ChainVerificationReport(
        hypothesis_id=hypothesis_id,
        verified_hashes=tuple(verified),
        artifact_types=tuple(sorted(types_seen)),
    )


def cmd_verify_chain(hypothesis_id: str, runs_dir: str = "runs") -> int:
    """Walk the artifact chain for a hypothesis and verify every hash + parent link."""
    logger.info("cmd_verify_chain(hypothesis_id=%s, runs_dir=%s)", hypothesis_id, runs_dir)
    print(f"Verifying provenance chain for hypothesis {hypothesis_id} under {runs_dir}/ ...")
    try:
        report = verify_chain(Path(runs_dir), hypothesis_id)
    except (ArtifactValidationError, ArtifactProvenanceMismatch) as e:
        print(f"Chain verification: FAIL ({e})", file=sys.stderr)
        return 1
    print(
        f"Chain verification: PASS — {len(report.verified_hashes)} artifact(s) verified "
        f"across types [{', '.join(report.artifact_types)}]"
    )
    return 0


def cmd_emit_schemas(directory: str, audit: bool = False) -> int:
    """Generates JSON schemas and optionally audits models for immutability."""
    logger.info("cmd_emit_schemas(directory=%s, audit=%s)", directory, audit)
    out_dir = Path(directory)
    out_dir.mkdir(parents=True, exist_ok=True)

    artifacts_to_process = [
        getattr(api, name)
        for name in api.__all__
        if isinstance(getattr(api, name), type) and issubclass(getattr(api, name), _ArtifactBase)
    ]

    all_valid = True
    for cls in artifacts_to_process:
        if audit:
            if not audit_immutability(cls):
                all_valid = False
        else:
            schema = cls.model_json_schema()
            schema_file = out_dir / f"{cls.__name__.lower()}.schema.json"
            with open(schema_file, "w", encoding="utf-8") as f:
                json.dump(schema, f, indent=2)
            print(f"Generated schema for {cls.__name__} -> {schema_file}")

    if audit and not all_valid:
        print("Immutability Audit: FAIL", file=sys.stderr)
        return 1
    elif audit:
        print("Immutability Audit: PASS")
        return 0
    return 0


def main() -> None:
    """Main CLI entry point for artifacts utility."""
    parser = argparse.ArgumentParser(description="Artifacts validation and management CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # validate
    val_parser = subparsers.add_parser("validate", help="Validate JSON file")
    val_parser.add_argument("file_path", help="Path to JSON artifact file")
    val_parser.add_argument("--type", help="Explicit artifact class type name")

    # hash
    hash_parser = subparsers.add_parser("hash", help="Compute canonical hash")
    hash_parser.add_argument("file_path", help="Path to JSON artifact file")

    # show
    show_parser = subparsers.add_parser("show", help="Show fixture content")
    show_parser.add_argument("--type", required=True, help="Artifact class type name")
    show_parser.add_argument("--fixture", required=True, help="Fixture name")

    # verify-chain
    chain_parser = subparsers.add_parser("verify-chain", help="Verify provenance chain")
    chain_parser.add_argument("hypothesis_id", help="Hypothesis ID to verify")
    chain_parser.add_argument(
        "--runs-dir", default="runs", help="Runs root containing <cycle-id>/artifacts/"
    )

    # emit-schemas
    schema_parser = subparsers.add_parser(
        "emit-schemas", help="Generate schemas or audit immutability"
    )
    schema_parser.add_argument(
        "directory", nargs="?", default="docs/schemas", help="Output directory"
    )
    schema_parser.add_argument(
        "--audit-immutability", action="store_true", help="Audit model schemas for mutability"
    )

    args = parser.parse_args()

    if args.command == "validate":
        sys.exit(cmd_validate(args.file_path, args.type))
    elif args.command == "hash":
        sys.exit(cmd_hash(args.file_path))
    elif args.command == "show":
        sys.exit(cmd_show(args.type, args.fixture))
    elif args.command == "verify-chain":
        sys.exit(cmd_verify_chain(args.hypothesis_id, args.runs_dir))
    elif args.command == "emit-schemas":
        sys.exit(cmd_emit_schemas(args.directory, args.audit_immutability))


if __name__ == "__main__":
    main()
