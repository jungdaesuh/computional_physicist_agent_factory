# sandbox_runner.py — UNTRUSTED-code child entrypoint for the genver sandbox.
#
# Invoked ONLY as a subprocess by factory.genver.sandbox (never imported into
# the parent process, never run in-process). The parent applies setrlimit in a
# preexec_fn BEFORE this module's interpreter starts; this module then layers the
# remaining in-process defenses and finally executes the candidate code file:
#
#   1. (Linux only) enter a fresh network namespace (CLONE_NEWNET) so outbound
#      network is impossible at the kernel level, then install a seccomp-bpf
#      filter denying socket/connect/etc. Both are behind sys.platform == "linux"
#      + a capability probe; on failure the child exits non-zero (fail-closed) so
#      the parent maps it to a sandbox failure rather than running with network.
#   2. install an import allowlist meta-path finder (default-deny) sourced from
#      config/sandbox_imports.yaml.
#   3. install a write-root shim on builtins.open / os.open so writes resolving
#      outside the sandbox cwd are refused.
#   4. exec the candidate code file with __name__ == "__main__".
#
# All hardening failures are LOUD: they print a structured marker to stderr and
# exit with a dedicated non-zero code so the parent can classify them.

from __future__ import annotations

import builtins
import contextlib
import ctypes
import ctypes.util
import importlib.abc
import importlib.machinery
import io
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import IO, Any

# typeshed-style unions for open()/os.open() arguments.
StrOrBytesPath = str | bytes | os.PathLike[str] | os.PathLike[bytes]
FileDescriptorOrPath = int | StrOrBytesPath

# Exit codes the parent (factory.genver.sandbox) recognizes.
EXIT_OK = 0
EXIT_HARDEN_FAILED = 87  # netns/seccomp/limit hardening could not be applied
EXIT_POLICY_VIOLATION = 88  # untrusted code tried a denied import / write escape

_MARKER_HARDEN = "GENVER_SANDBOX_HARDEN_FAILED:"
_MARKER_POLICY = "GENVER_SANDBOX_POLICY_VIOLATION:"

# Linux clone flag for a new network namespace (from <sched.h>).
_CLONE_NEWNET = 0x40000000


def _fail_harden(reason: str) -> None:
    sys.stderr.write(f"{_MARKER_HARDEN}{reason}\n")
    sys.stderr.flush()
    os._exit(EXIT_HARDEN_FAILED)


def _fail_policy(reason: str) -> None:
    sys.stderr.write(f"{_MARKER_POLICY}{reason}\n")
    sys.stderr.flush()
    os._exit(EXIT_POLICY_VIOLATION)


# --------------------------------------------------------------------------
# 1. Linux kernel isolation (network namespace + seccomp), behind guards.
# --------------------------------------------------------------------------


def _enter_network_namespace() -> None:
    """Enter a fresh, empty network namespace (Linux only). Fail closed.

    After unshare(CLONE_NEWNET) the only interface is a down loopback, so no
    outbound network is possible. Requires CAP_SYS_ADMIN (root or a privileged
    container). If unshare fails we exit non-zero rather than run with network.
    """
    libc_name = ctypes.util.find_library("c")
    if libc_name is None:  # pragma: no cover - exercised only on Linux
        _fail_harden("libc not found for unshare")
    libc = ctypes.CDLL(libc_name, use_errno=True)
    rc = libc.unshare(_CLONE_NEWNET)
    if rc != 0:  # pragma: no cover - exercised only on Linux
        errno = ctypes.get_errno()
        _fail_harden(f"unshare(CLONE_NEWNET) failed errno={errno} ({os.strerror(errno)})")


