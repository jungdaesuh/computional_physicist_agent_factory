# sandbox.py — TRUSTED-side launcher for the genver sandbox.
#
# Runs LLM-authored (untrusted) Python in a hardened child subprocess. Defense in
# depth, fail-closed:
#   * subprocess only (NEVER in-process exec), shell=False, argv list (no shell
#     injection surface);
#   * own session / process group (start_new_session=True) so os.killpg can reap
#     the whole tree on timeout (SIGTERM -> grace -> SIGKILL), no orphan survives;
#   * resource.setrlimit floor (CPU, AS, FSIZE, NPROC, NOFILE, CORE=0) applied in
#     a preexec_fn before the child execs — portable across macOS + Linux;
#   * an INDEPENDENT parent-side wall-clock timeout (catches I/O sleeps that
#     RLIMIT_CPU does not);
#   * a minimized environment that inherits NO secrets (no OPENROUTER/OPENALEX/
#     FACTORY_OPERATOR_TOKEN reach the child);
#   * ephemeral restricted cwd = the gate's sandbox/NNN/;
#   * stdout/stderr captured + size-truncated; only sha256 of large output kept.
#
# Platform split (the top risk): on Linux the child additionally enters a network
# namespace + seccomp filter (isolation_level="kernel"); on macOS/dev we DEGRADE
# to the POSIX floor above + the static import denylist as the network control
# (isolation_level="degraded") and log a LOUD warning. The production Linux
# container is the real outer boundary that backstops the degraded dev path.

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import resource
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from factory.genver.sandbox_runner import EXIT_HARDEN_FAILED, EXIT_POLICY_VIOLATION
from factory.genver.types import SandboxLimits, SandboxResult

logger = logging.getLogger("factory.genver.sandbox")

# The child is launched by FILE PATH (not `-m`), so importing it does NOT run
# factory.genver.__init__ in the sandbox — the untrusted child stays minimal
# (stdlib + ctypes only) and never pulls in llm_client/budget/agent.
_RUNNER_PATH = Path(__file__).resolve().parent / "sandbox_runner.py"
_SIGKILL_GRACE_SECONDS = 5.0

_DEGRADED_WARNING = (
    "genver sandbox: DEGRADED isolation on %s — network is blocked by "
    "import-denylist + convention only, NOT kernel-enforced; the production "
    "Linux container is the real boundary."
)

# Secret-bearing env vars that must NEVER enter the sandbox child.
_SECRET_ENV_PREFIXES = ("OPENROUTER", "OPENALEX", "FACTORY_OPERATOR", "OPENAI", "ANTHROPIC")


def detect_isolation_level() -> Literal["kernel", "degraded"]:
    """Return the isolation the platform can actually enforce.

    "kernel" only on Linux when running with the privilege to unshare a network
    namespace (root or CAP_SYS_ADMIN, e.g. the production container). Everywhere
    else (macOS dev, unprivileged Linux CI) this is "degraded" and the caller
    logs a loud warning. Probe is conservative: we do NOT attempt a real unshare
    here (that would mutate the parent); we gate on platform + euid, and the
    child fails closed if the probe was over-optimistic.
    """
    if sys.platform != "linux":
        return "degraded"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "kernel"
    return "degraded"


def _build_env(sandbox_dir: Path) -> dict[str, str]:
    """Minimized environment for the child. Inherits NO secrets.

    The child runs under `-I` (isolated mode) and is launched by file path, so it
    needs no PYTHONPATH. HOME/TMPDIR are rooted to the sandbox so any temp files
    the harness creates stay inside the ephemeral tree. (PYTHON* vars are ignored
    under -I; -B handles bytecode.)
    """
    tmp_dir = sandbox_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(sandbox_dir),
        "TMPDIR": str(tmp_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
    }
    # Defense-in-depth assertion: no secret-bearing key leaked in.
    for key in env:
        if key.startswith(_SECRET_ENV_PREFIXES):  # pragma: no cover - static invariant
            raise AssertionError(f"secret-bearing env var leaked into sandbox: {key}")
    return env


def _make_preexec(limits: SandboxLimits) -> Callable[[], None]:
    """Build a preexec_fn that applies the setrlimit floor in the forked child.

    Runs AFTER fork, BEFORE exec, in the child. Limits split into two classes:

    * HARD floor (CPU, FSIZE, NOFILE, CORE=0) — supported on both macOS and
      Linux; if any cannot be applied the child aborts (os._exit) so it never
      proceeds unsandboxed.
    * Platform-degradable (AS, NPROC) — RLIMIT_AS is unsettable on macOS
      (Darwin returns "current limit exceeds maximum limit") and RLIMIT_NPROC is
      per-UID + unreliable on Darwin. On Linux these are fail-closed (the
      container is the real boundary); on a non-Linux dev host they degrade
      best-effort, consistent with isolation_level="degraded" (the wall-clock
      bound + pgid-kill remain the real resource bound there).
    """
    is_linux = sys.platform == "linux"

    def preexec() -> None:  # pragma: no cover - runs only in the forked child
        # Hard floor: identical on macOS + Linux. Failure => fail closed.
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
            resource.setrlimit(
                resource.RLIMIT_FSIZE, (limits.file_size_bytes, limits.file_size_bytes)
            )
            resource.setrlimit(resource.RLIMIT_NOFILE, (limits.open_files, limits.open_files))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (ValueError, OSError):
            os._exit(EXIT_HARDEN_FAILED)

        # RLIMIT_AS: hard on Linux, best-effort on macOS (unsettable there).
        try:
            resource.setrlimit(
                resource.RLIMIT_AS, (limits.address_space_bytes, limits.address_space_bytes)
            )
        except (ValueError, OSError):
            if is_linux:
                os._exit(EXIT_HARDEN_FAILED)

        # RLIMIT_NPROC: always best-effort (per-UID, absent/unreliable on Darwin).
        rlimit_nproc = getattr(resource, "RLIMIT_NPROC", None)
        if rlimit_nproc is not None:
            with contextlib.suppress(ValueError, OSError):
                resource.setrlimit(rlimit_nproc, (limits.max_processes, limits.max_processes))

    return preexec


