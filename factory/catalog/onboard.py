"""Manifest proposal extraction for simulator catalog onboarding."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class DependencyProposal:
    """Dependency signal extracted from repository metadata."""

    name: str
    source_file: str
    version_specifier: str | None = None


@dataclass(frozen=True)
class ManifestProposal:
    """Draft manifest fields inferred from repository files before human approval."""

    simulator_id: str
    display_name: str
    domain: str
    repo_root: Path
    dockerfile_path: str | None
    license_path: str | None
    dependency_files: tuple[str, ...]
    dependencies: tuple[DependencyProposal, ...]
    computed_observables: tuple[str, ...]
    proposal_hash: str


_KNOWN_DEPENDENCY_FILES = (
    "pyproject.toml",
    "requirements.txt",
    "requirements.in",
    "environment.yml",
    "environment.yaml",
)


def propose_manifest_from_repo(
    repo_root: Path,
    simulator_id: str,
    domain: str,
    computed_observables: Sequence[str],
) -> ManifestProposal:
    """Infer a manifest proposal from common repository files.

    This is a proposal generator only: it never approves onboarding or invents
    license/build facts that must be verified by the dedicated Phase B gates.
    """

    root = Path(repo_root)
    dockerfile_path = _relative_file(root, ("Dockerfile", "Containerfile"))
    license_path = _relative_file(root, ("LICENSE", "LICENSE.md", "COPYING", "COPYING.md"))
    dependency_files = tuple(
        rel_path for rel_path in _KNOWN_DEPENDENCY_FILES if (root / rel_path).is_file()
    )
    dependencies = tuple(
        dependency
        for rel_path in dependency_files
        for dependency in _extract_dependencies(root / rel_path, rel_path)
    )
    observables = tuple(computed_observables)
    display_name = simulator_id.replace("-", " ").replace("_", " ").title()

    hash_payload = "|".join(
        (
            simulator_id,
            domain,
            dockerfile_path or "",
            license_path or "",
            ",".join(dependency_files),
            ",".join(f"{dep.name}:{dep.version_specifier or ''}" for dep in dependencies),
            ",".join(observables),
        )
    )
    proposal_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()

    return ManifestProposal(
        simulator_id=simulator_id,
        display_name=display_name,
        domain=domain,
        repo_root=root,
        dockerfile_path=dockerfile_path,
        license_path=license_path,
        dependency_files=dependency_files,
        dependencies=dependencies,
        computed_observables=observables,
        proposal_hash=proposal_hash,
    )


def _relative_file(root: Path, names: tuple[str, ...]) -> str | None:
    for name in names:
        if (root / name).is_file():
            return name
    return None


def _extract_dependencies(path: Path, rel_path: str) -> tuple[DependencyProposal, ...]:
    if rel_path in {"requirements.txt", "requirements.in"}:
        return _extract_requirements_dependencies(path, rel_path)
    if rel_path in {"environment.yml", "environment.yaml"}:
        return _extract_environment_dependencies(path, rel_path)
    if rel_path == "pyproject.toml":
        return _extract_pyproject_dependency_names(path, rel_path)
    return ()


def _extract_requirements_dependencies(path: Path, rel_path: str) -> tuple[DependencyProposal, ...]:
    dependencies: list[DependencyProposal] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped or stripped.startswith(("-", "http://", "https://")):
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)\s*(.*)$", stripped)
        if match is not None:
            specifier = match.group(2).strip() or None
            dependencies.append(
                DependencyProposal(
                    name=match.group(1),
                    version_specifier=specifier,
                    source_file=rel_path,
                )
            )
    return tuple(dependencies)


def _extract_environment_dependencies(path: Path, rel_path: str) -> tuple[DependencyProposal, ...]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return ()
    raw_dependencies = raw.get("dependencies")
    if not isinstance(raw_dependencies, list):
        return ()

    dependencies: list[DependencyProposal] = []
    for item in raw_dependencies:
        if isinstance(item, str):
            name, specifier = _split_conda_dependency(item)
            dependencies.append(
                DependencyProposal(name=name, version_specifier=specifier, source_file=rel_path)
            )
    return tuple(dependencies)


def _extract_pyproject_dependency_names(
    path: Path, rel_path: str
) -> tuple[DependencyProposal, ...]:
    text = path.read_text(encoding="utf-8")
    dependencies: list[DependencyProposal] = []
    in_dependencies = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "dependencies = [":
            in_dependencies = True
            continue
        if in_dependencies and stripped == "]":
            break
        if in_dependencies:
            cleaned = stripped.rstrip(",").strip("\"'")
            if cleaned:
                name, specifier = _split_python_dependency(cleaned)
                dependencies.append(
                    DependencyProposal(name=name, version_specifier=specifier, source_file=rel_path)
                )
    return tuple(dependencies)


def _split_python_dependency(raw: str) -> tuple[str, str | None]:
    match = re.match(r"^([A-Za-z0-9_.-]+)\s*(.*)$", raw)
    if match is None:
        return raw, None
    specifier = match.group(2).strip() or None
    return match.group(1), specifier


def _split_conda_dependency(raw: str) -> tuple[str, str | None]:
    parts = raw.split("=", 1)
    if len(parts) == 1:
        return raw, None
    return parts[0], f"={parts[1]}"


# Sentinel marking a field a human MUST verify/replace before the draft can be onboarded.
# It is intentionally NOT a valid value for the fields it stands in for (a non-sha256
# base-image digest, a placeholder license_text), so a draft left un-edited cannot pass
# onboard()'s §5.1 verification — autonomy may DRAFT, but the same §5.4/§5.9 human gate
# (G1) still blocks activation until a person fills these and finalizes the manifest_hash.
DRAFT_SENTINEL = "TODO-HUMAN-VERIFY"

# The draft deliberately OMITS manifest_hash: onboard() refuses a header-less manifest
# (the G-05 firewall in _load_and_verify_manifest) rather than minting a hash for
# unverified content, so an un-finalized draft is non-onboardable by construction.
_DRAFT_HEADER = (
    "# AUTONOMOUS-DRAFT manifest — NOT onboardable as-is.\n"
    "# Generated by `catalog propose` from repository metadata (spec 004 §5.9 Phase B).\n"
    f"# Every '{DRAFT_SENTINEL}' value and the absent manifest_hash MUST be filled by a\n"
    "# human, who then recomputes manifest_hash with compute_manifest_hash(...) and\n"
    "# obtains an onboarding approval (record_onboarding_decision) before onboard() runs.\n"
)


def draft_manifest_yaml_from_proposal(
    proposal: ManifestProposal,
    *,
    schema_version: str = "1.0",
) -> str:
    """Render a schema-shaped, NON-onboardable manifest skeleton from a repo proposal.

    Fills the fields the repo scan can supply (ids, domain, dependency names/versions,
    Dockerfile/observable references) and stamps ``DRAFT_SENTINEL`` into every field a
    human must verify (per-dependency ``license_text``, the base-image digest, the
    install-steps hash, the maintenance signal). ``manifest_hash`` is intentionally
    OMITTED, so ``onboard()`` rejects the draft until a human fills the sentinels and
    finalizes the hash — i.e. autonomy drafts, the §5.4/§5.9 human gate still blocks
    activation. The returned string is the YAML document (with an explanatory header) the
    ``propose`` CLI writes to disk; it round-trips through ``yaml.safe_load`` to the
    skeleton dict below.
    """
    nodes = [
        {
            "name": dependency.name,
            "version": dependency.version_specifier or DRAFT_SENTINEL,
            "license": DRAFT_SENTINEL,
            "license_text": DRAFT_SENTINEL,
            "source_url": DRAFT_SENTINEL,
            "is_data_file": False,
            "redistributable_in_container": True,
        }
        for dependency in proposal.dependencies
    ]
    skeleton: dict[str, object] = {
        "schema_version": schema_version,
        "simulator_id": proposal.simulator_id,
        "display_name": proposal.display_name,
        "domain": proposal.domain,
        "license": DRAFT_SENTINEL,
        "license_notice_path": proposal.license_path or DRAFT_SENTINEL,
        "capabilities": {
            "computed_observables": list(proposal.computed_observables),
            "supported_regimes": [DRAFT_SENTINEL],
            "explicit_limits": [],
            "fidelity_levels": ["dry_run"],
        },
        "io_schema": {
            "input_format": "json",
            "input_schema_path": DRAFT_SENTINEL,
            "output_format": "json",
            "output_schema_path": DRAFT_SENTINEL,
        },
        "container_recipe": {
            "dockerfile_path": proposal.dockerfile_path or DRAFT_SENTINEL,
            "base_image": DRAFT_SENTINEL,
            "base_image_sha": DRAFT_SENTINEL,
            "install_steps_hash": DRAFT_SENTINEL,
            "smoke_test_target": DRAFT_SENTINEL,
            "expected_smoke_runtime_seconds": 0.0,
            "hermetic": True,
        },
        "dependency_graph": {
            "mpi_flavor": "none",
            "blas_variant": "none",
            "compiler": DRAFT_SENTINEL,
            "os_family": "debian",
            "nodes": nodes,
            "edges": [],
        },
        "maintenance_signal": {
            "upstream_repo_url": DRAFT_SENTINEL,
            "last_commit_date": None,
            "latest_stable_tag": DRAFT_SENTINEL,
            "last_observed_at": DRAFT_SENTINEL,
        },
        "known_pathologies": [],
        "cross_simulator_equivalence_map": [],
    }
    body: str = yaml.safe_dump(skeleton, sort_keys=True)
    return _DRAFT_HEADER + body


def propose_manifest_from_documentation(
    documentation_text: str,
    simulator_id: str,
    domain: str,
) -> ManifestProposal:
    """Extract a manifest proposal from upstream natural-language documentation.

    SPEC 004 §5.9 Phase C ("autonomous onboarding from upstream documentation") is
    explicitly OPEN RESEARCH and out of scope for the current spec. Faking an NL
    extractor here would manufacture unverified manifest facts the §5 gates exist to
    catch, so this is a deliberate, documented stub rather than a toy implementation.
    """
    del documentation_text, simulator_id, domain
    raise NotImplementedError(
        "Natural-language manifest extraction from upstream documentation is SPEC 004 "
        "§5.9 Phase C open research (deferred). Use propose_manifest_from_repo for the "
        "Phase-B repository-metadata path; a human authors the human-only fields."
    )


__all__ = [
    "DependencyProposal",
    "ManifestProposal",
    "propose_manifest_from_repo",
    "draft_manifest_yaml_from_proposal",
    "propose_manifest_from_documentation",
    "DRAFT_SENTINEL",
]
