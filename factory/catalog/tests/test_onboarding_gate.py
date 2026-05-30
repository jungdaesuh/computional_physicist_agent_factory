# test_onboarding_gate.py — Behaviour tests for the Phase-B onboarding audit substrate.
#
# Covers the three GA units that turn the orphaned in-memory human gate into observable,
# spec-004-compliant behaviour:
#   GA.1 — a human onboarding decision persists to a content-addressed, append-only ledger
#          and round-trips from disk bound to the EXACT manifest_hash (approve + reject).
#   GA.2 — a successful onboard() emits exactly one factory.catalog.entry_onboarded event
#          carrying the right simulator_id / manifest_hash / image_sha.
#   GA.4 — the §5.1 maintenance-recency bound rejects a stale upstream with no stable tag,
#          and admits both a stale-with-tag and a within-window upstream.
#
# Every assertion is on observable state (the bytes on disk, the persisted cycle.jsonl
# event, the raised typed error), never on internal call wiring.

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from factory.catalog.api import Catalog, EntryStatus, SimulatorManifest
from factory.catalog.errors import (
    CatalogLookupError,
    OnboardingDecisionLedgerCorrupted,
    OnboardingNotApproved,
    StaleMaintenanceSignal,
)
from factory.catalog.events import EVENT_ENTRY_ONBOARDED
from factory.catalog.gate import approve_onboarding, reject_onboarding
from factory.catalog.gate_ledger import (
    OnboardingDecisionRecord,
    compute_decision_hash,
    onboarding_decision,
    record_onboarding_decision,
)
from factory.catalog.tests._manifest_helpers import (
    finalize_manifest_hash,
    make_valid_manifest_dict,
    write_manifest_tree,
)
from factory.catalog.tests._smoke_reference import reference_smoke_runtime_factory
from factory.telemetry.api import EventRegistry, TelemetryEmitter, set_active_emitter


def _mock_catalog(tmp_path: Path) -> Catalog:
    """A mock catalog wired with the real reference smoke runtime (typical-usage clone)."""
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True, exist_ok=True)
    (license_db / "licenses-osi.json").write_text(
        '{"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}',
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        '{"carve_outs": []}', encoding="utf-8"
    )
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
    )


def _gated_catalog(tmp_path: Path) -> Catalog:
    """A mock catalog with the §5.4/§5.9 human onboarding gate ARMED.

    Identical wiring to ``_mock_catalog`` plus ``require_human_approval=True``, so
    onboarding refuses to activate an entry without a standing approval for the exact
    manifest_hash (the live Phase-B/C posture).
    """
    license_db = tmp_path / "data"
    license_db.mkdir(parents=True, exist_ok=True)
    (license_db / "licenses-osi.json").write_text(
        '{"licenses": ["MIT", "Apache-2.0"], "snapshot_hash": "test-snapshot-hash"}',
        encoding="utf-8",
    )
    (license_db / "redistributable-carveouts.json").write_text(
        '{"carve_outs": []}', encoding="utf-8"
    )
    return Catalog(
        registry_path=tmp_path / "registry.sqlite",
        manifest_root=tmp_path / "manifests",
        license_db_path=license_db,
        builder_backend="mock",
        mock_mode=True,
        smoke_runtime_factory=reference_smoke_runtime_factory,
        require_human_approval=True,
    )


# ----------------------------------------------------------------- G1 (human gate)
# These prove the HEADLINE gap: with require_human_approval=True, an entry can reach
# ACTIVE only after a human approves THIS manifest_hash. The old code read the decision
# ledger only to enrich the event and persisted ACTIVE regardless — so against that old
# behavior the "refuses" tests below would FAIL (the entry would be ACTIVE and gettable)
# and the "rejected" test would FAIL identically; they pass only with the real flow gate.


def test_live_onboard_refuses_unapproved_manifest(tmp_path: Path) -> None:
    """An armed catalog refuses to activate a manifest with NO standing decision (G1)."""
    catalog = _gated_catalog(tmp_path)
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a", make_valid_manifest_dict("solver-a")
    )

    with pytest.raises(OnboardingNotApproved):
        catalog.onboard(manifest_path, control_root=tmp_path / "runs" / "catalog")

    # Observable state: the entry was never persisted (not merely "raised").
    assert catalog.list_entries(EntryStatus.ACTIVE) == []
    with pytest.raises(CatalogLookupError):
        catalog.get("solver-a")


