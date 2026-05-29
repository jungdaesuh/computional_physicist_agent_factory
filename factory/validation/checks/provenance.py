# provenance.py — Check 9: provenance hashing (spec 009 §5.9).
#
# The last-line check. Asserts every field required for a complete ProvenanceBlock
# is populated AND assembles that exact block — this check is the SSOT for the
# provenance content written to the ledger (spec 012). A null required field, a
# zero/placeholder hash, or a mismatch against the candidate/experiment ids raises
# ProvenanceIncomplete (the gate refuses to write the ledger entry).

from __future__ import annotations

import time
from dataclasses import dataclass

from factory.artifacts import CheckId, CheckOutcome, ProvenanceBlock, SimulatorId
from factory.validation.checks.common import DetailValue, make_outcome

_ZERO_HASH = "0" * 64


@dataclass(frozen=True)
class ProvenanceResult:
    """The outcome plus the assembled block (mirrored into the result + ledger)."""

    outcome: CheckOutcome
    provenance: ProvenanceBlock


def check_provenance(
    *,
    code_hash: str,
    env_hash: str,
    input_hash: str,
    seed: int | None,
    simulator_id: str,
    expected_simulator_id: str,
    simulator_version: str,
    candidate_simulator_version: str,
    container_sha: str,
    candidate_container_sha: str,
) -> ProvenanceResult:
    """Validate every provenance field and assemble the canonical ProvenanceBlock."""
    started = time.perf_counter()
    missing: list[str] = []
    details: dict[str, DetailValue] = {}

    _require(missing, details, "code_hash", code_hash)
    _require(missing, details, "env_hash", env_hash)
    _require(missing, details, "input_hash", input_hash)
    if seed is None:
        # Phase-A seedless runs are forbidden.
        missing.append("seed")
        details["seed.missing"] = True

    if not simulator_id:
        missing.append("simulator_id")
    elif simulator_id != expected_simulator_id:
        missing.append("simulator_id")
        details["simulator_id.mismatch"] = f"{simulator_id!r}!={expected_simulator_id!r}"

    if not simulator_version or simulator_version != candidate_simulator_version:
        missing.append("simulator_version")
    _require_sha(missing, details, "container_sha", container_sha)
    if container_sha != candidate_container_sha:
        if "container_sha" not in missing:
            missing.append("container_sha")
        details["container_sha.mismatch"] = True

    passed = not missing
    if missing:
        details["missing_fields"] = ",".join(sorted(set(missing)))

    block = ProvenanceBlock(
        code_hash=code_hash,
        env_hash=env_hash,
        input_hash=input_hash,
        seed=seed,
        simulator_id=SimulatorId(simulator_id) if simulator_id else None,
        simulator_version=simulator_version or None,
        container_sha=container_sha or None,
    )
    outcome = make_outcome(
        check_id=CheckId.PROVENANCE,
        passed=passed,
        duration_seconds=time.perf_counter() - started,
        details=details,
        provenance=block,
        error_class=None if passed else "ProvenanceIncomplete",
    )
    return ProvenanceResult(outcome=outcome, provenance=block)


def _require(
    missing: list[str], details: dict[str, DetailValue], field: str, value: str
) -> None:
    """A required hash must be non-empty and not the all-zero placeholder."""
    if not value or value == _ZERO_HASH:
        missing.append(field)
        details[f"{field}.missing"] = True


def _require_sha(
    missing: list[str], details: dict[str, DetailValue], field: str, value: str
) -> None:
    """container_sha must be a well-formed sha256:-prefixed digest (W2 §2.3 note)."""
    if not value or not value.startswith("sha256:") or len(value) <= len("sha256:"):
        missing.append(field)
        details[f"{field}.malformed"] = True


__all__ = ["ProvenanceResult", "check_provenance"]
