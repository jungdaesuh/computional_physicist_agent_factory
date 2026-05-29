"""Deterministic fixture packages for the writer (spec 011 LOCAL_DEBUG, §7).

Three closed-hypothesis packages — ``sample_passed``, ``sample_falsified``,
``sample_inconclusive`` — each a ``HypothesisSpec`` + ``EvidenceLedgerEntry`` + C3
+ C4 ``CouncilVerdict`` whose query terms hit the bundled 20-paper, two-domain mock
Paper Store. Built programmatically (and reproducibly) so tests and the CLI's
``--mock-mode`` path get a real, grounded ``RunReport`` with no network or API key.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from factory.artifacts import (
    CouncilVerdict,
    DissentEntry,
    EvidenceLedgerEntry,
    HypothesisId,
    HypothesisSpec,
    PersonaName,
    ProvenanceBlock,
    RelitigationTrigger,
    SimulatorId,
    UncertaintyBlock,
    _ArtifactBase,
)
from factory.literature import InMemoryOpenAlexClient, OpenAlexAuthor, OpenAlexWork, PaperStore

_ZERO = "0" * 64

FIXTURE_NAMES: tuple[str, ...] = ("sample_passed", "sample_falsified", "sample_inconclusive")

# Two domains, 10 papers each (20 total), matching PaperStore.mock()'s description.
_DOMAIN_TERMS: dict[str, tuple[str, ...]] = {
    "stellarator": (
        "quasi",
        "isodynamic",
        "stellarator",
        "coil",
        "iota",
        "rotational",
        "transform",
        "magnetic",
        "confinement",
        "optimization",
    ),
    "surrogate": (
        "surrogate",
        "neural",
        "emulator",
        "gaussian",
        "process",
        "uncertainty",
        "calibration",
        "active",
        "learning",
        "regression",
    ),
}


def _work(index: int, domain: str, term: str) -> OpenAlexWork:
    return OpenAlexWork(
        work_id=f"W-FIX-{domain[:4].upper()}-{index:02d}",
        title=f"{term.capitalize()} methods in {domain} physics ({index})",
        abstract=(
            f"This work studies {term} within {domain} modeling, reporting on "
            f"{' '.join(_DOMAIN_TERMS[domain][:4])} and related observables."
        ),
        referenced_work_ids=(),
        related_work_ids=(),
        is_open_access=True,
        doi=f"10.5555/{domain}.{index:02d}",
        citation_count=50 - index,
        publication_year=2020 + (index % 6),
        authors=(OpenAlexAuthor(name=f"Author {domain.capitalize()} {index}"),),
        venue=f"Journal of {domain.capitalize()} Physics",
    )


def _fixture_works() -> dict[str, OpenAlexWork]:
    works: dict[str, OpenAlexWork] = {}
    for domain, terms in _DOMAIN_TERMS.items():
        for index, term in enumerate(terms, start=1):
            work = _work(index, domain, term)
            works[work.work_id] = work
    return works


def build_fixture_paper_store(root: Path | None = None) -> PaperStore:
    """Build the bundled 20-paper, two-domain mock Paper Store (spec §7).

    Promotes the deterministic fixture works through the real spec-007 promotion
    path so the store is byte-identical to a production one (frozen BibTeX, verified
    evidence). ``root`` defaults to a fresh temp dir (the same contract as
    ``PaperStore.mock()``).
    """
    works = _fixture_works()
    store = PaperStore(
        root if root is not None else Path(tempfile.mkdtemp(prefix="factory-writer-fixture-")),
        client=InMemoryOpenAlexClient(works),
    )
    store.promote(tuple(works))
    return store


@dataclass(frozen=True, slots=True)
class WriterFixture:
    """One closed-hypothesis package the writer can draft a RunReport from."""

    name: str
    hypothesis: HypothesisSpec
    evidence: EvidenceLedgerEntry
    c3_verdict: CouncilVerdict
    c4_verdict: CouncilVerdict


def _stamp[T: _ArtifactBase](artifact: T) -> T:
    """Set an artifact's provenance hash to its content hash (self-verifying)."""
    return artifact.model_copy(update={"provenance_hash": artifact.compute_hash()})


