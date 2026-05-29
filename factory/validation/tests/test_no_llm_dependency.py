"""No-LLM-dependency contract (spec 009 §3, §7): G4 must be deterministic, LLM-free.

A static import-graph scan asserts no module under `factory/validation/` imports a
council / LLM-client / literature module or any LLM SDK. This mirrors (and
fast-fails ahead of) the import-linter `forbidden` contract in pyproject.toml."""

from __future__ import annotations

import ast
from pathlib import Path

_VALIDATION_ROOT = Path(__file__).resolve().parents[1]
_FORBIDDEN_PREFIXES = (
    "factory.council",
    "factory.llm_client",
    "factory.literature",
    "anthropic",
    "openai",
    "google.generativeai",
)


def _imported_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            modules.add(node.module)
    return modules


def test_validation_package_imports_no_llm_modules() -> None:
    """Every .py file under factory/validation imports zero forbidden LLM modules."""
    offenders: dict[str, set[str]] = {}
    for path in _VALIDATION_ROOT.rglob("*.py"):
        modules = _imported_modules(path.read_text(encoding="utf-8"))
        forbidden = {
            module
            for module in modules
            if any(
                module == prefix or module.startswith(prefix + ".")
                for prefix in _FORBIDDEN_PREFIXES
            )
        }
        if forbidden:
            offenders[str(path.relative_to(_VALIDATION_ROOT))] = forbidden
    assert not offenders, f"validation must be LLM-free; offending imports: {offenders}"