def test_live_onboard_refuses_rejected_manifest(tmp_path: Path) -> None:
    """An armed catalog refuses a manifest whose latest human decision is reject (G1)."""
    catalog = _gated_catalog(tmp_path)
    manifest_dict = finalize_manifest_hash(make_valid_manifest_dict("solver-a"))
    manifest_hash = manifest_dict["manifest_hash"]
    control_root = tmp_path / "runs" / "catalog"

    # A human explicitly REJECTED this exact manifest content.
    record_onboarding_decision(
        reject_onboarding(manifest_hash, "solver-a", "reviewer-9", "unvetted upstream"),
        control_root=control_root,
    )
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a", make_valid_manifest_dict("solver-a")
    )

    with pytest.raises(OnboardingNotApproved):
        catalog.onboard(manifest_path, control_root=control_root)
    assert catalog.list_entries(EntryStatus.ACTIVE) == []


def test_live_onboard_proceeds_after_approval(tmp_path: Path) -> None:
    """An armed catalog activates the entry once a human approved this manifest (G1)."""
    catalog = _gated_catalog(tmp_path)
    manifest_dict = finalize_manifest_hash(make_valid_manifest_dict("solver-a"))
    manifest_hash = manifest_dict["manifest_hash"]
    control_root = tmp_path / "runs" / "catalog"

    record_onboarding_decision(
        approve_onboarding(manifest_hash, "solver-a", "approver-3", "vetted"),
        control_root=control_root,
    )
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a", make_valid_manifest_dict("solver-a")
    )

    entry = catalog.onboard(manifest_path, control_root=control_root)

    assert entry.status == EntryStatus.ACTIVE
    assert catalog.get("solver-a").simulator_id == "solver-a"


# --------------------------------------------------------------------------- GA.1


def test_approval_record_round_trips_from_disk_bound_to_manifest_hash(tmp_path: Path) -> None:
    """An approval persists and reads back bound to the exact manifest_hash (GA.1)."""
    manifest_hash = "a" * 64
    gate_record = approve_onboarding(manifest_hash, "solver-a", "reviewer-1", "looks good")

    persisted = record_onboarding_decision(gate_record, control_root=tmp_path)

    # The on-disk ledger line is the SSOT we read back, not the in-memory return value.
    read_back = onboarding_decision(manifest_hash, control_root=tmp_path)
    assert read_back is not None
    assert read_back == persisted
    assert read_back.manifest_hash == manifest_hash
    assert read_back.simulator_id == "solver-a"
    assert read_back.reviewer_id == "reviewer-1"
    assert read_back.decision == "approve"
    assert read_back.reason == "looks good"

    # A different manifest_hash has no decision — the binding is to the exact content.
    assert onboarding_decision("b" * 64, control_root=tmp_path) is None


def test_reject_persists_a_rejection(tmp_path: Path) -> None:
    """A rejection persists durably and reads back as a reject decision (GA.1)."""
    manifest_hash = "c" * 64
    gate_record = reject_onboarding(
        manifest_hash, "solver-x", "reviewer-2", "missing license proof"
    )

    record_onboarding_decision(gate_record, control_root=tmp_path)

    read_back = onboarding_decision(manifest_hash, control_root=tmp_path)
    assert read_back is not None
    assert read_back.decision == "reject"
    assert read_back.reason == "missing license proof"
    assert read_back.simulator_id == "solver-x"


def test_decision_ledger_is_append_only_and_latest_decision_wins(tmp_path: Path) -> None:
    """Re-deciding the same manifest_hash appends; the newest decision is returned (GA.1)."""
    manifest_hash = "d" * 64
    t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    t1 = datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC)

    record_onboarding_decision(
        reject_onboarding(manifest_hash, "solver-y", "rev", "stale", decided_at=t0),
        control_root=tmp_path,
    )
    record_onboarding_decision(
        approve_onboarding(manifest_hash, "solver-y", "rev", "fixed upstream", decided_at=t1),
        control_root=tmp_path,
    )

    ledger_path = tmp_path / "solver-y" / "onboarding" / "decisions.jsonl"
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2  # append-only: the reject line is retained, not overwritten

    latest = onboarding_decision(manifest_hash, control_root=tmp_path)
    assert latest is not None
    assert latest.decision == "approve"
    assert latest.reason == "fixed upstream"


