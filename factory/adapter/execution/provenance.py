"""Content-hash provenance for non-container execution backends (§2.3).

In-process and subprocess backends have no OCI image digest. The honest analogue
is a content-hash over the solver source bytes, the pinned scientific-stack
versions, and the tier solver-config. It changes iff the solver code, the stack
versions, or the tier config change. The result is written to
``RunArtifacts.container_sha`` (the field is reused across backend modes; the W3
provenance check asserts the value is populated and ``sha256:``-prefixed, not
that an OCI registry resolves it).
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
from collections.abc import Mapping
from pathlib import Path

from factory.adapter.execution.backend import SolverConfig

# The scientific stack whose pinned versions enter the content-hash. These are
# the packages every Phase-A solver may import; bumping any of them changes the
# provenance digest, exactly as an image rebuild would.
_PINNED_PACKAGES: tuple[str, ...] = ("numpy", "scipy", "sympy", "torch", "scikit-learn")


def _entrypoint_module(entrypoint: str) -> str:
    module_path, separator, _ = entrypoint.partition(":")
    if separator == "":
        raise ValueError(f"entrypoint must be 'module:callable', got {entrypoint!r}")
    return module_path


def _solver_source_sha(entrypoint: str) -> str:
    """Return sha256 of the solver module's source bytes."""
    module_path = _entrypoint_module(entrypoint)
    spec = importlib.util.find_spec(module_path)
    if spec is None or spec.origin is None:
        raise ValueError(f"cannot locate solver module for entrypoint {entrypoint!r}")
    source_bytes = Path(spec.origin).read_bytes()
    return hashlib.sha256(source_bytes).hexdigest()


def _pinned_env() -> dict[str, str]:
    pinned: dict[str, str] = {}
    for name in _PINNED_PACKAGES:
        try:
            pinned[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pinned[name] = "absent"
    return pinned


def content_hash(entrypoint: str, solver_config: SolverConfig) -> str:
    """Return the §2.3 content-hash as a ``sha256:``-prefixed digest.

    ``sha256(canonical_json({solver_source_sha, pinned_env, solver_config}))``.
    Deterministic: canonical JSON sorts keys and uses compact separators.
    """
    payload: dict[str, object] = {
        "solver_source_sha": _solver_source_sha(entrypoint),
        "pinned_env": _pinned_env(),
        "solver_config": dict(solver_config),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def pinned_version_string() -> str:
    """Return the pinned solver-stack version string for ``simulator_version``.

    Never a literal like ``"reference-1.0"``; a concrete ``numpy+scipy`` pin.
    """
    env: Mapping[str, str] = _pinned_env()
    return f"numpy=={env['numpy']},scipy=={env['scipy']}"


__all__ = ["content_hash", "pinned_version_string"]