def _truncate(raw: bytes, cap: int) -> tuple[str, str, bool]:
    """Return (text, sha256-of-retained-bytes, truncated?) within the byte cap."""
    truncated = len(raw) > cap
    retained = raw[:cap]
    sha = hashlib.sha256(retained).hexdigest()
    text = retained.decode("utf-8", errors="replace")
    if truncated:
        text += f"\n...[truncated {len(raw) - cap} bytes]"
    return text, sha, truncated


def _kill_group(pid: int, sig: int) -> None:
    # Suppress reap races: the group may already be gone between getpgid and killpg.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(pid), sig)


def run_in_sandbox(
    code_file: Path,
    sandbox_dir: Path,
    limits: SandboxLimits,
    *,
    allowlist_path: Path,
    isolation_level: Literal["kernel", "degraded"] | None = None,
) -> SandboxResult:
    """Execute ``code_file`` in a hardened subprocess rooted at ``sandbox_dir``.

    Never raises for normal child failures (non-zero exit, timeout, policy
    violation, OOM) — those are encoded in the returned SandboxResult. Returns a
    structured result the caller maps to a StageOutcome / GenVerOutcome.
    """
    sandbox_dir = sandbox_dir.resolve()
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    # The child runs with cwd=sandbox_dir, so file arguments MUST be absolute
    # (a relative config/code path would not resolve against the sandbox cwd).
    code_file = code_file.resolve()
    allowlist_path = allowlist_path.resolve()
    level = isolation_level if isolation_level is not None else detect_isolation_level()
    if level == "degraded":
        logger.warning(_DEGRADED_WARNING, sys.platform)

    # -I: isolated mode (ignore env PYTHON*, no user site, no cwd on sys.path).
    # The child is fully self-contained (stdlib + ctypes only), launched by file
    # path, so it needs no PYTHONPATH and gains maximal interpreter isolation.
    argv = [
        sys.executable,
        "-I",
        "-B",
        str(_RUNNER_PATH),
        "--code-file",
        str(code_file),
        "--output-root",
        str(sandbox_dir),
        "--allowlist",
        str(allowlist_path),
    ]

    env = _build_env(sandbox_dir)

    proc = subprocess.Popen(  # noqa: S603 - argv list, shell=False, trusted argv
        argv,
        cwd=str(sandbox_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        start_new_session=True,
        preexec_fn=_make_preexec(limits),
    )

    timed_out = False
    killed_signal: int | None = None
    try:
        out_bytes, err_bytes = proc.communicate(timeout=limits.wall_clock_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc.pid, signal.SIGTERM)
        try:
            out_bytes, err_bytes = proc.communicate(timeout=_SIGKILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_group(proc.pid, signal.SIGKILL)
            out_bytes, err_bytes = proc.communicate()
        killed_signal = signal.SIGTERM

    exit_code = proc.returncode
    stdout_text, stdout_sha, stdout_trunc = _truncate(out_bytes, limits.output_byte_cap)
    stderr_text, stderr_sha, _ = _truncate(err_bytes, limits.output_byte_cap)

    policy_violation = exit_code == EXIT_POLICY_VIOLATION
    harden_failed = exit_code == EXIT_HARDEN_FAILED
    # Negative returncode == killed by signal N (POSIX). SIGKILL after AS
    # pressure is the OOM heuristic.
    signalled = exit_code is not None and exit_code < 0
    if signalled and killed_signal is None:
        killed_signal = -exit_code if exit_code is not None else None
    oom = killed_signal == signal.SIGKILL and not timed_out

    if policy_violation:
        logger.warning("genver sandbox: policy violation in child: %s", stderr_text.strip())
    if harden_failed:
        logger.warning("genver sandbox: hardening failed in child: %s", stderr_text.strip())

    return SandboxResult(
        exit_code=exit_code,
        timed_out=timed_out,
        killed_signal=killed_signal,
        oom=oom,
        policy_violation=policy_violation,
        harden_failed=harden_failed,
        isolation_level=level,
        stdout=stdout_text,
        stderr=stderr_text,
        stdout_sha256=stdout_sha,
        stderr_sha256=stderr_sha,
        stdout_truncated=stdout_trunc,
    )


__all__ = [
    "detect_isolation_level",
    "run_in_sandbox",
]