def _hypothesis(name: str) -> HypothesisSpec:
    return _stamp(
        HypothesisSpec(
            artifact_type="HypothesisSpec",
            created_at=datetime(2026, 5, 1, tzinfo=UTC),
            provenance_hash=_ZERO,
            hypothesis_id=HypothesisId(f"hyp-{name}"),
            parent_gap_hash=_ZERO,
            if_then=(
                "If quasi isodynamic stellarator coil simplicity and surrogate neural "
                "emulator calibration are exploited, then the rotational transform iota "
                "improves over the baseline."
            ),
            measurable_metric="iota",
            expected_effect_size=1.0,
            expected_effect_unit="percent",
            confidence_interval=(0.5, 1.5),
            kill_criteria=("aspect_ratio > 10.0", "iota residual within CI of null"),
            pre_registered_metric="iota",
        )
    )


def _evidence(name: str, result: str) -> EvidenceLedgerEntry:
    passed = result == "passed"
    uncertainty = UncertaintyBlock(
        metric_name="iota",
        point_estimate=1.2 if passed else 0.1,
        ci_lower=0.9 if passed else -0.3,
        ci_upper=1.5 if passed else 0.5,
        ci_method="t_interval",
        n_seeds=5,
    )
    trigger = RelitigationTrigger(
        condition="a higher-fidelity oracle run resolves the residual iota effect",
        check_fn="writer.fixtures.always_false",
        last_evaluated_at=None,
        currently_satisfied=False,
    )
    return _stamp(
        EvidenceLedgerEntry(
            artifact_type="EvidenceLedgerEntry",
            created_at=datetime(2026, 5, 2, tzinfo=UTC),
            provenance_hash=_ZERO,
            hypothesis_id=HypothesisId(f"hyp-{name}"),
            result=result,  # type: ignore[arg-type]  # caller passes a valid EvidenceResult value
            terminal_state="published_external" if passed else result,
            provenance=ProvenanceBlock(
                code_hash=_ZERO,
                env_hash=_ZERO,
                input_hash=_ZERO,
                seed=12345,
                simulator_id=SimulatorId("vmec"),
                simulator_version="2.0",
                container_sha=None,
            ),
            uncertainty=uncertainty,
            relitigate_if=(trigger,),
            council_verdict_hashes=(),
            run_report_hash=None,
        )
    )


def _verdict(council_id: str, decision: str, *, with_dissent: bool) -> CouncilVerdict:
    dissents = (
        (
            DissentEntry(
                model_id="openai/gpt-5.5",
                persona=PersonaName.PESSIMIST,
                view="The surrogate calibration may overstate the iota improvement.",
                rationale="Cross-simulator coverage was reweighted away; robustness is unproven.",
            ),
        )
        if with_dissent
        else ()
    )
    return _stamp(
        CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime(2026, 5, 3, tzinfo=UTC),
            provenance_hash=_ZERO,
            council_id=council_id,  # type: ignore[arg-type]  # valid CouncilId value
            question=f"{council_id} deliberation",
            model_lineup=("openai/gpt-5.5", "anthropic/claude-opus-4.7"),
            persona_assignment={},
            chairman_model="anthropic/claude-opus-4.7",
            majority_view="The finding is consistent with the retrieved evidence.",
            preserved_dissents=dissents,
            chairman_decision=decision,  # type: ignore[arg-type]  # valid decision literal
            total_cost_usd=0.0,
            wall_clock_seconds=0.0,
            session_id=f"session-{council_id}",
        )
    )


def load_fixture(name: str) -> WriterFixture:
    """Load one named fixture package (spec §7).

    ``sample_passed`` adjudicates passed/approve (C4 dissent preserved, so the
    verdict-embedding path is exercised); ``sample_falsified`` and
    ``sample_inconclusive`` adjudicate their respective non-pass results with a C4
    rejection so the mandatory Negative-Result Discussion is triggered.
    """
    if name not in FIXTURE_NAMES:
        raise ValueError(f"unknown writer fixture {name!r}; expected one of {FIXTURE_NAMES}")
    result = {
        "sample_passed": "passed",
        "sample_falsified": "falsified",
        "sample_inconclusive": "inconclusive",
    }[name]
    passed = result == "passed"
    return WriterFixture(
        name=name,
        hypothesis=_hypothesis(name),
        evidence=_evidence(name, result),
        c3_verdict=_verdict("C3", "approve" if passed else "reject", with_dissent=False),
        c4_verdict=_verdict("C4", "approve" if passed else "reject", with_dissent=True),
    )
