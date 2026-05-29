# holdout_leak.py — Pre-flight C0: held-out fixture leak detection (spec 009 §5.5.1).
#
# The ONLY abort allowed before the nine checks run. If any path the code-gen READ
# (`candidate_context_paths`) is under the held-out symmetry fixture tree, the
# anti-invariant-hacking defense is compromised — raise HeldoutLeakDetected and run
# NO checks (hard-halt the cycle). A leak means the defense is gone, not that this
# one candidate is bad; do not retry, do not loosen the detector.

from __future__ import annotations

from pathlib import Path

from factory.validation.errors import HeldoutLeakDetected

_SYMMETRY_MARKER = ("fixtures", "symmetry")


def verify_no_holdout_leak(context_paths: tuple[Path, ...]) -> None:
    """Raise HeldoutLeakDetected if any read path touches a symmetry fixture dir.

    The match is structural: a path is a leak iff its resolved parts contain the
    consecutive ('fixtures', 'symmetry') marker (e.g.
    `factory/validation/fixtures/symmetry/<domain>/<case>.yaml`)."""
    for path in context_paths:
        if _is_symmetry_path(path):
            raise HeldoutLeakDetected(
                f"code-gen context referenced held-out symmetry fixture path {path}; "
                "the invariant-hacking defense is compromised — hard-halt the cycle and audit"
            )


def _is_symmetry_path(path: Path) -> bool:
    parts = path.parts
    marker_len = len(_SYMMETRY_MARKER)
    for index in range(len(parts) - marker_len + 1):
        if tuple(parts[index : index + marker_len]) == _SYMMETRY_MARKER:
            return True
    return False


__all__ = ["verify_no_holdout_leak"]
