# triggers.py — Phase-A relitigation check functions (spec 012 §5.5).
#
# A relitigation trigger answers ONE question about a committed EvidenceLedgerEntry:
# "has the world changed enough since this finding was recorded that the factory
# should re-examine it?". Each check is a pure, side-effect-free function with the
# fixed signature ``(entry_hash, cycle_id, artifact_root) -> bool`` so the ledger's
# `evaluate_triggers` can resolve it through the audited registry (queries.py) and
# never import code named in row data (the code-from-data security boundary).
#
# DECOUPLING (load-bearing): `factory.surrogate` and `factory.surrogate.cli` import
# `factory.ledger`, so this module MUST NOT import `factory.surrogate` (it would
# create an import cycle). It also stays inside the ledger's declared dependency
# surface (spec 012 §DEPENDENCIES: "Hard: Spec 002. Nothing else.") by reading every
# live signal from on-disk artifacts/records via the repo's path convention rather
# than importing the catalog/surrogate packages. The single fact each check needs —
# the entry's own recorded ProvenanceBlock — is read from the canonical artifact JSON
# the ledger already wrote under ``artifact_root``; the comparison signal (catalog
# manifest, surrogate card, domain scope) is read from its conventional location,
# overridable by env for tests/non-default deployments.
#
# A check returns False (condition NOT met) when its signal source is absent or
# unreadable: a trigger fires only on POSITIVE evidence that the world moved, never
# on the mere inability to observe it. Resolution failure inside the ledger is a
# separate, loud path (UnknownTriggerCheck) — these functions are reached only for
# registered names and answer the question honestly with whatever signal exists.

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from factory.artifacts import EvidenceLedgerEntry, ProvenanceBlock

logger = logging.getLogger("factory.ledger.triggers")

# Conventional resource locations relative to the runs root (= ledger artifact_root),
# matching factory.state_machine.cli / factory.operator.live. Overridable by env so a
# non-default deployment (or a test) can point a check at a specific resource without
# the ledger taking a hard dependency on the catalog/surrogate packages.
_ENV_CATALOG_REGISTRY = "FACTORY_CATALOG_REGISTRY"
_ENV_SURROGATE_STORE = "FACTORY_SURROGATE_STORE"
_ENV_DOMAIN_SCOPE = "FACTORY_DOMAIN_SCOPE"


def _resolve(env_key: str, artifact_root: Path, *default_parts: str) -> Path:
    """Resolve a signal-source path: explicit env override, else repo convention."""
    override = os.environ.get(env_key)
    if override:
        return Path(override)
    return artifact_root.joinpath(*default_parts)


def _load_entry(entry_hash: str, artifact_root: Path) -> EvidenceLedgerEntry | None:
    """Read the committed entry from its canonical artifact JSON.

    The ledger writes each entry to ``<artifact_root>/<cycle-id>/artifacts/<hash>.json``;
    the cycle segment is not derivable from the check's arguments, so the file is
    located by its content-addressed name across the runs tree. None when the entry's
    artifact cannot be found or parsed — the caller then reports "condition not met"
    rather than fabricating a change signal.
    """
    matches = sorted(artifact_root.glob(f"*/artifacts/{entry_hash}.json"))
    if not matches:
        logger.debug("trigger: no artifact JSON for entry %s under %s", entry_hash, artifact_root)
        return None
    try:
        return EvidenceLedgerEntry.from_json(matches[0].read_bytes())
    except Exception as exc:  # noqa: BLE001 — any parse failure ⇒ unobservable signal
        logger.debug("trigger: entry %s artifact unreadable: %s", entry_hash, exc)
        return None


def _load_entry_provenance(entry_hash: str, artifact_root: Path) -> ProvenanceBlock | None:
    """Read the committed entry's ProvenanceBlock (None when the entry is unreadable)."""
    entry = _load_entry(entry_hash, artifact_root)
    return entry.provenance if entry is not None else None