def test_tampered_decision_line_fails_verify_on_read(tmp_path: Path) -> None:
    """A mutated ledger body whose record_hash no longer matches raises loudly (GA.1)."""
    manifest_hash = "e" * 64
    record_onboarding_decision(
        approve_onboarding(manifest_hash, "solver-z", "rev", "ok"),
        control_root=tmp_path,
    )
    ledger_path = tmp_path / "solver-z" / "onboarding" / "decisions.jsonl"

    # Flip the persisted decision approve -> reject WITHOUT recomputing record_hash.
    tampered = json.loads(ledger_path.read_text(encoding="utf-8").splitlines()[0])
    tampered["decision"] = "reject"
    ledger_path.write_text(json.dumps(tampered) + "\n", encoding="utf-8")

    with pytest.raises(OnboardingDecisionLedgerCorrupted):
        onboarding_decision(manifest_hash, control_root=tmp_path)


def test_decision_hash_is_deterministic_and_excludes_itself() -> None:
    """compute_decision_hash is stable and independent of the stored record_hash (GA.1)."""
    base = OnboardingDecisionRecord(
        manifest_hash="f" * 64,
        simulator_id="solver-h",
        reviewer_id="rev",
        decision="approve",
        reason="ok",
        decided_at=datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC),
        record_hash="",
    )
    digest = compute_decision_hash(base)
    # Re-stamping the field the hash excludes does not change the digest.
    assert compute_decision_hash(base.model_copy(update={"record_hash": digest})) == digest
    # A changed body field does change the digest.
    assert compute_decision_hash(base.model_copy(update={"reason": "different"})) != digest


# --------------------------------------------------------------------------- GA.2