def _install_seccomp_filter() -> None:
    """Install a seccomp-bpf filter denying the network syscall surface.

    Best-effort within the fail-closed contract: requires the optional
    ``seccomp`` (libseccomp) binding. If it is unavailable we DO NOT silently
    continue — the network namespace above is the hard kernel boundary, but the
    parent only stamps isolation_level="kernel" when BOTH succeed, so a missing
    seccomp binding downgrades to a hardening failure on Linux.
    """
    try:
        import seccomp
    except ImportError:  # pragma: no cover - depends on optional dep presence
        _fail_harden("libseccomp (python 'seccomp') not importable")
        return

    # Default ALLOW, then explicitly KILL the network/exec-escalation surface.
    flt = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
    for name in (
        "socket",
        "socketpair",
        "connect",
        "bind",
        "listen",
        "accept",
        "accept4",
        "sendto",
        "sendmsg",
        "recvfrom",
        "recvmsg",
        "ptrace",
    ):
        flt.add_rule(seccomp.KILL, name)
    flt.load()


def _apply_linux_hardening() -> None:
    if sys.platform != "linux":  # pragma: no cover - non-linux dev path
        return
    _enter_network_namespace()
    _install_seccomp_filter()


# --------------------------------------------------------------------------
# 2. Import allowlist meta-path finder (default-deny).
# --------------------------------------------------------------------------


# Heavy third-party packages that are on the allowlist but pull in deep
# transitive (often C-extension + stdlib) imports. Pre-importing them BEFORE the
# deny-finder is installed caches their whole dependency closure in sys.modules,
# so those transitive imports pass freely while the untrusted code is still
# blocked from requesting any NEW disallowed top-level package.
_PREWARM_PACKAGES = ("numpy", "scipy", "sympy", "pandas")

# Pure-Python stdlib modules on the allowlist lazily pull in private C-accelerator
# top-level modules (e.g. `json` -> `_json`, `random` -> `_random`,
# `collections` -> `_collections`) that are NOT themselves on the allowlist and
# would otherwise trip the default-deny finder on first use. Pre-importing every
# allowlisted module at bootstrap (BEFORE the finder installs) caches those
# accelerators in sys.modules so the agent's curated toolbox is actually usable;
# anything OFF the allowlist is still default-denied. These modules are the
# explicitly-curated safe set, so eager import has no security cost.


class _DenyImportFinder(importlib.abc.MetaPathFinder):
    """Reject any NEW top-level import whose package is not on the allowlist.

    Anything already resolved into ``sys.modules`` (the harness bootstrap, plus
    the pre-warmed scientific stack and its transitive deps) is exempt — the
    finder only fires for imports the untrusted code triggers that are not yet
    loaded, which is exactly the surface we must default-deny.
    """

    def __init__(self, allowed: frozenset[str]) -> None:
        self._allowed = allowed

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        del target
        top = fullname.split(".", 1)[0]
        if top in self._allowed:
            return None  # allowlisted top-level package; defer to normal finders
        if path is not None:
            return None  # a submodule of an already-resolving parent package
        _fail_policy(f"import of '{fullname}' is not on the sandbox allowlist")
        return None  # unreachable (os._exit above), satisfies the signature


def _install_import_allowlist(allowed: frozenset[str]) -> None:
    # Pre-warm heavy allowlisted packages so their transitive closure is cached,
    # then every other allowlisted module so its private C-accelerators (e.g.
    # `_json`) are cached too. Both run BEFORE the deny-finder installs, so the
    # curated toolbox imports freely while anything off the allowlist is denied.
    for name in (*_PREWARM_PACKAGES, *sorted(allowed)):
        # Optional dep absent in this environment is harmless — skip it.
        with contextlib.suppress(ImportError):
            __import__(name)
    # Prepend so our finder vetoes before the normal path/frozen finders run.
    sys.meta_path.insert(0, _DenyImportFinder(allowed))


# --------------------------------------------------------------------------
# 3. Write-root shim: refuse writes resolving outside the sandbox cwd.
# --------------------------------------------------------------------------

_WRITE_MODE_CHARS = frozenset("waxu+")


def _is_write_mode(mode: str) -> bool:
    return any(ch in _WRITE_MODE_CHARS for ch in mode)


def _resolve_inside(sandbox_root: Path, target: FileDescriptorOrPath) -> bool:
    if isinstance(target, int):
        # An existing fd (e.g. os.open result) — already vetted on open.
        return True
    resolved = Path(os.fsdecode(target))
    if not resolved.is_absolute():
        resolved = sandbox_root / resolved
    try:
        resolved = resolved.resolve()
    except OSError:
        return False
    return resolved == sandbox_root or sandbox_root in resolved.parents


