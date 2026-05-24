# types.py — Value types for the state_machine orchestrator (spec 003 §3).
#
# These are the immutable enums, the GateResult record, and the dispatch seam
# (GateContext + GateDispatcher) that the orchestrator (api.py), the mock
# dispatchers (mock.py), and the live dispatchers (W2-B's gates.py) all share.
#
# They live in their own module so api.py and mock.py can each import them WITHOUT
# importing each other — there is no circular dependency and no function-local
# import anywhere in the package. The full surface is re-exported from
# factory.state_machine.api (the spec-named module) and from the package __init__,
# so every consumer imports them exactly as spec §3 shows:
#   from factory.state_machine.api import Gate, GateOutcome, GateResult, ...
#
# Shared artifacts (GapCandidate, EvidenceLedgerEntry, ...) are NOT defined here —
# they live in factory.artifacts.

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from factory.artifacts import ArtifactHash, Budget, CycleId, DomainScope, GapCandidate, HypothesisId
from factory.ledger import Ledger

# --------------------------------------------------------------------------
# Gate / outcome / terminal enums (spec §3 — verbatim values)
# --------------------------------------------------------------------------


class Gate(StrEnum):
    """The nine factory gates plus the run-loop terminate sentinel (spec §3)."""

    G0_DOMAIN = "G0"
    G1_FALSIFIABILITY = "G1"
    G1_5_SIMULABILITY = "G1.5"
    G2_WORTHINESS = "G2"
    G2_5_TRACTABILITY = "G2.5"
    G3_SURROGATE = "G3"
    G4_VALIDATION = "G4"
    G5_INTERPRETATION_AND_REVIEW = "G5"
    G6_HUMAN_APPROVAL = "G6"
    TERMINATE = "__terminate__"  # sentinel for the run-loop exit edge; never persisted


class GateOutcome(StrEnum):
    """The seven canonical gate outcomes (spec §3). No others exist."""

    PASS = "pass"
    FAIL = "fail"
    QUALIFIED = "qualified"  # passed with dissent / caveats
    PARKED = "parked"  # not failed, deferred to another path
    INTRACTABLE = "intractable"  # budget exhausted or G2.5 dry-run failed
    INCONCLUSIVE = "inconclusive"  # G4 portfolio non-decisive OR C4 weak
    OOD_ESCALATION = "ood_escalation"  # G3 surrogate flagged OOD candidate


class TerminalState(StrEnum):
    """The nine granular terminal states (spec §3).

    Mapped to the four-valued EvidenceResult by the canonical table in api.py
    (spec §5.4); the granular value is stored verbatim on
    EvidenceLedgerEntry.terminal_state.
    """

    PUBLISHED_EXTERNAL = "terminate_published_external"
    PUBLISHED_INTERNAL_ONLY = "terminate_published_internal_only"
    FALSIFIED = "terminate_falsified"
    INTRACTABLE = "terminate_intractable"
    INCONCLUSIVE = "terminate_inconclusive"
    DISCARDED = "terminate_discarded"
    PARKED_FOR_SCOPE_EXPANSION = "terminate_parked_for_scope_expansion"
    PARKED_FOR_LACK_OF_TOOLING = "terminate_parked_for_lack_of_tooling"
    DEDUP_SKIP = "terminate_dedup_skip"


# Carried on GateResult.metadata and threaded between gates by the run loop.
# Restricted to JSON scalars so the metadata round-trips into MANIFEST.json.
GateMetadataValue = str | bool | int | float


@dataclass(frozen=True, slots=True)
class GateResult:
    """The immutable outcome of one gate (spec §3 fields, verbatim).

    Attributes:
        gate: The gate that produced this result.
        outcome: One of the seven GateOutcome values.
        output_artifact_hash: Provenance hash of the artifact the gate emitted, or
            None for a pure check gate (G0, G1.5).
        duration_s: Wall-clock seconds the gate body ran.
        cost_usd: Dollar cost the gate incurred (LLM / compute).
        notes: Human-readable summary of why the outcome was reached.
        metadata: Cross-gate flags (qualified_track, skip_surrogate, skip_dedup,
            ...) the next gate's dispatcher reads.
        next_step: The resolved successor — a Gate (forward) or a TerminalState
            (cycle ends). Never the bare string "terminate".
    """

    gate: Gate
    outcome: GateOutcome
    output_artifact_hash: ArtifactHash | None
    duration_s: float
    cost_usd: float
    notes: str
    metadata: dict[str, GateMetadataValue]
    next_step: Gate | TerminalState


# --------------------------------------------------------------------------
# Per-gate config (config/state_machine/gates/<gate>.yaml, spec §4.2)
# --------------------------------------------------------------------------

GateConfigExtra = str | int | float | bool