def test_onboard_emits_exactly_one_entry_onboarded_event(tmp_path: Path) -> None:
    """A successful onboard() emits one entry_onboarded event with the right hashes (GA.2)."""
    catalog = _mock_catalog(tmp_path)
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a", make_valid_manifest_dict("solver-a")
    )

    cycle_dir = tmp_path / "runs" / "cyc-onboard"
    emitter = TelemetryEmitter(cycle_dir, EventRegistry.build(), cycle_id="cyc-onboard")
    set_active_emitter(emitter)
    try:
        entry = catalog.onboard(manifest_path)
    finally:
        set_active_emitter(None)

    events = [
        json.loads(line)
        for line in (cycle_dir / "cycle.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    onboarded = [e for e in events if e["event"] == EVENT_ENTRY_ONBOARDED]
    assert len(onboarded) == 1
    payload = onboarded[0]["payload"]
    assert payload["simulator_id"] == "solver-a"
    assert payload["manifest_hash"] == entry.manifest_hash
    assert payload["image_sha"] == entry.image_sha
    assert payload["approver"] is None  # no human decision was persisted for this hash


def test_onboard_event_carries_approver_when_a_decision_was_persisted(tmp_path: Path) -> None:
    """When a human approved THIS manifest_hash, the event records the approver (GA.1+GA.2)."""
    catalog = _mock_catalog(tmp_path)
    manifest_dict = finalize_manifest_hash(make_valid_manifest_dict("solver-a"))
    manifest_hash = manifest_dict["manifest_hash"]

    # Operator persists an approval for the exact manifest content, under the SAME control
    # root onboard() consults (the catalog's runs/catalog root, redirected to tmp_path here).
    record_onboarding_decision(
        approve_onboarding(manifest_hash, "solver-a", "approver-7", "vetted"),
        control_root=tmp_path / "runs" / "catalog",
    )
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-a", make_valid_manifest_dict("solver-a")
    )

    cycle_dir = tmp_path / "runs" / "cyc-approved"
    emitter = TelemetryEmitter(cycle_dir, EventRegistry.build(), cycle_id="cyc-approved")
    set_active_emitter(emitter)
    try:
        catalog.onboard(manifest_path, control_root=tmp_path / "runs" / "catalog")
    finally:
        set_active_emitter(None)

    events = [
        json.loads(line)
        for line in (cycle_dir / "cycle.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    onboarded = [e for e in events if e["event"] == EVENT_ENTRY_ONBOARDED]
    assert len(onboarded) == 1
    assert onboarded[0]["payload"]["approver"] == "approver-7"
    assert onboarded[0]["payload"]["manifest_hash"] == manifest_hash


# --------------------------------------------------------------------------- GA.4


def _maintenance(
    *, last_commit_date: str | None, latest_stable_tag: str | None, last_observed_at: str
) -> dict[str, object]:
    return {
        "upstream_repo_url": "https://github.com/example/repo",
        "last_commit_date": last_commit_date,
        "latest_stable_tag": latest_stable_tag,
        "last_observed_at": last_observed_at,
    }


def test_stale_commit_without_tag_is_rejected(tmp_path: Path) -> None:
    """A last_commit_date older than the recency bound with no stable tag rejects (GA.4)."""
    manifest_dict = make_valid_manifest_dict("solver-stale")
    manifest_dict["maintenance_signal"] = _maintenance(
        last_commit_date="2023-01-01T00:00:00Z",  # >24 months before observed
        latest_stable_tag=None,
        last_observed_at="2026-05-29T00:00:00Z",
    )

    # Validator-level: constructing the manifest raises the precise typed error. A stale
    # manifest cannot even be hashed (the validator runs during model construction), so a
    # placeholder hash field is supplied just to satisfy the required field.
    with pytest.raises(StaleMaintenanceSignal):
        SimulatorManifest(**{**manifest_dict, "manifest_hash": "0" * 64})

    # Pipeline-level: onboard() rejects the same manifest end-to-end at load/verify
    # (observable behaviour). The manifest.yaml is written by hand with a present-but-
    # placeholder hash so loading reaches the validator (the stale check fires before the
    # hash-drift comparison and before any referenced-file resolution).
    manifest_dir = tmp_path / "source_manifests" / "solver-stale"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    stale_yaml = {**manifest_dict, "manifest_hash": "0" * 64}
    (manifest_dir / "manifest.yaml").write_text(
        json.dumps(stale_yaml), encoding="utf-8"
    )
    catalog = _mock_catalog(tmp_path)
    with pytest.raises(StaleMaintenanceSignal):
        catalog.onboard(manifest_dir / "manifest.yaml")


def test_stale_commit_with_stable_tag_is_allowed(tmp_path: Path) -> None:
    """A stale commit is admitted when an upstream stable-release tag is pinned (GA.4)."""
    manifest_dict = make_valid_manifest_dict("solver-tagged")
    manifest_dict["maintenance_signal"] = _maintenance(
        last_commit_date="2023-01-01T00:00:00Z",
        latest_stable_tag="v2.7.0",
        last_observed_at="2026-05-29T00:00:00Z",
    )

    manifest = SimulatorManifest(**finalize_manifest_hash(manifest_dict))
    assert manifest.maintenance_signal.latest_stable_tag == "v2.7.0"

    catalog = _mock_catalog(tmp_path)
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-tagged", manifest_dict
    )
    entry = catalog.onboard(manifest_path)
    assert entry.status == EntryStatus.ACTIVE


def test_recent_commit_within_window_is_allowed(tmp_path: Path) -> None:
    """A commit inside the recency window is admitted with no tag required (GA.4)."""
    manifest_dict = make_valid_manifest_dict("solver-fresh")
    manifest_dict["maintenance_signal"] = _maintenance(
        last_commit_date="2026-04-01T00:00:00Z",  # ~2 months before observed
        latest_stable_tag=None,
        last_observed_at="2026-05-29T00:00:00Z",
    )

    manifest = SimulatorManifest(**finalize_manifest_hash(manifest_dict))
    assert manifest.maintenance_signal.latest_stable_tag is None

    catalog = _mock_catalog(tmp_path)
    manifest_path = write_manifest_tree(
        tmp_path / "source_manifests" / "solver-fresh", manifest_dict
    )
    entry = catalog.onboard(manifest_path)
    assert entry.status == EntryStatus.ACTIVE
