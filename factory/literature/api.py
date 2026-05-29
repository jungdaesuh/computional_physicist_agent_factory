"""Public implementation contract for the literature module."""

from __future__ import annotations

from factory.literature.analysis import GapFinding, detect_gaps
from factory.literature.client import (
    InMemoryOpenAlexClient,
    OpenAlexAuthor,
    OpenAlexClient,
    OpenAlexClientProtocol,
    OpenAlexResponse,
    OpenAlexTransport,
    OpenAlexWork,
    RecordingOpenAlexTransport,
    ReplayOpenAlexTransport,
    UrllibOpenAlexTransport,
    parse_openalex_work,
)
from factory.literature.config import DEFAULT_POLICY_PATH, LoadedPolicy, load_traversal_policy
from factory.literature.discovery import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
    run_literature_discovery,
)
from factory.literature.evidence import ExtractedEvidence, NumericResult, extract_evidence
from factory.literature.fixture_data import (
    fixture_seed_work_id,
    load_fixture_works,
)
from factory.literature.graph_store import OpenAlexGraphStore
from factory.literature.llm_judge import GapJudge, GapJudgeBudgetExhausted, GapJudgment
from factory.literature.miner import (
    TraversalPolicy,
    mine_gap_candidates,
    rank_works,
    traverse_openalex,
)
from factory.literature.paper_store import (
    PaperStore,
    PaperStoreEntry,
    UrlContentFetcher,
    synthesize_bibtex,
)
from factory.literature.ranking import GraphRole, RankedPaper, ScoringWeights, rank_papers
from factory.literature.tools import (
    openalex_expand,
    openalex_graph_summary,
    openalex_seed_search,
    openalex_traverse,
    promote_papers_to_paper_store,
)
from factory.module_contracts import ModuleContract

MODULE_CONTRACT = ModuleContract(
    module_name="literature",
    spec_id="007",
    responsibility="Rank literature-derived gaps from OpenAlex traversal and evidence extraction.",
    required_inputs=(
        "OpenAlexWork",
        "TraversalPolicy",
    ),
    produced_outputs=("GapCandidate",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


__all__ = [
    "DEFAULT_POLICY_PATH",
    "ExtractedEvidence",
    "GapFinding",
    "GapJudge",
    "GapJudgeBudgetExhausted",
    "GapJudgment",
    "GraphRole",
    "InMemoryOpenAlexClient",
    "LiteratureDiscoveryRequest",
    "LiteratureDiscoveryResult",
    "LoadedPolicy",
    "MODULE_CONTRACT",
    "NumericResult",
    "OpenAlexAuthor",
    "OpenAlexClient",
    "OpenAlexClientProtocol",
    "OpenAlexGraphStore",
    "OpenAlexResponse",
    "OpenAlexTransport",
    "OpenAlexWork",
    "PaperStore",
    "PaperStoreEntry",
    "RankedPaper",
    "RecordingOpenAlexTransport",
    "ReplayOpenAlexTransport",
    "ScoringWeights",
    "TraversalPolicy",
    "UrlContentFetcher",
    "UrllibOpenAlexTransport",
    "describe_contract",
    "detect_gaps",
    "extract_evidence",
    "fixture_seed_work_id",
    "load_fixture_works",
    "load_traversal_policy",
    "mine_gap_candidates",
    "openalex_expand",
    "openalex_graph_summary",
    "openalex_seed_search",
    "openalex_traverse",
    "parse_openalex_work",
    "promote_papers_to_paper_store",
    "rank_papers",
    "rank_works",
    "run_literature_discovery",
    "synthesize_bibtex",
    "traverse_openalex",
]
