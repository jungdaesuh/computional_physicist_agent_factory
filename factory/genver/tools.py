"""Typed ReAct tool surface and validation helpers for generator-verifier turns.

Tool surface (spec 008 §2/§4.5) — the agent drives the spec-006 adapter for the
selected ``simulator_id`` to emit candidate boundaries:

  * ``query_db``      — read-only SQLite over the candidates ledger.
  * ``read_file``     — read a sandbox file (O_NOFOLLOW, byte-capped).
  * ``list_files``    — glob the sandbox (symlinks dropped).
  * ``run_python``    — write candidate-generating Python; it runs in the
                        hardened sandbox and emits ``candidate_<n>.json`` boundary
                        dicts via the injected ``propose_candidate`` helper. The
                        TRUSTED parent then runs the adapter/simulator on each.
  * ``write_candidate``— write one canonicalized boundary dict directly to staging.
  * ``write_notes``   — overwrite the cycle scratchpad (<=64 KB).
  * ``done``          — terminal: end the cycle.
  * ``stop_run``      — terminal: end the cycle AND write runs/<cycle>/STOP.

``validate_python_safety`` is the static fail-closed gate for ``run_python`` /
``write_candidate`` code; it stays the UNTRUSTED-codegen control (the adapter's
first-party solvers run through the separate trusted path, never via this gate).
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

import sqlglot

# Builtins that enable arbitrary code execution or dynamic import — denied
# unconditionally by the static AST safety gate regardless of the import
# allowlist. These are the in-process escape hatches the subprocess + import
# denylist cannot otherwise see.
_DENIED_BUILTINS: frozenset[str] = frozenset(
    {"exec", "eval", "compile", "__import__", "globals", "vars", "memoryview"}
)

# Dangerous module attributes (denied even when the module's top-level package is
# permitted at import time — e.g. `os` is importable for os.path, but os.system
# is a shell-exec escape). Keyed by "<module>.<attr>".
_DENIED_ATTRS: frozenset[str] = frozenset(
    {
        "os.system",
        "os.popen",
        "os.fork",
        "os.forkpty",
        "os.exec",
        "os.execl",
        "os.execle",
        "os.execlp",
        "os.execlpe",
        "os.execv",
        "os.execve",
        "os.execvp",
        "os.execvpe",
        "os.spawn",
        "os.spawnl",
        "os.spawnle",
        "os.spawnlp",
        "os.spawnlpe",
        "os.spawnv",
        "os.spawnve",
        "os.spawnvp",
        "os.spawnvpe",
        "os.setuid",
        "os.setgid",
        "os.kill",
        "os.killpg",
        "os.putenv",
        "os.abort",
        "os._exit",
        "subprocess.run",
        "subprocess.Popen",
        "subprocess.call",
        "sys.modules",
        "sys._getframe",
        "importlib.import_module",
    }
)

# Modules whose mere import is always denied by the static gate (raw syscall /
# native-code / network surface), independent of the configurable allowlist.
_ALWAYS_DENIED_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "ssl",
        "ctypes",
        "cffi",
        "mmap",
        "multiprocessing",
        "importlib",
        "imp",
        "pickle",
        "shelve",
        "marshal",
        "urllib",
        "http",
        "ftplib",
        "smtplib",
        "telnetlib",
        "requests",
        "httpx",
        "aiohttp",
        "asyncio",
        "threading",
        "_thread",
        "pty",
    }
)

# write-mode flags for the open() static check.
_WRITE_MODE_CHARS: frozenset[str] = frozenset("waxu+")

# Names the sandbox injects into the run_python namespace (the trusted candidate
# emission seam). They are NOT module imports and must not be flagged as
# undefined-name escapes by the safety gate — the gate only inspects imports /
# denied builtins / write-escapes, so these need no special-casing, but we name
# them here as the single source of truth for the prompt + the injection.
CANDIDATE_EMIT_NAME = "propose_candidate"


class GenVerToolName(StrEnum):
    """The eight-tool ReAct surface exposed to the generator-verifier loop."""

    QUERY_DB = "query_db"
    READ_FILE = "read_file"
    LIST_FILES = "list_files"
    RUN_PYTHON = "run_python"
    WRITE_CANDIDATE = "write_candidate"
    WRITE_NOTES = "write_notes"
    DONE = "done"
    STOP_RUN = "stop_run"


# Terminal tools end the cycle; read tools may not be bundled with a terminal.
TERMINAL_TOOLS: frozenset[GenVerToolName] = frozenset(
    {GenVerToolName.DONE, GenVerToolName.STOP_RUN}
)


@dataclass(frozen=True)
class ToolSpec:
    """Static tool contract shown to the ReAct agent."""

    name: GenVerToolName
    description: str
    required_inputs: tuple[str, ...]


@dataclass(frozen=True)
class ToolCall:
    """One requested ReAct tool invocation."""

    name: GenVerToolName
    arguments: Mapping[str, str]


@dataclass(frozen=True)
class ToolValidation:
    """Validation result for source or SQL proposed by the agent."""

    valid: bool
    diagnostic: str


REACT_TOOL_SURFACE: tuple[ToolSpec, ...] = (
    ToolSpec(
        GenVerToolName.QUERY_DB,
        "Run one read-only SELECT/WITH/EXPLAIN against the candidates ledger.",
        ("sql",),
    ),
    ToolSpec(GenVerToolName.READ_FILE, "Read a sandbox file.", ("path",)),
    ToolSpec(GenVerToolName.LIST_FILES, "List sandbox files matching a glob.", ("glob",)),
    ToolSpec(
        GenVerToolName.RUN_PYTHON,
        "Run Python that proposes candidate boundaries via propose_candidate(dict); "
        "the adapter then runs the simulator on each.",
        ("code",),
    ),
    ToolSpec(
        GenVerToolName.WRITE_CANDIDATE,
        "Write one canonicalized candidate boundary (control-knob dict) to staging.",
        ("boundary",),
    ),
    ToolSpec(GenVerToolName.WRITE_NOTES, "Overwrite the cycle scratchpad notes.", ("content",)),
    ToolSpec(GenVerToolName.DONE, "Finish the cycle.", ("reason",)),
    ToolSpec(
        GenVerToolName.STOP_RUN,
        "Finish the cycle and request a continuous-run halt.",
        ("reason",),
    ),
)


def react_tool_surface() -> tuple[ToolSpec, ...]:
    """Return the stable eight-tool ReAct surface."""
    return REACT_TOOL_SURFACE


def validate_tool_call(call: ToolCall) -> ToolValidation:
    """Validate that all required arguments for a tool are present and non-empty."""
    spec_by_name = {spec.name: spec for spec in REACT_TOOL_SURFACE}
    spec = spec_by_name[call.name]
    missing = tuple(key for key in spec.required_inputs if call.arguments.get(key, "") == "")
    if missing:
        return ToolValidation(False, f"missing required input(s): {', '.join(missing)}")
    return ToolValidation(True, "ok")


def validate_python_ast(source: str) -> ToolValidation:
    """Validate Python syntax using the standard AST parser (syntax only).

    This is NOT a security control — use ``validate_python_safety`` for the
    fail-closed gate that must pass before untrusted code is written or run.
    """
    try:
        ast.parse(source)
    except SyntaxError as exc:
        return ToolValidation(False, f"python syntax error: {exc.msg}")
    return ToolValidation(True, "ok")


def _dotted_name(node: ast.expr) -> str | None:
    """Resolve a (possibly dotted) attribute/name chain to "a.b.c", else None."""
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _is_write_open(call: ast.Call) -> bool:
    """Return True if a call is open(...) in a write mode."""
    func = call.func
    name = func.id if isinstance(func, ast.Name) else None
    if name != "open":
        return False
    mode: str | None = None
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
        value = call.args[1].value
        mode = value if isinstance(value, str) else None
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            mode = kw.value.value if isinstance(kw.value.value, str) else mode
    if mode is None:
        return False
    return any(ch in _WRITE_MODE_CHARS for ch in mode)


def _open_target_escapes(call: ast.Call) -> bool:
    """Return True if a write-mode open() targets an absolute or '..' path literal."""
    if not call.args or not isinstance(call.args[0], ast.Constant):
        return False  # non-literal target — runtime shim + cwd contain it
    target = call.args[0].value
    if not isinstance(target, str):
        return False
    return target.startswith("/") or target.startswith("..") or "/../" in target or "\\" in target


class _SafetyVisitor(ast.NodeVisitor):
    """Collect static safety violations in an untrusted Python source tree."""

    def __init__(self, allowed_imports: frozenset[str]) -> None:
        self._allowed = allowed_imports
        self.violations: list[str] = []

    def _check_import_name(self, top: str) -> None:
        if top in _ALWAYS_DENIED_IMPORTS:
            self.violations.append(f"import of '{top}' is denied (raw syscall/network surface)")
        elif top not in self._allowed:
            self.violations.append(f"import of '{top}' is not on the sandbox allowlist")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_import_name(alias.name.split(".", 1)[0])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is not None and node.level == 0:
            self._check_import_name(node.module.split(".", 1)[0])
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name) and func.id in _DENIED_BUILTINS:
            self.violations.append(f"call to '{func.id}' is denied (dynamic code execution)")
        dotted = _dotted_name(func)
        if dotted is not None:
            for denied in _DENIED_ATTRS:
                if dotted == denied or dotted.startswith(denied + "."):
                    self.violations.append(f"call to '{dotted}' is denied")
                    break
        if _is_write_open(node) and _open_target_escapes(node):
            self.violations.append("write-mode open() to an absolute or '..' path is denied")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # Catches `getattr`-free attribute *references* to denied surfaces even
        # when not directly called (e.g. aliasing os.system to a variable).
        dotted = _dotted_name(node)
        if dotted is not None and dotted in _DENIED_ATTRS:
            self.violations.append(f"reference to '{dotted}' is denied")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in _DENIED_BUILTINS:
            self.violations.append(f"reference to builtin '{node.id}' is denied")
        # Dunder access used for sandbox escape (e.g. ().__class__.__bases__...).
        self.generic_visit(node)


def validate_python_safety(source: str, allowed_imports: frozenset[str]) -> ToolValidation:
    """Fail-closed static safety gate for untrusted Python (the security control).

    Parses the source and walks the AST, rejecting (default-deny):
      * imports of any top-level package NOT on ``allowed_imports`` and any
        always-denied raw-syscall/network module;
      * dynamic-execution builtins (exec/eval/compile/__import__/globals/vars);
      * dangerous module attributes (os.system, subprocess.*, sys.modules, ...);
      * write-mode open() to an absolute or '..' path literal.

    Returns ``valid=False`` with a diagnostic listing every violation found.
    Syntax errors are surfaced as a violation too (a non-parseable harness is
    never safe to run). This runs BEFORE any run_python / write_candidate dispatch.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return ToolValidation(False, f"python syntax error: {exc.msg}")
    visitor = _SafetyVisitor(allowed_imports)
    visitor.visit(tree)
    if visitor.violations:
        return ToolValidation(False, "; ".join(visitor.violations))
    return ToolValidation(True, "ok")


