# holdout_isolation.py — `verify-holdout-isolation` engine (spec 009 §5.5.1, §7).
#
# The held-out-symmetry defense rests entirely on the symmetry fixture directory
# being INVISIBLE to code-gen. This static scan asserts that no code-gen-visible
# surface references the symmetry directory:
#   1. no genver config / allowlist file names the symmetry directory;
#   2. no committed prompt template references it;
#   3. no committed candidate context under runs/ references it.
# A violation raises IsolationViolation; the CI step fails the build (merge blocked).

from __future__ import annotations

from pathlib import Path

from factory.validation.errors import HeldoutLeakDetected

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SYMMETRY_REL = "factory/validation/fixtures/symmetry"
_SYMMETRY_MARKERS = (_SYMMETRY_REL, "fixtures/symmetry", "fixtures.symmetry")

# Code-gen-visible surfaces to scan (read-only). Prompts/allowlist live under
# genver; committed candidate contexts live under runs/.
_GENVER_CONFIG = _REPO_ROOT / "factory" / "genver" / "config"
_GENVER_PROMPTS = _REPO_ROOT / "factory" / "genver" / "prompts"
_RUNS_ROOT = _REPO_ROOT / "runs"


class IsolationViolation(HeldoutLeakDetected):
    """A code-gen-visible surface references the held-out symmetry directory."""


def verify_holdout_isolation(*, repo_root: Path | None = None) -> tuple[str, ...]:
    """Assert the symmetry directory is invisible to code-gen; return ok-line report.

    Raises IsolationViolation on the first leak found. Returns the human-readable
    confirmation lines (mirrors the runbook §2.4 healthy output) on success."""
    root = repo_root or _REPO_ROOT
    genver_config = root / "factory" / "genver" / "config"
    genver_prompts = root / "factory" / "genver" / "prompts"
    runs_root = root / "runs"

    _scan_tree(genver_config, "genver config/allowlist")
    _scan_tree(genver_prompts, "genver prompt template")
    _scan_tree(runs_root, "committed candidate_context", suffixes=(".json", ".jsonl", ".yaml"))

    return (
        "symmetry fixture dir not in code-gen allowlist",
        "no prompt template references symmetry directory",
        "no committed candidate_context references symmetry directory",
    )


def _scan_tree(
    directory: Path, surface: str, *, suffixes: tuple[str, ...] = (".yaml", ".yml", ".txt", ".md")
) -> None:
    """Raise IsolationViolation if any text file under `directory` names the symmetry dir."""
    if not directory.is_dir():
        return
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(marker in text for marker in _SYMMETRY_MARKERS):
            raise IsolationViolation(
                f"{surface} {path} references the held-out symmetry directory "
                f"({_SYMMETRY_REL}); the invariant-hacking defense is compromised"
            )


__all__ = ["IsolationViolation", "verify_holdout_isolation"]
