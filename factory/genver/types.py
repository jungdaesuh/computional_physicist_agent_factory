# types.py — Module-local (non-artifact) types for genver.
#
# Shared content-addressed artifacts live in factory/artifacts/; the genver
# OUTPUT artifact (GenVerResult) lives in factory/genver/result.py. The types
# here are internal sandbox/execution value objects — they are NOT persisted as
# top-level artifacts and carry no provenance hash.

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class GenVerPurpose(StrEnum):
    """Why a genver run was invoked (drives prompt + cost posture)."""

    BUILD_HARNESS = "build_harness"  # G2.5: build + verify the real experiment harness
    DRY_RUN = "dry_run"  # G2.5: cheap tractability probe on a toy


@dataclass(frozen=True)
class SandboxLimits:
    """POSIX resource limits + the wall-clock bound for one sandbox execution.

    All fields are the portable safety floor applied on BOTH macOS and Linux via
    resource.setrlimit in the child's preexec_fn. ``wall_clock_seconds`` is the
    independent parent-side bound (catches I/O sleeps that RLIMIT_CPU misses).
    """

    cpu_seconds: int  # RLIMIT_CPU
    address_space_bytes: int  # RLIMIT_AS (virtual memory cap)
    file_size_bytes: int  # RLIMIT_FSIZE (single-file write cap)
    open_files: int  # RLIMIT_NOFILE
    max_processes: int  # RLIMIT_NPROC (best-effort on macOS)
    wall_clock_seconds: float  # independent parent-side wall-clock timeout
    output_byte_cap: int  # stdout/stderr capture cap before truncation


@dataclass(frozen=True)
class SandboxResult:
    """Structured outcome of one sandbox subprocess execution.

    Only sha256 digests of (truncated) output are retained for the artifact;
    the raw stdout/stderr text is available for mid-loop observations but never
    stored on GenVerResult.
    """

    exit_code: int | None  # None when killed before exit (signalled)
    timed_out: bool
    killed_signal: int | None
    oom: bool  # heuristic: address-space exhaustion / SIGKILL after AS pressure
    policy_violation: bool  # child rejected a denied import / write escape
    harden_failed: bool  # child could not apply required hardening (fail-closed)
    isolation_level: Literal["kernel", "degraded"]
    stdout: str  # truncated stdout text (for mid-loop observation)
    stderr: str  # truncated stderr text
    stdout_sha256: str  # sha256 of the (truncated) stdout bytes
    stderr_sha256: str  # sha256 of the (truncated) stderr bytes
    stdout_truncated: bool

    @property
    def ok(self) -> bool:
        """True only on a clean zero exit with no timeout/kill/policy failure."""
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.policy_violation
            and not self.harden_failed
            and self.killed_signal is None
        )


__all__ = [
    "GenVerPurpose",
    "SandboxLimits",
    "SandboxResult",
]