def _current_manifest_field(
    simulator_id: str, field: str, catalog_registry: Path
) -> str | None:
    """Read one current manifest field for ``simulator_id`` from the catalog registry.

    Reads the catalog SQLite registry read-only (no `factory.catalog` import; the
    schema is the SSOT manifest_path projection). The manifest JSON named by the
    active catalog row is the source of the live ``simulator_version``/``container_sha``.
    None when the registry, row, or manifest file is missing/unreadable.
    """
    if not catalog_registry.exists():
        return None
    import sqlite3  # local: keeps the module import-clean; the boundary is ledger-owned

    manifest_path: str | None = None
    try:
        conn = sqlite3.connect(f"file:{catalog_registry}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT manifest_path FROM catalog_entries "
                "WHERE simulator_id = ? AND status = 'active'",
                (simulator_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        manifest_path = str(row["manifest_path"])
    except sqlite3.Error as exc:
        logger.debug("trigger: catalog registry read failed: %s", exc)
        return None

    manifest_file = Path(manifest_path)
    if not manifest_file.is_absolute():
        manifest_file = catalog_registry.parent / manifest_file
    if not manifest_file.exists():
        return None
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("trigger: manifest %s unreadable: %s", manifest_file, exc)
        return None
    value = manifest.get(field)
    return str(value) if value is not None else None


def simulator_version_changed(entry_hash: str, _cycle_id: str, artifact_root: Path) -> bool:
    """True iff the catalog's current ``simulator_version`` differs from the entry's.

    Compares the entry's recorded ``ProvenanceBlock.simulator_version`` against the
    version on the catalog's active manifest for the same simulator. False when the
    entry pinned no simulator/version, or the live version is unobservable.
    """
    provenance = _load_entry_provenance(entry_hash, artifact_root)
    if provenance is None or provenance.simulator_id is None:
        return False
    recorded = provenance.simulator_version
    if recorded is None:
        return False
    registry = _resolve(_ENV_CATALOG_REGISTRY, artifact_root, "catalog", "registry.sqlite")
    current = _current_manifest_field(provenance.simulator_id, "simulator_version", registry)
    return current is not None and current != recorded


def container_sha_changed(entry_hash: str, _cycle_id: str, artifact_root: Path) -> bool:
    """True iff the catalog's current ``container_sha`` differs from the entry's.

    The container is the executable environment; a rebuilt image can change results
    even at a pinned version, so a differing SHA is a legitimate re-litigation signal.
    False when the entry recorded no container_sha or the live value is unobservable.
    """
    provenance = _load_entry_provenance(entry_hash, artifact_root)
    if provenance is None or provenance.simulator_id is None:
        return False
    recorded = provenance.container_sha
    if recorded is None:
        return False
    registry = _resolve(_ENV_CATALOG_REGISTRY, artifact_root, "catalog", "registry.sqlite")
    current = _current_manifest_field(provenance.simulator_id, "container_sha", registry)
    return current is not None and current != recorded


def _latest_surrogate_trained_at(observable: str, store_root: Path) -> str | None:
    """Return the newest ISO8601 ``trained_at`` among surrogate cards for an observable.

    Reads the surrogate store's ``card.json`` files directly (no `factory.surrogate`
    import — that package imports the ledger). Cards live under
    ``<store_root>/<observable>/<model_id>/card.json``. None when no card exists.
    """
    observable_dir = store_root / observable
    if not observable_dir.is_dir():
        return None
    trained_ats: list[str] = []
    for card_path in observable_dir.glob("*/card.json"):
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        trained_at = card.get("trained_at")
        if isinstance(trained_at, str):
            trained_ats.append(trained_at)
    return max(trained_ats) if trained_ats else None


def surrogate_retrained_after(entry_hash: str, _cycle_id: str, artifact_root: Path) -> bool:
    """True iff a surrogate was (re)trained after this entry was created.

    A surrogate retrained on a larger dataset can overturn a prior surrogate-gated
    finding, so a card whose ``trained_at`` post-dates the entry's ``created_at`` is a
    re-litigation signal. The entry's observable is its ``UncertaintyBlock.metric_name``
    (the metric the finding reports). False when the surrogate store, an observable
    card, or a comparable timestamp is absent.
    """
    entry = _load_entry(entry_hash, artifact_root)
    if entry is None:
        return False
    store_root = _resolve(_ENV_SURROGATE_STORE, artifact_root, "surrogates")
    latest = _latest_surrogate_trained_at(entry.uncertainty.metric_name, store_root)
    if latest is None:
        return False
    return latest > entry.created_at.isoformat()


def domain_scope_expanded(entry_hash: str, _cycle_id: str, artifact_root: Path) -> bool:
    """True iff the active DomainScope expanded relative to this entry's baseline.

    Two kinds of entry record this trigger, with two distinct baselines:

      - A G1.5 SCOPE-PARKED entry (terminate_parked_for_scope_expansion) ran NO simulator
        (``provenance.simulator_id is None``), so it has no simulator baseline — its metric
        was simulable, only OUT of the DomainScope. Its baseline is its own
        ``created_at``: the trigger fires iff the persisted scope was MUTATED after the
        entry parked (the scope's hash-excluded ``created_at`` watermark, advanced on every
        ``update_domain_scope`` mutation, is strictly later than the entry's). Any post-park
        scope mutation re-triggers; the G1.5 membership re-check on G0 re-entry re-parks
        anything still out of scope, so this is sound and bounded.
      - A SIMULATOR-PINNED entry (e.g. a cross-validation finding that DID run a simulator)
        keeps the simulator-membership baseline: the trigger fires iff the current scope's
        ``allowed_simulator_ids`` contains an id the entry did not use, enabling a
        previously-out-of-scope cross-validation re-attempt.

    False when no persisted scope exists, the scope is unreadable/malformed, or — for a
    scope-parked entry — the scope's ``created_at`` does not post-date the entry's (the
    scope has not moved since it parked). A trigger fires only on POSITIVE evidence the
    world moved.
    """
    entry = _load_entry(entry_hash, artifact_root)
    if entry is None:
        return False
    scope_path = _resolve(_ENV_DOMAIN_SCOPE, artifact_root, "domain_scope.json")
    if not scope_path.exists():
        return False
    try:
        scope = json.loads(scope_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("trigger: domain scope %s unreadable: %s", scope_path, exc)
        return False
    if not isinstance(scope, dict):
        return False

    simulator_id = entry.provenance.simulator_id
    if simulator_id is None:
        # Scope-parked: fire iff the persisted scope was mutated AFTER this entry parked.
        scope_created_at = _parse_scope_created_at(scope.get("created_at"))
        return scope_created_at is not None and scope_created_at > entry.created_at

    # Simulator-pinned: fire iff the scope now admits a simulator this entry did not use.
    allowed = scope.get("allowed_simulator_ids")
    if not isinstance(allowed, list):
        return False
    allowed_ids = {str(sim) for sim in allowed}
    return bool(allowed_ids - {simulator_id})


def _parse_scope_created_at(value: object) -> datetime | None:
    """Parse a persisted DomainScope ``created_at`` ISO8601 string to a datetime.

    None when absent or unparseable — the scope-parked branch then reports "scope has
    not observably moved" rather than fabricating an expansion signal.
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        logger.debug("trigger: domain scope created_at unparseable: %r", value)
        return None


def catalog_simulator_added(entry_hash: str, _cycle_id: str, artifact_root: Path) -> bool:
    """True iff the catalog now has an active simulator computing this entry's observable.

    Emitted by the state-machine terminal mapping for a hypothesis parked because no
    simulator could evaluate it (G2.5 intractable). When the catalog gains an active
    entry computing the entry's observable, the parked hypothesis becomes runnable —
    a re-litigation signal. False when the catalog registry is absent or computes no
    such observable.
    """
    entry = _load_entry(entry_hash, artifact_root)
    if entry is None:
        return False
    registry = _resolve(_ENV_CATALOG_REGISTRY, artifact_root, "catalog", "registry.sqlite")
    if not registry.exists():
        return False
    import sqlite3  # local: ledger-owned sqlite boundary

    observable = entry.uncertainty.metric_name
    try:
        conn = sqlite3.connect(f"file:{registry}?mode=ro", uri=True)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM catalog_entries e "
                "JOIN catalog_observables o ON e.simulator_id = o.simulator_id "
                "WHERE o.observable = ? AND e.status = 'active'",
                (observable,),
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("trigger: catalog observable lookup failed: %s", exc)
        return False
    return int(count) > 0


__all__ = [
    "catalog_simulator_added",
    "container_sha_changed",
    "domain_scope_expanded",
    "simulator_version_changed",
    "surrogate_retrained_after",
]
