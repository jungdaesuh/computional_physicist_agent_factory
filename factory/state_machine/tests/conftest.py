# conftest.py — Shared fixtures for the state_machine test suite (W2-D).
#
# These provide the three standard seed artifacts every cycle needs (a GapCandidate,
# a DomainScope, a Budget), a mock-mode Ledger, and the artifact-finalize helper.
# They are the cycle's *inputs*, identical across the suite, so factoring them here
# keeps each test focused on the ONE behavior it asserts (DAMP: the interesting,
# behavior-specific setup stays inline in each test; only the boilerplate seed
# objects live here).

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factory.artifacts import (
    Budget,
    DomainScope,
    GapCandidate,
    GapType,
    HypothesisId,
    SimulatorId,
    _ArtifactBase,
)
from factory.ledger import Ledger

_ZERO_HASH = "0" * 64


def finalize[T: _ArtifactBase](artifact: T) -> T:
    """Stamp an artifact's content hash into provenance_hash (the build pattern).

    Exposed for tests that build extra artifacts (e.g. a prior ledger entry) beyond
    the standard fixtures.
    """
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


@pytest.fixture
def seed_gap() -> GapCandidate:
    """The canonical seed GapCandidate the suite drives cycles from.

    Its identity fields (gap_type, rationale, seed_query) are fixed so its
    gap_hypothesis_fingerprint is stable — the dedup and reference-cycle tests rely
    on that determinism.
    """
    return finalize(
        GapCandidate(
            artifact_type="GapCandidate",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            gap_type=GapType.STRUCTURAL_HOLE,
            rationale="A mock structural hole between two well-studied regimes.",
            source_papers=("W-MOCK-1", "W-MOCK-2"),
            confidence=0.8,
            seed_query="mock stellarator transport",
        )
    )


@pytest.fixture
def domain_scope() -> DomainScope:
    """A minimal valid DomainScope (the G1.5/G2.5 selector dispatchers read it)."""
    return finalize(
        DomainScope(
            artifact_type="DomainScope",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            allowed_domains=("mock_domain",),
            allowed_simulator_ids=(SimulatorId("sim_mock"),),
            expansion_criteria=(),
        )
    )


@pytest.fixture
def budget() -> Budget:
    """A generous per-cycle Budget (no cap is hit on the mock happy path)."""
    return finalize(
        Budget(
            artifact_type="Budget",
            created_at=datetime.now(UTC),
            provenance_hash=_ZERO_HASH,
            parent_hashes=(),
            hypothesis_id=HypothesisId("hyp-mock"),
            dollar_cap=100.0,
            wall_clock_cap_seconds=3600.0,
            token_cap=1_000_000,
            iteration_cap=10,
        )
    )


@pytest.fixture
def ledger() -> Ledger:
    """An in-memory (mock-mode) Evidence Ledger; isolated per test."""
    return Ledger(cycle_id=None, mock_mode=True)
