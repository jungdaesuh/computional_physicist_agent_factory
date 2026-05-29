# errors.py — Module-specific errors for genver
#
# Defines the exception hierarchy for genver. All exceptions inherit from the
# canonical FactoryError defined in factory.artifacts (the single source of
# truth for the factory's error base), NOT a local redefinition.
#
# Taxonomy split (spec 008 §6):
#   * Most failures are NORMAL and are encoded in GenVerResult.outcome /
#     error_type — they are NEVER raised.
#   * Only unrecoverable INFRASTRUCTURE failures raise out of run():
#     SandboxLaunchError, StagingPromoteRaced, RollbackFailed (and the budget
#     trio from factory.budget, which is not a GenVerError and propagates
#     uncaught per the W1-C contract).
#   * ToolError is raised by individual tool handlers and converted to an
#     ok=False tool_result by the dispatcher; it is deliberately NOT a
#     GenVerError because tool failures are routine and do not terminate the
#     loop.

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


class CandidateValidationError(GenVerError):
    """At least one staged candidate failed canonicalization / sanitization.

    The atomic all-or-none promotion rule fires: NOTHING is promoted, the
    staging tree is preserved for forensics, and the caller records
    ``error_type="candidate_validation_failed"`` with the per-candidate
    failure list carried on this exception (``.failures``).
    """

    def __init__(self, failures: tuple[str, ...]) -> None:
        self.failures = failures
        super().__init__(
            f"{len(failures)} candidate(s) failed validation: " + "; ".join(failures)
        )


class StagingPromoteRaced(GenVerError):
    """Another process mutated the staging dir between validation and the move.

    A bug, not a recoverable runtime: the cycle halts and this propagates to the
    state machine (integrity boundary — never absorbed).
    """


class RollbackFailed(GenVerError):
    """``wipe_staging`` raised a filesystem error AFTER ``conn.commit()`` succeeded.

    The cycle is durably recorded but the staging artifacts leak — operator
    alert, no automatic recovery.
    """


class CompactionFailed(GenVerError):
    """The compaction summarizer returned unchanged / raised twice in a row.

    Encoded as ``terminal_status="intractable_compaction_failed"``; never
    raised out of run() (carried in GenVerResult). Defined for completeness of
    the spec-008 taxonomy and for callers that want to catch it explicitly.
    """


class ToolError(Exception):
    """Raised by individual tool handlers; converted to an ok=False tool_result.

    Deliberately NOT a GenVerError: tool failures are routine and do not
    terminate the loop — the dispatcher catches this, records the failure, and
    the agent decides whether to retry / mutate / move on.
    """


__all__ = [
    "CandidateValidationError",
    "CompactionFailed",
    "GenVerConfigError",
    "GenVerError",
    "RollbackFailed",
    "SandboxLaunchError",
    "SandboxPolicyViolation",
    "StagingPromoteRaced",
    "ToolError",
]
