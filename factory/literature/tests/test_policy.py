"""The TraversalPolicy YAML loader (spec §4.2) parses the default policy and rejects junk."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.literature.config import DEFAULT_POLICY_PATH, load_traversal_policy
from factory.literature.config.policy import PolicyConfigError


def test_default_policy_loads_with_expected_bounds_and_weights() -> None:
    loaded = load_traversal_policy()

    assert loaded.policy.max_depth == 2
    assert loaded.policy.max_nodes == 500
    assert loaded.policy.backward_branch_factor == 20
    assert loaded.policy.forward_branch_factor == 20
    assert loaded.policy.require_open_access is True
    assert loaded.policy.promote_top_k_to_paper_store == 25
    # Scoring weights feed the ranker.
    assert loaded.scoring.relevance_weight == 0.45
    assert loaded.scoring.diversity_lambda == 0.5
    # Filters carry the OpenAlex Works filter form.
    assert loaded.filters["open_access.is_oa"] is True
    assert loaded.filters["type"] == "article"


def test_default_policy_path_exists() -> None:
    assert DEFAULT_POLICY_PATH.is_file()


def test_malformed_policy_raises_loudly(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("literature_discovery:\n  max_depth: not-an-int\n", encoding="utf-8")

    with pytest.raises(PolicyConfigError):
        load_traversal_policy(bad)


def test_missing_section_raises_loudly(tmp_path: Path) -> None:
    bad = tmp_path / "empty.yaml"
    bad.write_text("other_key: {}\n", encoding="utf-8")

    with pytest.raises(PolicyConfigError):
        load_traversal_policy(bad)
