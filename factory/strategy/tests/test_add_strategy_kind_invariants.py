# test_add_strategy_kind_invariants.py — add_strategy kind↔parent-arity invariants
# + cross-domain crossover lineage tagging (spec 016 §7 / Phase B/C follow-up T5).
#
# The kind-invariant block guards the inferred-kind discipline (spec 016 §3): mutate needs
# exactly one parent, crossover ≥2, novel/library zero. The cross-domain block proves the
# T5 lineage tag: a crossover whose parents span ≥2 distinct domains stamps an observable
# cross-domain marker into BehaviorDescriptor.cell_id, while a single-domain crossover does
# not (back-compat — its descriptor stays NULL exactly as before).

from __future__ import annotations

import sqlite3
from collections.abc import Generator

import pytest

from factory.artifacts.strategies import (
    BehaviorDescriptor,
    StrategyKind,
    encode_domain_cell_id,
)
from factory.strategy.archive import StrategyArchive
from factory.strategy.errors import StrategyArchiveError
from factory.strategy.strategy_config import StrategyArchiveConfig


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    db = sqlite3.connect(":memory:")
    yield db
    db.close()


@pytest.fixture
def archive(conn: sqlite3.Connection) -> StrategyArchive:
    return StrategyArchive(
        config=StrategyArchiveConfig(),
        conn=conn,
        guide_llm=None,
        experiment_id=1,
        problem_id="multi-domain",
    )


def _tag_domain(archive: StrategyArchive, sha: str, domain: str) -> None:
    """Record a strategy's domain by stamping the dom= tag onto its descriptor cell_id."""
    archive.set_behavior_descriptor(
        sha,
        BehaviorDescriptor(vector=(0.0,), cell_id=encode_domain_cell_id(domain, "cell_L_L_L")),
    )


# --------------------------------------------------------------------------
# Kind ↔ parent-arity invariants (spec 016 §3)
# --------------------------------------------------------------------------


def test_mutate_requires_exactly_one_parent(archive: StrategyArchive) -> None:
    p = archive.add_strategy("# P\nprobe.", (), StrategyKind.NOVEL)
    with pytest.raises(StrategyArchiveError):
        archive.add_strategy("# zero-parent mutate", (), StrategyKind.MUTATE)
    with pytest.raises(StrategyArchiveError):
        archive.add_strategy("# two-parent mutate", (p, p), StrategyKind.MUTATE)


def test_crossover_requires_two_or_more_parents(archive: StrategyArchive) -> None:
    p = archive.add_strategy("# P\nprobe.", (), StrategyKind.NOVEL)
    with pytest.raises(StrategyArchiveError):
        archive.add_strategy("# one-parent crossover", (p,), StrategyKind.CROSSOVER)


def test_novel_and_library_require_zero_parents(archive: StrategyArchive) -> None:
    p = archive.add_strategy("# P\nprobe.", (), StrategyKind.NOVEL)
    with pytest.raises(StrategyArchiveError):
        archive.add_strategy("# parented novel", (p,), StrategyKind.NOVEL)
    with pytest.raises(StrategyArchiveError):
        archive.add_strategy("# parented library", (p,), StrategyKind.LIBRARY)


# --------------------------------------------------------------------------
# T5 — cross-domain crossover lineage tag
# --------------------------------------------------------------------------


def test_cross_domain_crossover_tags_lineage(archive: StrategyArchive) -> None:
    """Parents in ≥2 distinct domains tag the crossover's cell_id; one domain does not."""
    # Two parents in DISTINCT domains -> crossover child carries the cross-domain marker.
    pa = archive.add_strategy("# Parent A\nquantum probe.", (), StrategyKind.NOVEL)
    pb = archive.add_strategy("# Parent B\nclassical orbit probe.", (), StrategyKind.NOVEL)
    _tag_domain(archive, pa, "quantum1d")
    _tag_domain(archive, pb, "classical-orbit")

    cross_sha = archive.add_strategy("# Cross AB", (pa, pb), StrategyKind.CROSSOVER)
    cross = next(s for s in archive.top_k(10) if s.sha == cross_sha)
    # Observable behavior: the cross-domain lineage is present, naming both parent domains.
    assert cross.behavior_descriptor.crossover_domains() == ("classical-orbit", "quantum1d")

    # Two parents in the SAME domain -> NO cross-domain marker (back-compat: descriptor NULL).
    pc = archive.add_strategy("# Parent C\nquantum probe two.", (), StrategyKind.NOVEL)
    pd = archive.add_strategy("# Parent D\nquantum probe three.", (), StrategyKind.NOVEL)
    _tag_domain(archive, pc, "quantum1d")
    _tag_domain(archive, pd, "quantum1d")

    single_sha = archive.add_strategy("# Cross CD", (pc, pd), StrategyKind.CROSSOVER)
    single = next(s for s in archive.top_k(10) if s.sha == single_sha)
    # Absent for the single-domain crossover — its descriptor stays the empty default.
    assert single.behavior_descriptor.crossover_domains() == ()
    assert single.behavior_descriptor.cell_id is None