def validate_sql(sql: str, *, dialect: str | None = None) -> ToolValidation:
    """Validate that ``sql`` is a single read-only SELECT/WITH/EXPLAIN statement.

    The query_db tool is read-only by contract; the read-only SQLite connection
    is the hard boundary, but this parse-level gate rejects multi-statement and
    non-read SQL LOUDLY before the connection ever sees it (defense in depth).
    """
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.ParseError as exc:
        return ToolValidation(False, f"sql parse error: {exc}")
    non_empty = [s for s in statements if s is not None]
    if len(non_empty) != 1:
        return ToolValidation(False, "query_db accepts exactly one SQL statement")
    head = non_empty[0]
    if head.key.upper() not in {"SELECT", "WITH", "UNION", "EXPLAIN"}:
        return ToolValidation(
            False, f"query_db allows only SELECT/WITH/EXPLAIN, got {head.key.upper()}"
        )
    return ToolValidation(True, "ok")


__all__ = [
    "CANDIDATE_EMIT_NAME",
    "GenVerToolName",
    "REACT_TOOL_SURFACE",
    "TERMINAL_TOOLS",
    "ToolCall",
    "ToolSpec",
    "ToolValidation",
    "react_tool_surface",
    "validate_python_ast",
    "validate_python_safety",
    "validate_sql",
    "validate_tool_call",
]
