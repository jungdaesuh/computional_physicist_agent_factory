# c5_decision.py — The measurable, content-addressed record of one C5 decision (spec 003 §5.5).
#
# Spec 003 §5.5:369 and spec 012:677 require that "C5 outcomes are written as
# CouncilVerdict to the Ledger". The CouncilVerdict captures the deliberation; this
# record captures what the C5 *scheduler* MEASURED and APPLIED on the back of that
# verdict — the load-bearing "measurable decisions" surface for the slow-cadence human
# spot-check audit:
#
#   - the chairman_decision (approve / qualified / reject / no_consensus) and the
#     verdict that carried it (session_id + verdict hash), so the record links to its
#     deliberation;
#   - the MEASURED retire signal it deliberated over — every SaturatedCluster row shown
#     to the council, each tagged with whether the decision RETIRED it (the council named
#     that cluster's hypothesis_id in a ``Retire-cluster`` directive — SPEC §3.3) or
#     RETAINED it (GC.3/G2 "retire-saturated is measurable end-to-end");
#   - the applied scope SHIFTS on BOTH axes (added/removed allowed_domains AND
#     added/removed allowed_simulator_ids — SPEC §2's two scope axes);
#   - the budget directive the council set, if any, and whether set_cap accepted or
#     rejected it (an over-aggregate per-hypothesis cap is recorded as rejected, never
#     silently dropped — spec 013 §4.1);
#   - the informational expansion-criteria evaluations the council saw.
#
# It is an ``_ArtifactBase`` so it is content-addressed, immutable, and verify-on-read
# exactly like every other factory artifact (one hashing/persistence SSOT). The C5
# scheduler (``factory.state_machine.api``) builds + persists it each due tick under
# ``<artifact_root>/_c5/decisions/<hash>.json``; the ledger surfaces it for audit via
# ``Ledger.list_c5_decisions``.

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory.artifacts import HypothesisId, SimulatorId, _ArtifactBase

# The four chairman decisions a C5 verdict can carry (mirrors
# ``CouncilVerdict.chairman_decision``); the record stores it verbatim so the audit reads
# what the council decided without re-loading the verdict.
C5ChairmanDecision = Literal["approve", "reject", "qualified", "no_consensus"]


class C5DomainShiftRecord(BaseModel):
    """One applied domain shift: ``domain`` was added to / removed from the scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domain: str
    action: Literal["add", "remove"]
    rationale: str
    strategy_sha: str


class C5SimulatorShiftRecord(BaseModel):
    """One applied simulator-id shift: ``simulator_id`` was added to / removed from scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    simulator_id: SimulatorId
    action: Literal["add", "remove"]
    rationale: str
    strategy_sha: str


class C5SaturatedClusterDecision(BaseModel):
    """A MEASURED saturated cluster shown to the council, tagged retired vs retained (G2).

    Mirrors the load-bearing fields of ``factory.ledger.SaturatedCluster`` (the measured
    signal) plus ``retired``: True iff this decision retired the cluster — the council named
    its ``hypothesis_id`` in a ``Retire-cluster`` directive (SPEC §3.3, a distinct action
    from contracting a domain). The tie is on the hypothesis_id axis (the SAME identifier the
    saturation query keys on), so "retire-saturated" is auditable end-to-end against the rows
    the council actually saw — never a domain-name coincidence.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    hypothesis_id: HypothesisId
    attempt_count: int
    negative_fraction: float
    mean_surprise_bits: float
    retired: bool


class C5CriterionEvaluationRecord(BaseModel):
    """The informational evaluation of one expansion criterion the council saw (§5.5).

    ``met`` is tri-state (True/False for a structured criterion, None for a note or an
    unevaluable one) — recorded verbatim from ``CriterionEvaluation`` so the audit sees the
    same signal the council judged over, never a coercion.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    raw: str
    met: bool | None
    observed: float | None
    detail: str


class C5BudgetDirectiveRecord(BaseModel):
    """A C5 ``Set-hypothesis-budget`` directive and whether ``set_cap`` applied it.

    ``applied`` is True when the per-hypothesis cap was set; False when the tracker
    rejected it (e.g. the requested per-hypothesis USD exceeds the aggregate cap, which
    ``BudgetTracker.set_cap`` refuses with ``BudgetConfigError``). ``rejection_reason``
    carries the loud rejection message on a rejected directive (None when applied), so a
    refused budget change is auditable rather than silently lost. ``applied`` is also
    False with ``rejection_reason=None`` for the offline no-op path (a directive was
    parsed but no ``budget_tracker`` was injected).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    per_hypothesis_usd: float
    rationale: str
    strategy_sha: str
    applied: bool
    rejection_reason: str | None = None


class C5DecisionRecord(_ArtifactBase):
    """The content-addressed, measurable record of one applied C5 program-direction decision.

    See the module docstring. Built + persisted by the C5 scheduler each due tick; the
    chairman decision is applied to the scope verbatim (never overridden — SPEC.md §1.1),
    and this record is the durable, auditable account of WHAT was measured and applied.
    """

    chairman_decision: C5ChairmanDecision
    session_id: str
    verdict_hash: str
    qualified_track: bool
    domain_shifts: tuple[C5DomainShiftRecord, ...]
    simulator_shifts: tuple[C5SimulatorShiftRecord, ...]
    saturated_clusters: tuple[C5SaturatedClusterDecision, ...]
    criteria_evaluations: tuple[C5CriterionEvaluationRecord, ...]
    budget_directives: tuple[C5BudgetDirectiveRecord, ...]


__all__ = [
    "C5BudgetDirectiveRecord",
    "C5ChairmanDecision",
    "C5CriterionEvaluationRecord",
    "C5DecisionRecord",
    "C5DomainShiftRecord",
    "C5SaturatedClusterDecision",
    "C5SimulatorShiftRecord",
]