_O_WRITE_MASK = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _install_write_shim(sandbox_root: Path) -> None:
    real_open = builtins.open
    real_os_open = os.open

    def guarded_open(
        file: FileDescriptorOrPath,
        mode: str = "r",
        *args: object,
        **kwargs: object,
    ) -> IO[Any]:
        if (
            isinstance(mode, str)
            and _is_write_mode(mode)
            and not _resolve_inside(sandbox_root, file)
        ):
            _fail_policy(f"write to '{file!r}' resolves outside the sandbox")
        return real_open(file, mode, *args, **kwargs)  # type: ignore[call-overload, no-any-return]

    def guarded_os_open(
        path: StrOrBytesPath,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if (flags & _O_WRITE_MASK) and not _resolve_inside(sandbox_root, path):
            _fail_policy(f"os.open write to '{path!r}' resolves outside the sandbox")
        return real_os_open(path, flags, mode, dir_fd=dir_fd)

    builtins.open = guarded_open  # type: ignore[assignment]
    os.open = guarded_os_open
    io.open = guarded_open  # type: ignore[assignment]


# --------------------------------------------------------------------------
# 4. Argv parsing + main.
# --------------------------------------------------------------------------


def _load_allowlist(allowlist_path: Path) -> frozenset[str]:
    # Parse a tiny subset of YAML by hand: this runs INSIDE the sandbox child,
    # and importing PyYAML here would have to be allowlisted (it is not, by
    # design — the sandbox toolbox is scientific, not a YAML engine). The
    # allowlist file format is fixed (see config/sandbox_imports.yaml): an
    # `allowed:` key followed by `  - name` list items.
    names: set[str] = set()
    in_allowed = False
    for raw in allowlist_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.strip() == "allowed:":
            in_allowed = True
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            if in_allowed:
                names.add(stripped[2:].strip())
            continue
        # A non-indented, non-list key ends the allowed block.
        if not line.startswith((" ", "\t")) and line.endswith(":"):
            in_allowed = False
    if not names:
        _fail_harden(f"sandbox import allowlist at {allowlist_path} is empty")
    return frozenset(names)


def _parse_args(argv: Sequence[str]) -> tuple[Path, Path, Path]:
    code_file: str | None = None
    output_root: str | None = None
    allowlist: str | None = None
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--code-file":
            code_file = argv[i + 1]
            i += 2
        elif token == "--output-root":
            output_root = argv[i + 1]
            i += 2
        elif token == "--allowlist":
            allowlist = argv[i + 1]
            i += 2
        else:
            _fail_harden(f"unknown sandbox_runner argument: {token}")
    if code_file is None or output_root is None or allowlist is None:
        _fail_harden("sandbox_runner requires --code-file, --output-root, --allowlist")
        raise SystemExit(EXIT_HARDEN_FAILED)  # pragma: no cover - _fail_harden exits
    return Path(code_file), Path(output_root), Path(allowlist)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    code_file, output_root, allowlist_path = _parse_args(args)

    sandbox_root = output_root.resolve()
    allowed = _load_allowlist(allowlist_path)

    # Read + compile the untrusted source with TRUSTED machinery FIRST, before
    # any defense is installed. compile() performs no imports, so the import
    # allowlist finder (installed below) only ever sees imports the untrusted
    # code requests at runtime — never the harness's own bootstrap imports.
    source = code_file.read_text(encoding="utf-8")
    compiled = compile(source, str(code_file), "exec")

    # Order matters: harden the kernel boundary, then the in-process shims, then
    # execute. Executing the compiled code inside THIS dedicated sandbox child
    # (a subprocess the parent launched) is the intended mechanism — the child
    # IS the isolation boundary. The parent never execs untrusted code in-process.
    _apply_linux_hardening()
    _install_write_shim(sandbox_root)
    _install_import_allowlist(allowed)

    namespace: dict[str, object] = {"__name__": "__main__", "__file__": str(code_file)}
    exec(compiled, namespace)  # noqa: S102 - the whole purpose of this isolated child
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
