from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from factory.state_machine.domain import (
    load_domain_scope,
    parse_domain_scope_config,
    persist_domain_scope,
    update_domain_scope,
)


def test_domain_scope_parser_migrates_legacy_family_fields() -> None:
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "domains": ["stellarator-mhd"],
            "allowed_simulator_families": ["cfd", "md"],
            "simulators": ["vmec", "su2"],
            "expansion_criteria": ["cross-domain validation available"],
        }
    )

    assert scope.allowed_domains == ("stellarator-mhd", "cfd", "md")
    assert scope.allowed_simulator_ids == ("vmec", "su2")
    assert scope.expansion_criteria == ("cross-domain validation available",)
    assert scope.provenance_hash != "0" * 64


def test_domain_scope_update_adds_and_removes_domains_and_simulators() -> None:
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["stellarator-mhd", "cfd"],
            "allowed_simulator_ids": ["vmec", "su2"],
            "expansion_criteria": ["initial"],
        }
    )
    updated = update_domain_scope(
        scope,
        {
            "remove_domains": ["cfd"],
            "add_domains": ["dft"],
            "remove_simulator_ids": ["su2"],
            "add_simulator_ids": ["qe"],
            "add_expansion_criteria": ["license approved"],
        },
    )

    assert updated.allowed_domains == ("stellarator-mhd", "dft")
    assert updated.allowed_simulator_ids == ("vmec", "qe")
    assert updated.expansion_criteria == ("initial", "license approved")
    assert updated.provenance_hash != scope.provenance_hash


def test_update_domain_scope_simulator_only_shift_is_valid_and_chained() -> None:
    """A simulator-ONLY mutation (no domain change) is the building block of a C5
    Allowed-simulator-shift decision (SPEC §2's second scope axis): it mutates
    allowed_simulator_ids, chains lineage, and verifies — leaving allowed_domains untouched.
    """
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["stellarator-mhd"],
            "allowed_simulator_ids": ["vmec"],
            "expansion_criteria": [],
        }
    )
    updated = update_domain_scope(
        scope, {"add_simulator_ids": ["su2"], "remove_simulator_ids": ["vmec"]}
    )

    assert updated.allowed_simulator_ids == ("su2",)  # admitted su2, retired vmec
    assert updated.allowed_domains == ("stellarator-mhd",)  # domain axis untouched
    assert updated.parent_hashes == (scope.provenance_hash,)  # lineage chained (GE.4)
    updated.verify_self()  # the content hash is valid with the new simulator set + parent


def test_update_domain_scope_chains_provenance_lineage() -> None:
    """Each mutation records the prior scope's hash as its parent (GE.4 lineage chain)."""
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["a"],
            "allowed_simulator_ids": ["s"],
            "expansion_criteria": [],
        }
    )
    first = update_domain_scope(scope, {"add_domains": ["b"]})
    second = update_domain_scope(first, {"add_domains": ["c"]})

    # The chain links each mutation to the one it descended from.
    assert first.parent_hashes == (scope.provenance_hash,)
    assert second.parent_hashes == (first.provenance_hash,)
    # parent_hashes is a content field, so the recomputed hash is valid WITH it set
    # (provenance_hash is excluded from its own content hash).
    first.verify_self()
    second.verify_self()


def test_update_domain_scope_advances_created_at_watermark() -> None:
    """A mutation advances ``created_at`` to the injected clock's write-time.

    The ledger's ``domain_scope_expanded`` trigger compares a scope-parked entry's
    ``created_at`` against the persisted scope's: the scope must carry a write-time
    watermark, not the pre-mutation timestamp, or a post-park expansion is invisible.
    """
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["a"],
            "allowed_simulator_ids": ["vmec"],
            "expansion_criteria": [],
        }
    )
    write_time = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    updated = update_domain_scope(scope, {"add_domains": ["b"]}, clock=lambda: write_time)

    assert updated.created_at == write_time  # advanced to the clock's write-time
    assert updated.created_at > scope.created_at  # strictly later than the pre-mutation stamp


def test_update_domain_scope_created_at_is_excluded_from_content_hash() -> None:
    """Advancing the watermark does NOT perturb the content hash (it is hash-excluded).

    Two mutations with identical field changes but different clocks produce the SAME
    ``provenance_hash`` (created_at is envelope/audit metadata, not content) yet DIFFERENT
    ``created_at`` — so the watermark is a pure audit signal and the verify-chain over the
    scope's content identity is stable regardless of when it was written.
    """
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["a"],
            "allowed_simulator_ids": ["vmec"],
            "expansion_criteria": [],
        }
    )
    early = update_domain_scope(
        scope, {"add_domains": ["b"]}, clock=lambda: datetime(2026, 6, 1, tzinfo=UTC)
    )
    late = update_domain_scope(
        scope, {"add_domains": ["b"]}, clock=lambda: datetime(2026, 9, 9, tzinfo=UTC)
    )

    assert early.created_at != late.created_at  # the watermark moved
    assert early.provenance_hash == late.provenance_hash  # but the content identity did not
    early.verify_self()
    late.verify_self()


def test_persist_domain_scope_writes_the_trigger_readable_shape(tmp_path: Path) -> None:
    """persist_domain_scope writes domain_scope.json in the shape the ledger trigger reads.

    The ledger's ``domain_scope_expanded`` relitigation trigger reads ``allowed_simulator_ids``
    as a JSON list from this exact file, so the persisted content (not a mock call) is the
    assertion."""
    scope = update_domain_scope(
        parse_domain_scope_config(
            {
                "created_at": "2026-05-23T12:00:00Z",
                "allowed_domains": ["a"],
                "allowed_simulator_ids": ["vmec"],
                "expansion_criteria": ["max_saturated_clusters:<=2"],
            }
        ),
        {"add_simulator_ids": ["su2"]},
    )
    scope_path = tmp_path / "domain_scope.json"

    persist_domain_scope(scope, scope_path)

    raw = json.loads(scope_path.read_text(encoding="utf-8"))
    assert raw["allowed_simulator_ids"] == ["vmec", "su2"]  # the trigger's read key
    assert raw["allowed_domains"] == ["a"]
    assert raw["expansion_criteria"] == ["max_saturated_clusters:<=2"]
    assert raw["provenance_hash"] == scope.provenance_hash
    assert raw["parent_hashes"] == list(scope.parent_hashes)


def test_load_domain_scope_round_trips_and_returns_none_when_absent(tmp_path: Path) -> None:
    """load_domain_scope reads back a persisted scope verbatim; None when the file is absent."""
    scope = parse_domain_scope_config(
        {
            "created_at": "2026-05-23T12:00:00Z",
            "allowed_domains": ["a", "b"],
            "allowed_simulator_ids": ["vmec"],
            "expansion_criteria": [],
        }
    )
    scope_path = tmp_path / "domain_scope.json"

    assert load_domain_scope(scope_path) is None  # absent -> None (no scope persisted yet)

    persist_domain_scope(scope, scope_path)
    loaded = load_domain_scope(scope_path)

    assert loaded is not None
    assert loaded.provenance_hash == scope.provenance_hash  # verified round-trip
    assert loaded.allowed_domains == scope.allowed_domains
