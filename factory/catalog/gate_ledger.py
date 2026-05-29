# gate_ledger.py — Durable, content-addressed onboarding-decision audit ledger.
#
# spec 004 §5.9 + the catalog-onboarding runbook are explicit: Phase A and Phase B are
# NOT separate code paths — the only difference is *who clicked merge*. So the human
# approval is NOT an in-code branch in onboard(); it is an AUDITABLE, PERSISTED record
# the operator consults out-of-band before invoking onboard(). This module owns that
# audit substrate.
#
# The decision is persisted as an APPEND-ONLY JSONL ledger (one content-hashed line per
# decision) under the catalog-local control location runs/catalog/<simulator_id>/
# onboarding/decisions.jsonl — mirroring the JSONL + verify-on-read discipline used by
# factory.ledger / factory.telemetry. Each line carries the SHA-256 of its canonical-JSON
# body; the reader recomputes and compares on read and raises loudly on a mismatch (the
# record is an integrity boundary — a tampered or truncated approval must never be
# silently honoured). The decision is bound to the candidate's manifest_hash, which is the
# exact content the operator approved.

from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from factory.catalog.errors import OnboardingDecisionLedgerCorrupted
from factory.catalog.gate import GateDecision, HumanGateRecord

# The catalog-local control root holding per-simulator onboarding decisions. Mirrors the
# runs/catalog/<simulator_id>/... layout the license-audit and smoke artifacts already use.
ONBOARDING_DECISION_ROOT: Path = Path("runs/catalog")


class OnboardingDecisionRecord(BaseModel):
    """One persisted human onboarding decision, bound to a manifest_hash.

    Frozen and content-addressed: ``record_hash`` is the SHA-256 of the canonical-JSON
    projection of every other field (see ``compute_decision_hash``), recomputed and
    verified on read. ``manifest_hash`` is the candidate manifest content the human
    approved/rejected — the binding the operator keys on.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest_hash: str
    simulator_id: str
    reviewer_id: str
    decision: GateDecision
    reason: str
    decided_at: datetime.datetime
    record_hash: str


def compute_decision_hash(record: OnboardingDecisionRecord) -> str:
    """Deterministic SHA-256 over the decision body, excluding ``record_hash`` itself.

    Mirrors ``factory.catalog.api.compute_manifest_hash``: canonical JSON
    (sorted keys, compact separators) over ``model_dump(mode="json")``.
    """
    payload = record.model_dump(exclude={"record_hash"}, mode="json")
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def _decision_ledger_path(control_root: Path, simulator_id: str) -> Path:
    """Canonical append-only ledger path for one simulator's onboarding decisions."""
    return Path(control_root) / simulator_id / "onboarding" / "decisions.jsonl"


def record_onboarding_decision(
    gate_record: HumanGateRecord,
    control_root: Path = ONBOARDING_DECISION_ROOT,
) -> OnboardingDecisionRecord:
    """Persist a human gate decision as one content-hashed, append-only ledger line.

    Explicit, named side effect: appends to runs/catalog/<simulator_id>/onboarding/
    decisions.jsonl (created on first decision) and returns the persisted, content-
    addressed record. The pure ``HumanGateRecord`` produced by ``gate.approve_onboarding``
    / ``gate.reject_onboarding`` is the SSOT for the decision content; this function only
    binds it to the manifest_hash, seals it with a record_hash, and writes it durably.
    """
    sealed = _seal(
        OnboardingDecisionRecord(
            manifest_hash=gate_record.proposal_hash,
            simulator_id=gate_record.simulator_id,
            reviewer_id=gate_record.reviewer_id,
            decision=gate_record.decision,
            reason=gate_record.reason,
            decided_at=gate_record.decided_at,
            record_hash="",
        )
    )
    ledger_path = _decision_ledger_path(control_root, sealed.simulator_id)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(sealed.model_dump_json() + "\n")
    return sealed


def onboarding_decision(
    manifest_hash: str,
    control_root: Path = ONBOARDING_DECISION_ROOT,
) -> OnboardingDecisionRecord | None:
    """Return the latest persisted decision bound to ``manifest_hash`` (None if absent).

    The operator consults this before invoking ``onboard()`` to confirm the exact
    manifest content was approved. ``manifest_hash`` is globally unique by content, so the
    reader scans every per-simulator ledger under ``control_root`` for a matching line and
    returns the most recently decided one (an approval supersedes an earlier rejection of
    the same content, and vice-versa). Every scanned line is verified on read; a
    content-hash mismatch raises ``OnboardingDecisionLedgerCorrupted`` (integrity boundary).
    """
    root = Path(control_root)
    if not root.is_dir():
        return None
    latest: OnboardingDecisionRecord | None = None
    for ledger_path in sorted(root.glob("*/onboarding/decisions.jsonl")):
        for record in _read_verified(ledger_path):
            if record.manifest_hash != manifest_hash:
                continue
            if latest is None or record.decided_at >= latest.decided_at:
                latest = record
    return latest


def _read_verified(ledger_path: Path) -> tuple[OnboardingDecisionRecord, ...]:
    """Parse + verify every line of one decision ledger (verify-on-read; fail loud)."""
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    records: list[OnboardingDecisionRecord] = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        record = OnboardingDecisionRecord.model_validate_json(line)
        recomputed = compute_decision_hash(record)
        if record.record_hash != recomputed:
            raise OnboardingDecisionLedgerCorrupted(
                f"Onboarding-decision hash mismatch in {ledger_path} line {line_number}: "
                f"stored {record.record_hash}, recomputed {recomputed}"
            )
        records.append(record)
    return tuple(records)


def _seal(record: OnboardingDecisionRecord) -> OnboardingDecisionRecord:
    """Return a copy of ``record`` with ``record_hash`` set to its canonical content hash."""
    return record.model_copy(update={"record_hash": compute_decision_hash(record)})


__all__ = [
    "ONBOARDING_DECISION_ROOT",
    "OnboardingDecisionRecord",
    "compute_decision_hash",
    "onboarding_decision",
    "record_onboarding_decision",
]