@dataclass(frozen=True, slots=True)
class GateConfig:
    """Immutable per-gate configuration (one ``gates/<gate>.yaml`` file).

    Attributes:
        gate_id: The gate's string id (e.g. "G3"), matching its ``Gate`` value.
        timeout_seconds: Wall-clock budget for the gate body. ``0`` means no
            timeout (the unbounded G6 human gate, spec §8).
        implementing_module: Dotted module name that owns this gate's body. The
            field is informational — the live dispatcher is injected, not imported
            by name (the dispatch seam) — but is kept accurate so a reader of the
            YAML knows which module a gate maps to.
        required_artifacts: Artifact type names that must be present in the cycle's
            input map before the gate runs (``ArtifactNotFound`` otherwise).
        output_artifact: Artifact type name the gate emits, or ``None`` for a pure
            check gate (G0, G1.5).
        extra: Gate-specific scalar config (e.g. ``ood_threshold_percentile``,
            ``council_id``) keyed verbatim from the YAML.
    """

    gate_id: str
    timeout_seconds: int
    implementing_module: str
    required_artifacts: tuple[str, ...]
    output_artifact: str | None
    extra: dict[str, GateConfigExtra]


# --------------------------------------------------------------------------
# The dispatch seam (spec §5.2) — GateContext + GateDispatcher
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GateContext:
    """Everything a gate dispatcher needs to execute one gate, and nothing more.

    This is the seam between the orchestrator (which owns sequencing/persistence)
    and an implementing module's gate body (which owns the work). The state machine
    builds one GateContext per gate call and hands it to the resolved dispatcher;
    the dispatcher performs its module-specific work and returns a GateResult. A
    dispatcher MUST NOT mutate the run directory's MANIFEST/event log — persistence
    is the orchestrator's job — but MAY write its own output artifact via
    ``write_artifact_atomic(run_dir / "artifacts", artifact)`` and put the returned
    hash on ``GateResult.output_artifact_hash``.

    Attributes:
        gate: The gate being executed.
        cycle_id: The cycle this gate runs in.
        inputs: Artifact-type-name -> provenance hash for every artifact emitted so
            far this cycle (the GapCandidate, then each gate's output). A dispatcher
            resolves the hashes it needs and loads them with
            ``load_artifact_verified``.
        metadata: The accumulated cross-gate flags (qualified_track, skip_surrogate,
            skip_dedup) set by prior gates.
        config: The loaded per-gate config (timeout, required artifacts, extras).
        run_dir: The cycle directory (runs/<cycle-id>/); artifacts go under
            ``run_dir / "artifacts"`` and genver work under ``run_dir / "sandbox"``.
        ledger: The Evidence Ledger handle (G0 dedup, G3 training-data queries).
        domain_scope: The active scope (G1.5/G2.5 selector calls read it).
        budget: The per-cycle budget envelope (council/compute caps).
        mock_mode: True when running against scripted outcomes (no live calls).
    """

    gate: Gate
    cycle_id: CycleId
    inputs: Mapping[str, ArtifactHash]
    metadata: Mapping[str, GateMetadataValue]
    config: GateConfig
    run_dir: Path
    ledger: Ledger
    domain_scope: DomainScope
    budget: Budget
    mock_mode: bool


class GateDispatcher(Protocol):
    """A gate body: maps a GateContext to a GateResult (spec §5.2).

    The orchestrator holds a ``Mapping[Gate, GateDispatcher]``. Implementations:
      - live dispatchers built by the operator (W2-B's ``build_live_dispatchers``),
        which call the real council/selector/surrogate/fidelity/adapter modules;
      - mock dispatchers built from ``mock_outcomes.yaml`` (mock.py, mock_mode).

    A dispatcher raises a typed ``GateError`` subclass for a genuine infrastructure
    failure; a domain rejection (e.g. council ``reject``) is a normal ``FAIL``
    GateResult, not an exception. Budget exhaustion propagates uncaught (the run
    loop maps it to ``terminate_intractable``).

    The dispatcher's ``next_step`` is ignored by the orchestrator — routing is
    resolved authoritatively from ``gate_routes.yaml`` (SSOT). A dispatcher may set
    it to any successor (typically the gate's own terminate sentinel) for clarity.
    """

    def __call__(self, context: GateContext) -> GateResult: ...


# --------------------------------------------------------------------------
# Gap -> hypothesis fingerprint (dedup key, spec §5.6 / design RISK-1)
# --------------------------------------------------------------------------


def gap_hypothesis_fingerprint(gap: GapCandidate) -> HypothesisId:
    """Derive the stable hypothesis id used to key dedup for a GapCandidate.

    Spec §5.6 keys the G0 dedup pre-check by "the gap's hypothesis fingerprint",
    but a GapCandidate carries no hypothesis_id (it is minted at G1). This is the
    SINGLE definition of that fingerprint: a SHA-256 over the gap's identity-
    bearing fields (type, rationale, seed query). The G1 dispatcher (W2-B) MUST mint
    its HypothesisSpec.hypothesis_id from the same function so a prior cycle's ledger
    entry is found on re-entry (cross-module contract #4). Lives here (the shared
    value-types module) so the orchestrator, the mock dispatchers, and the live
    dispatchers all import the one definition without an import cycle.
    """
    material = f"{gap.gap_type.value}\x1f{gap.rationale}\x1f{gap.seed_query}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return HypothesisId(f"hyp-{digest[:32]}")
