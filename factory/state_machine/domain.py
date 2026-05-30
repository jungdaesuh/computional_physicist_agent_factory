"""DomainScope migration parsing, mutation (with provenance lineage), and persistence.

``parse_domain_scope_config`` normalizes a config/artifact payload into a
``DomainScope``. ``update_domain_scope`` applies an additive/removal mutation and
CHAINS provenance lineage: the mutated scope's ``parent_hashes`` is the prior scope's
``provenance_hash``, set BEFORE the hash is recomputed (``provenance_hash`` is excluded
from its own content hash, ``allowed_domains``/``parent_hashes``/etc. are not — see
``factory.artifacts.core._HASH_EXCLUDED_FIELDS``), so each C5 mutation is a verifiable
link in a chain. It ALSO advances ``created_at`` to write-time (an injected ``clock``,
default ``datetime.now(UTC)``): ``created_at`` is hash-EXCLUDED audit metadata, so this
never perturbs the content identity, but it gives the ledger's ``domain_scope_expanded``
trigger a monotonic watermark a scope-parked entry can compare against to detect "the
scope was mutated after I parked". ``persist_domain_scope`` / ``load_domain_scope``
write/read the scope to the fixed ``domain_scope.json`` path that trigger reads
(``factory.ledger.triggers``, env ``FACTORY_DOMAIN_SCOPE``).
"""

from __future__ import annotations

import datetime
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from factory.artifacts import DomainScope, SimulatorId, write_json_atomic

_ZERO_HASH = "0" * 64


def _now_utc() -> datetime.datetime:
    """Write-time UTC stamp (the default ``update_domain_scope`` clock)."""
    return datetime.datetime.now(datetime.UTC)


def parse_domain_scope_config(raw: DomainScope | Mapping[str, object]) -> DomainScope:
    """Parse current or legacy config/artifact payloads into a DomainScope."""

    if isinstance(raw, DomainScope):
        return raw

    created_at = _parse_created_at(raw.get("created_at"))
    parent_hashes = _string_tuple(raw.get("parent_hashes"))
    domains = _unique_strings(
        (
            *_string_tuple(raw.get("allowed_domains")),
            *_string_tuple(raw.get("domains")),
            *_string_tuple(raw.get("allowed_simulator_families")),
            *_string_tuple(raw.get("simulator_families")),
        )
    )
    simulator_ids = _simulator_id_tuple(
        _unique_strings(
            (
                *_string_tuple(raw.get("allowed_simulator_ids")),
                *_string_tuple(raw.get("simulator_ids")),
                *_string_tuple(raw.get("simulators")),
            )
        )
    )
    expansion_criteria = _unique_strings(_string_tuple(raw.get("expansion_criteria")))

    scope = DomainScope(
        artifact_type=str(raw.get("artifact_type") or "DomainScope"),
        created_at=created_at,
        provenance_hash=_ZERO_HASH,
        parent_hashes=parent_hashes,
        allowed_domains=domains,
        allowed_simulator_ids=simulator_ids,
        expansion_criteria=expansion_criteria,
    )
    return scope.model_copy(update={"provenance_hash": scope.compute_hash()})


def update_domain_scope(
    current_scope: DomainScope,
    update: Mapping[str, object],
    *,
    clock: Callable[[], datetime.datetime] | None = None,
) -> DomainScope:
    """Apply additive/removal domain and simulator changes to a DomainScope.

    ``clock`` (default ``datetime.now(UTC)``) supplies the write-time stamped onto the
    mutated scope's ``created_at`` so the ``domain_scope_expanded`` trigger can detect a
    post-park scope mutation; inject a fixed clock in deterministic tests. ``created_at``
    is hash-excluded, so advancing it never changes the scope's content hash on its own.
    """

    tick = clock if clock is not None else _now_utc
    remove_domains = frozenset(_string_tuple(update.get("remove_domains")))
    add_domains = _string_tuple(update.get("add_domains"))
    remove_simulator_ids = frozenset(_string_tuple(update.get("remove_simulator_ids")))
    add_simulator_ids = _string_tuple(update.get("add_simulator_ids"))
    add_criteria = _string_tuple(update.get("add_expansion_criteria"))

    domains = _unique_strings(
        (
            *[domain for domain in current_scope.allowed_domains if domain not in remove_domains],
            *add_domains,
        )
    )
    simulator_ids = _simulator_id_tuple(
        _unique_strings(
            (
                *[
                    str(simulator_id)
                    for simulator_id in current_scope.allowed_simulator_ids
                    if str(simulator_id) not in remove_simulator_ids
                ],
                *add_simulator_ids,
            )
        )
    )
    expansion_criteria = _unique_strings((*current_scope.expansion_criteria, *add_criteria))

    # Chain provenance lineage: the mutated scope descends from the scope it mutates, so
    # the chain of C5 scope decisions is verifiable. parent_hashes IS a content field (it
    # is hashed), so it must be set BEFORE compute_hash; provenance_hash AND created_at are
    # excluded from the content hash (_HASH_EXCLUDED_FIELDS), so zeroing the hash first and
    # advancing the timestamp are both correct (the timestamp is the trigger's watermark).
    scope = current_scope.model_copy(
        update={
            "provenance_hash": _ZERO_HASH,
            "created_at": tick(),
            "parent_hashes": (current_scope.provenance_hash,),
            "allowed_domains": domains,
            "allowed_simulator_ids": simulator_ids,
            "expansion_criteria": expansion_criteria,
        }
    )
    return scope.model_copy(update={"provenance_hash": scope.compute_hash()})


def persist_domain_scope(scope: DomainScope, path: Path) -> None:
    """Atomically write ``scope`` to ``path`` as the canonical ``domain_scope.json``.

    Writes the full artifact JSON (every field, including ``provenance_hash`` and
    ``parent_hashes``) to the fixed path the ledger's ``domain_scope_expanded``
    relitigation trigger reads (``factory.ledger.triggers``, default ``<runs>/
    domain_scope.json``, env ``FACTORY_DOMAIN_SCOPE``). Uses the SSOT durable JSON writer
    (temp -> fsync -> os.replace -> fsync dir) so a reader never observes a half-written
    scope. The scope is verified before the write so a record whose declared hash does not
    match its content is never persisted (an integrity boundary).
    """
    scope.verify_self()
    write_json_atomic(path, scope.model_dump(mode="json"))


def load_domain_scope(path: Path) -> DomainScope | None:
    """Read a persisted ``domain_scope.json`` (None if absent); verify on read.

    Returns None when ``path`` does not exist (no scope persisted yet). When present, the
    bytes are parsed + provenance-verified through the artifact integrity boundary
    (``DomainScope.from_json`` runs schema migration + ``model_validate``; the explicit
    ``verify_self`` recomputes the hash), so a tampered scope file raises loudly rather
    than being trusted.
    """
    if not path.exists():
        return None
    scope = DomainScope.from_json(path.read_bytes())
    scope.verify_self()
    return scope


def _parse_created_at(value: object) -> datetime.datetime:
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, str):
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return datetime.datetime.now(datetime.UTC)


def _string_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        strings: list[str] = []
        for item in value:
            if isinstance(item, str):
                strings.append(item)
            else:
                raise ValueError(f"Expected string sequence item, got {item!r}")
        return tuple(strings)
    raise ValueError(f"Expected string or string sequence, got {value!r}")


def _unique_strings(values: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return tuple(unique)


def _simulator_id_tuple(values: Sequence[str]) -> tuple[SimulatorId, ...]:
    return tuple(SimulatorId(value) for value in values)
