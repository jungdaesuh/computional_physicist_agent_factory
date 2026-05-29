"""TraversalPolicy YAML configuration for the literature module (spec 007 §4.2)."""

from factory.literature.config.policy import (
    DEFAULT_POLICY_PATH,
    LoadedPolicy,
    load_traversal_policy,
)

__all__ = ["DEFAULT_POLICY_PATH", "LoadedPolicy", "load_traversal_policy"]
