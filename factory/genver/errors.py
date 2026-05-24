# errors.py — Module-specific errors for genver
#
# Defines the exception hierarchy for genver. All exceptions inherit from the
# canonical FactoryError defined in factory.artifacts (the single source of
# truth for the factory's error base), NOT a local redefinition.

from __future__ import annotations

from factory.artifacts import FactoryError


class GenVerError(FactoryError):
    """Base exception for the genver module."""


class SandboxLaunchError(GenVerError):
    """Raised when the sandbox subprocess cannot be launched or hardened.

    This is an integrity-boundary failure: on Linux, if the kernel network
    namespace / seccomp filter cannot be applied (insufficient privilege), the
    launcher fails closed with this error rather than running untrusted code
    without the requested isolation. It also covers a child that failed to
    apply its own ``setrlimit`` floor.
    """


class SandboxPolicyViolation(GenVerError):
    """Raised when generated code violates a static sandbox policy.

    Loud, never absorbed: a disallowed import, ``exec``/``eval``, raw syscall
    surface (``ctypes``/``mmap``), or a write/escape outside the sandbox tree
    fails the static AST safety gate before any execution.
    """


class GenVerConfigError(GenVerError):
    """Raised when genver configuration on disk cannot be parsed.

    Integrity boundary: a present-but-malformed ``config/genver.yaml`` or
    ``config/sandbox_imports.yaml`` is never silently downgraded to defaults.
    """


__all__ = [
    "GenVerConfigError",
    "GenVerError",
    "SandboxLaunchError",
    "SandboxPolicyViolation",
]
