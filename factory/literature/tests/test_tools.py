"""The five agent-facing tools (SPEC §6.4) operate over the in-memory client."""

from __future__ import annotations

from pathlib import Path

from factory.literature.api import (
    InMemoryOpenAlexClient,
    OpenAlexGraphStore,
    PaperStore,
    TraversalPolicy,
    load_fixture_works,
    openalex_expand,
    openalex_graph_summary,
    openalex_seed_search,
    openalex_traverse,
    promote_papers_to_paper_store,
)


def _client() -> InMemoryOpenAlexClient:
    return InMemoryOpenAlexClient(load_fixture_works())


def test_openalex_seed_search_returns_relevant_ids() -> None:
    ids = openalex_seed_search(_client(), "bayesian stellarator coil", limit=3)

    assert ids
    assert "W-MOCK-ROOT" in ids


def test_openalex_expand_backward_and_forward() -> None:
    client = _client()

    backward = openalex_expand(client, "W-MOCK-ROOT", "backward", 5)
    forward = openalex_expand(client, "W-MOCK-A2", "forward", 5)

    assert "W-MOCK-A2" in backward  # ROOT references A2
    assert "W-MOCK-ROOT" in forward or "W-MOCK-A3" in forward  # works that cite A2


def test_openalex_traverse_returns_run_id_and_summary(tmp_path: Path) -> None:
    client = _client()
    graph_store = OpenAlexGraphStore(tmp_path / "graph.sqlite")
    policy = TraversalPolicy(max_depth=2, branch_factor=10, require_open_access=True)

    run_id = openalex_traverse(client, graph_store, ("W-MOCK-ROOT", "W-MOCK-B1"), policy)

    assert run_id
    summary = openalex_graph_summary(tuple(load_fixture_works().values()), run_id)
    assert summary["run_id"] == run_id
    assert summary["work_count"] == len(load_fixture_works())
    # The graph summary buckets works by structural role.
    assert isinstance(summary["seminal"], tuple)
    assert isinstance(summary["bridges"], tuple)


def test_promote_papers_to_paper_store_promotes_with_evidence(tmp_path: Path) -> None:
    client = _client()
    store = PaperStore(tmp_path / "papers", client=client)

    entries = promote_papers_to_paper_store(store, ("W-MOCK-ROOT",))

    assert entries[0].work_id == "W-MOCK-ROOT"
    # Real evidence is extracted (the fixture root mentions bayesian optimization).
    assert "bayesian optimization" in entries[0].extracted_evidence.methods
