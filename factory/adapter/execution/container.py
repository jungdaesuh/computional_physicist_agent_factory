"""Container execution backend: OCI image run, degrades to pending when Docker is absent.

On a host with Docker this would ``docker run --network=none`` the manifest's OCI
image (its solver entrypoint), mount ``sandbox_dir``, and parse ``/out``. Docker is
ABSENT on this host (``which docker`` fails), so ``available()`` returns False and
``run`` raises :class:`BackendUnavailable` — the adapter maps that to a fidelity-tier
result of ``pending``, never a fabricated pass. The OCI recipe schema is kept intact
for a Phase-B host that has Docker.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path

from factory.adapter.execution.backend import (
    BackendUnavailable,
    ExecutionBackend,
    ExecutionMode,
    RawSolverOutput,
    SolverBlueprint,
)


class ContainerBackend(ExecutionBackend):
    """Run a solver inside an OCI container; degrade to ``pending`` without Docker."""

    mode: ExecutionMode = "container"

    def __init__(self, image_sha: str | None = None) -> None:
        # The OCI image digest is supplied by the spec-004 build harness as the
        # manifest's ``base_image_sha``-derived digest. It is the real image SHA on
        # the cycle's ProvenanceBlock once an image exists.
        self._image_sha = image_sha

    def available(self) -> bool:
        """Return True iff a ``docker`` binary is on PATH (it is not on this host)."""
        return shutil.which("docker") is not None

    def run(
        self,
        blueprint: SolverBlueprint,
        env: Mapping[str, str],
        sandbox_dir: Path,
    ) -> RawSolverOutput:
        """Raise :class:`BackendUnavailable` when Docker is absent (this host)."""
        del env, sandbox_dir
        if not self.available():
            raise BackendUnavailable(
                f"container backend unavailable for {blueprint.simulator_id!r}: "
                "no 'docker' binary on PATH; tier result -> pending"
            )
        # On a Docker-equipped host this is where ``docker run --network=none`` the
        # OCI image (image_sha) would execute and ``/out`` would be parsed. This path
        # is intentionally unreachable on this host; reaching it without an image_sha
        # is a contract error, surfaced loudly rather than fabricating output.
        raise BackendUnavailable(  # pragma: no cover - Docker absent on this host
            f"container backend for {blueprint.simulator_id!r} reached run() with Docker "
            f"present but no image execution implemented for image_sha={self._image_sha!r}"
        )


__all__ = ["ContainerBackend"]
