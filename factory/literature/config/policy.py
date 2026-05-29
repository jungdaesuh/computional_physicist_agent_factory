"""Loader for the TraversalPolicy YAML schema (spec 007 §4.2).

Parses ``default_policy.yaml`` (or a caller-supplied path) into the runtime
``TraversalPolicy`` dataclass, the ``ScoringWeights`` consumed by the ranker, and
the OpenAlex ``filters`` mapping. Malformed config is a loud configuration fault
(``PolicyConfigError``) rather than a silent default — the traversal budget is an
infrastructure boundary the deployment owns.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from factory.literature.errors import LiteratureError
from factory.literature.miner import TraversalPolicy
from factory.literature.ranking import ScoringWeights

DEFAULT_POLICY_PATH = Path(__file__).resolve().parent / "default_policy.yaml"
_ROOT_KEY = "literature_discovery"


class PolicyConfigError(LiteratureError):
    """Raised when a TraversalPolicy YAML file is missing required keys or types."""


@dataclass(frozen=True)
class LoadedPolicy:
    """A parsed traversal policy: bounded-traversal knobs + ranking weights + filters."""

    policy: TraversalPolicy
    scoring: ScoringWeights
    filters: dict[str, str | int | bool]


def load_traversal_policy(path: Path = DEFAULT_POLICY_PATH) -> LoadedPolicy:
    """Load and validate a TraversalPolicy YAML file into typed runtime objects."""
    raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    root = _object(raw, _ROOT_KEY if isinstance(raw, dict) else "<root>")
    section = _object(root.get(_ROOT_KEY), _ROOT_KEY)
    branch = _object(section.get("branch_factor"), "branch_factor")
    scoring_section = _object(section.get("scoring"), "scoring")
    backward = _int(branch, "backward")
    forward = _int(branch, "forward")
    policy = TraversalPolicy(
        max_depth=_int(section, "max_depth"),
        branch_factor=max(backward, forward),
        require_open_access=_filter_requires_oa(section.get("filters")),
        max_nodes=_int(section, "max_nodes"),
        max_pages=_int(section, "max_pages"),
        wall_clock_seconds=_float(section, "wall_clock_s"),
        backward_branch_factor=backward,
        forward_branch_factor=forward,
        promote_top_k_to_paper_store=_int(section, "promote_top_k_to_paper_store"),
    )
    scoring = ScoringWeights(
        relevance_weight=_float(scoring_section, "relevance_weight"),
        citation_weight=_float(scoring_section, "citation_weight"),
        recency_weight=_float(scoring_section, "recency_weight"),
        oa_pdf_weight=_float(scoring_section, "oa_pdf_weight"),
        bridge_weight=_float(scoring_section, "bridge_weight"),
        diversity_lambda=_float(scoring_section, "diversity_lambda"),
    )
    return LoadedPolicy(policy=policy, scoring=scoring, filters=_filters(section.get("filters")))


def _filter_requires_oa(filters: object) -> bool:
    if not isinstance(filters, dict):
        return True
    return filters.get("open_access.is_oa") is True


def _filters(value: object) -> dict[str, str | int | bool]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PolicyConfigError("traversal policy filters must be a mapping")
    result: dict[str, str | int | bool] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise PolicyConfigError("traversal policy filter keys must be strings")
        if isinstance(item, (bool, str, int)):
            result[key] = item
        else:
            raise PolicyConfigError(f"traversal policy filter {key} must be str/int/bool")
    return result


def _object(value: object, key: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise PolicyConfigError(f"traversal policy section {key!r} must be a mapping")
    return value


def _int(section: Mapping[str, object], key: str) -> int:
    value = section.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise PolicyConfigError(f"traversal policy field {key!r} must be an integer")
    return value


def _float(section: Mapping[str, object], key: str) -> float:
    value = section.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyConfigError(f"traversal policy field {key!r} must be a number")
    return float(value)


__all__ = ["DEFAULT_POLICY_PATH", "LoadedPolicy", "PolicyConfigError", "load_traversal_policy"]
