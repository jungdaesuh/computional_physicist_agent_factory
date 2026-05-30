"""Container build verification and runtime abstraction for catalog onboarding."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import yaml
from pydantic import ValidationError

from factory.catalog.api import ImageSha, SimulatorManifest
from factory.catalog.errors import ContainerBuildFailed, ManifestValidationError

RuntimeKind = Literal["docker", "apptainer", "mock"]


@dataclass(frozen=True)
class VerifiedBuildRecipe:
    """Container recipe with Dockerfile integrity checks already applied."""

    manifest_path: Path
    context_path: Path
    dockerfile_path: Path
    manifest_hash: str
    install_steps_hash: str
    runtime_kind: RuntimeKind


@dataclass(frozen=True)
class BuildRequest:
    """Typed request passed to a concrete container runtime."""

    recipe: VerifiedBuildRecipe
    attempt_id: str | None


@dataclass(frozen=True)
class BuildResult:
    """Result returned by a concrete container runtime."""

    image_sha: ImageSha
    build_log_path: Path | None = None


@dataclass(frozen=True)
class BuildCommand:
    """Concrete build command plan passed to an explicit command runner."""

    executable: str
    arguments: tuple[str, ...]


class BuildCommandRunner(Protocol):
    """Boundary for live command execution owned by infrastructure code."""

    def run_build(self, command: BuildCommand) -> BuildResult:
        """Execute an already planned container build command."""
        ...

    def resolve_image(self, command: BuildCommand) -> ImageSha:
        """Execute a pull-and-inspect command and return the resolved image digest.

        Distinct from ``run_build``: this plans no image, it pulls an already-pinned
        base image by digest and returns the digest the registry actually served
        (``docker pull <ref> && docker inspect --format '{{.Id}}' <ref>``). The §5.8
        reverification compares that against the manifest's pinned ``base_image_sha``
        to detect an upstream tag rewrite.
        """
        ...


class ContainerRuntime(Protocol):
    """Explicit interface for live or mock container builds."""

    kind: RuntimeKind

    def build_image(self, request: BuildRequest) -> BuildResult:
        """Build an image for a verified recipe and return the immutable image SHA."""
        ...

    def resolve_base_image(self, base_image_sha: ImageSha) -> ImageSha:
        """Resolve a pinned base image by digest and return the digest actually served.

        The §5.8-step-1 reverification probe. A live runtime really pulls + inspects
        the base image by its pinned ``sha256:...`` digest and returns the registry's
        served digest; the mock runtime echoes the input (the recorded image IS what is
        present). The caller quarantines the entry when the returned digest differs from
        the manifest's ``container_recipe.base_image_sha`` — the signal that the upstream
        tag was rewritten out from under the pin.
        """
        ...


class MockContainerRuntime:
    """Deterministic build runtime for tests and dry-run onboarding."""

    kind: RuntimeKind = "mock"

    def build_image(self, request: BuildRequest) -> BuildResult:
        combined = (
            request.recipe.manifest_hash
            + request.recipe.install_steps_hash
            + request.recipe.runtime_kind
        ).encode("utf-8")
        return BuildResult(image_sha=ImageSha(f"sha256:{hashlib.sha256(combined).hexdigest()}"))

    def resolve_base_image(self, base_image_sha: ImageSha) -> ImageSha:
        """Echo the pinned digest: the mock registry always serves exactly the pin.

        With no live registry to probe, the recorded image IS what is present, so the
        resolved digest equals the input. A reverification base-image-drift test exercises
        the mismatch path by tampering the manifest's stored ``base_image_sha`` instead.
        """
        return base_image_sha


@dataclass(frozen=True)
class DockerContainerRuntime:
    """Docker build runtime adapter backed by an explicit command runner."""

    runner: BuildCommandRunner
    executable: str = "docker"
    kind: RuntimeKind = "docker"

    def build_image(self, request: BuildRequest) -> BuildResult:
        command = BuildCommand(
            executable=self.executable,
            arguments=(
                "buildx",
                "build",
                "--file",
                str(request.recipe.dockerfile_path),
                str(request.recipe.context_path),
            ),
        )
        return self.runner.run_build(command)

    def resolve_base_image(self, base_image_sha: ImageSha) -> ImageSha:
        """Pull the base image by digest and return the digest the daemon resolved."""
        command = BuildCommand(
            executable=self.executable,
            arguments=("pull", base_image_sha),
        )
        return self.runner.resolve_image(command)


@dataclass(frozen=True)
class ApptainerContainerRuntime:
    """Apptainer build runtime adapter backed by an explicit command runner."""

    runner: BuildCommandRunner
    executable: str = "apptainer"
    kind: RuntimeKind = "apptainer"

    def build_image(self, request: BuildRequest) -> BuildResult:
        image_path = request.recipe.context_path / "image.sif"
        command = BuildCommand(
            executable=self.executable,
            arguments=(
                "build",
                str(image_path),
                str(request.recipe.dockerfile_path),
            ),
        )
        return self.runner.run_build(command)

    def resolve_base_image(self, base_image_sha: ImageSha) -> ImageSha:
        """Resolve the base image by digest via the runner and return the served digest."""
        command = BuildCommand(
            executable=self.executable,
            arguments=("pull", f"docker://{base_image_sha}"),
        )
        return self.runner.resolve_image(command)


class BuildManager:
    """Verifies catalog build recipes and delegates execution to a typed runtime."""

    def __init__(self, runtime: ContainerRuntime) -> None:
        self.runtime = runtime

    def build(self, manifest_path: Path, attempt_id: str | None = None) -> BuildResult:
        recipe = verify_build_recipe(manifest_path, self.runtime.kind)
        return self.runtime.build_image(BuildRequest(recipe=recipe, attempt_id=attempt_id))


def verify_build_recipe(manifest_path: Path, runtime_kind: RuntimeKind) -> VerifiedBuildRecipe:
    """Validate manifest container metadata against the repository Dockerfile."""

    path = Path(manifest_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ManifestValidationError(f"Manifest must be a YAML object: {path}")
    if "manifest_hash" not in raw:
        raw["manifest_hash"] = "temp"

    try:
        manifest = SimulatorManifest(**raw)
    except ValidationError as exc:
        raise ManifestValidationError(f"Manifest validation failed: {exc}") from exc

    dockerfile_path = path.parent / manifest.container_recipe.dockerfile_path
    if not dockerfile_path.is_file():
        raise ContainerBuildFailed(f"Dockerfile not found: {dockerfile_path}")

    install_steps_hash = compute_dockerfile_run_hash(dockerfile_path)
    expected_hash = manifest.container_recipe.install_steps_hash
    if install_steps_hash != expected_hash:
        raise ContainerBuildFailed(
            "Integrity check failed: install_steps_hash mismatch. "
            f"Expected {expected_hash}, got {install_steps_hash}"
        )

    return VerifiedBuildRecipe(
        manifest_path=path,
        context_path=path.parent,
        dockerfile_path=dockerfile_path,
        manifest_hash=manifest.manifest_hash,
        install_steps_hash=install_steps_hash,
        runtime_kind=runtime_kind,
    )


def compute_dockerfile_run_hash(dockerfile_path: Path) -> str:
    """Hash normalized Dockerfile RUN instructions for manifest integrity checks."""

    return compute_run_hash_from_text(Path(dockerfile_path).read_text(encoding="utf-8"))


def compute_run_hash_from_text(dockerfile_text: str) -> str:
    """install_steps_hash for Dockerfile text (SSOT for the on-disk-path variant)."""

    run_lines = [
        " ".join(line.strip().split())
        for line in dockerfile_text.splitlines()
        if line.strip().startswith("RUN ")
    ]
    return hashlib.sha256(" ".join(run_lines).encode("utf-8")).hexdigest()
