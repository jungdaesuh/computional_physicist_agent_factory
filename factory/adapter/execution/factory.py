"""Backend selection: map an execution mode to a concrete :class:`ExecutionBackend`.

SSOT for backend construction. The adapter calls :func:`select_backend` with the
mode declared by the simulator manifest (``manifest.execution_mode``) or an injected
override for tests. Backends are physics-agnostic; the solver entrypoint arrives via
the :class:`SolverBlueprint`.
"""

from __future__ import annotations

from factory.adapter.execution.backend import ExecutionBackend, ExecutionMode
from factory.adapter.execution.container import ContainerBackend
from factory.adapter.execution.in_process import InProcessBackend
from factory.adapter.execution.subprocess import SubprocessBackend
from factory.genver.types import SandboxLimits


def select_backend(
    mode: ExecutionMode,
    *,
    override: ExecutionBackend | None = None,
    sandbox_limits: SandboxLimits | None = None,
    image_sha: str | None = None,
) -> ExecutionBackend:
    """Return the backend for ``mode`` (or ``override`` when supplied).

    ``sandbox_limits`` configures the subprocess backend; ``image_sha`` carries the
    OCI digest for the container backend. Raises ``ValueError`` for an unknown mode.
    """
    if override is not None:
        return override
    if mode == "in_process":
        return InProcessBackend()
    if mode == "subprocess":
        return SubprocessBackend(limits=sandbox_limits)
    if mode == "container":
        return ContainerBackend(image_sha=image_sha)
    raise ValueError(f"unknown execution mode: {mode!r}")


__all__ = ["select_backend"]
