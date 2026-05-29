# canonicalize.py — the promotion-gate verifier (spec 008 §5.6 / C2).
#
# The loop owns NO scientific verification (that is the downstream surrogate +
# validation portfolio, specs 010/009). Its only "verifier" is this mechanical
# promotion gate: a candidate is a control-parameter dict the agent proposed for
# the chosen simulator (the values the adapter runs the experiment on). Two
# steps, both deterministic and side-effect-free:
#
#   1. canonicalize_candidate — produce a stable, key-sorted, numerically-coerced
#      representation so the content sha256 is reproducible across runs and the
#      dedup key is well-defined.
#   2. sanitize_candidate — reject NaN / Inf / non-finite / non-JSON-scalar
#      values LOUDLY (integrity boundary). A candidate that survives is safe to
#      enqueue; a candidate that fails blocks the WHOLE all-or-none promotion.
#
# This is intentionally domain-agnostic (it does not assume stellarator boundary
# arrays): a candidate is a flat mapping of control knobs the adapter's
# ExperimentSpec.control_definition.baseline_config accepts. The spec's
# stellarator "zero r_cos[0][n<0] / z_sin[0][n<=0]" symmetry canonicalization is
# a per-domain refinement layered ON this gate by the adapter, not by the loop.

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Final

from factory.genver.errors import CandidateValidationError

CandidateScalar = str | int | float | bool
CanonicalCandidate = dict[str, CandidateScalar]

# A candidate filename the agent writes via write_candidate / run_python.
_CANDIDATE_PREFIX: Final = "candidate_"
_CANDIDATE_SUFFIX: Final = ".json"


def is_candidate_filename(name: str) -> bool:
    """Return True for the canonical ``candidate_<n>.json`` staging filename."""
    if not (name.startswith(_CANDIDATE_PREFIX) and name.endswith(_CANDIDATE_SUFFIX)):
        return False
    middle = name[len(_CANDIDATE_PREFIX) : -len(_CANDIDATE_SUFFIX)]
    return middle.isdigit()


def candidate_filename(index: int) -> str:
    """Return the canonical staging filename for candidate ``index``."""
    return f"{_CANDIDATE_PREFIX}{index}{_CANDIDATE_SUFFIX}"


def canonicalize_candidate(boundary: Mapping[str, object]) -> CanonicalCandidate:
    """Return a key-sorted, scalar-coerced candidate dict.

    Raises ``CandidateValidationError`` if the input is not a flat mapping of
    JSON scalars (str/int/float/bool) — nested structures, ``None``, and
    arbitrary objects are rejected at this boundary so the staged candidate is a
    well-formed control-knob set the adapter can run.
    """
    if not isinstance(boundary, Mapping):
        raise CandidateValidationError(
            (f"candidate must be a JSON object, got {type(boundary).__name__}",)
        )
    canonical: CanonicalCandidate = {}
    failures: list[str] = []
    for key in sorted(str(k) for k in boundary):
        value = boundary[key]
        # bool is a subclass of int — both round-trip as JSON scalars unchanged.
        if isinstance(value, (bool, int, float, str)):
            canonical[key] = value
        else:
            failures.append(f"value for {key!r} is not a JSON scalar ({type(value).__name__})")
    if failures:
        raise CandidateValidationError(tuple(failures))
    return canonical


def sanitize_candidate(candidate: Mapping[str, CandidateScalar], *, name: str) -> None:
    """Reject NaN / Inf / non-finite float values in a canonicalized candidate.

    LOUD integrity boundary: numerically-degenerate candidates are exactly the
    "plausible-looking but physically broken" inputs the loop must NOT promote.
    Raises ``CandidateValidationError`` listing every offending key, prefixed by
    the candidate ``name`` so the all-or-none caller can report which file
    failed.
    """
    failures: list[str] = [
        f"{name}: {key} is non-finite ({value!r})"
        for key, value in candidate.items()
        if isinstance(value, float) and not math.isfinite(value)
    ]
    if failures:
        raise CandidateValidationError(tuple(failures))


def candidate_sha256(candidate: CanonicalCandidate) -> str:
    """Return the content sha256 of a canonicalized candidate (the dedup key)."""
    payload = json.dumps(candidate, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_validate_canonicalize(name: str, raw_text: str) -> tuple[CanonicalCandidate, str]:
    """Parse + canonicalize + sanitize one staged candidate file.

    Returns ``(canonical_candidate, sha256)``. Raises
    ``CandidateValidationError`` (prefixed with ``name``) on a JSON parse error,
    a non-object body, a non-scalar value, or a non-finite number — the single
    chokepoint promote_atomic runs over every staged file.
    """
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CandidateValidationError((f"{name}: invalid JSON ({exc})",)) from exc
    if not isinstance(parsed, Mapping):
        raise CandidateValidationError((f"{name}: candidate body must be a JSON object",))
    canonical = canonicalize_candidate(parsed)
    sanitize_candidate(canonical, name=name)
    return canonical, candidate_sha256(canonical)


__all__ = [
    "CanonicalCandidate",
    "CandidateScalar",
    "candidate_filename",
    "candidate_sha256",
    "canonicalize_candidate",
    "is_candidate_filename",
    "load_validate_canonicalize",
    "sanitize_candidate",
]
