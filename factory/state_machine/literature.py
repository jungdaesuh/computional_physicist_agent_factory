"""State-machine literature surface — a thin re-export of the canonical spec-007 hook.

The literature discovery entry point spec §3 assigns to ``factory/literature`` is
the SSOT (it persists each mined ``GapCandidate`` and returns its
``gap_candidate_hashes`` so G0 forwards a real artifact, not a count). The previous
duplicate implementation that lived here — which discarded the mined candidates and
returned only ``gap_types`` strings — is gone; this module re-exports the canonical
``run_literature_discovery`` / ``LiteratureDiscoveryRequest`` / ``LiteratureDiscoveryResult``
so existing callers (``api.py`` re-exports, the kept-helpers test) keep importing
``factory.state_machine.literature`` while the implementation lives in one place.
"""

from __future__ import annotations

from factory.literature import (
    LiteratureDiscoveryRequest,
    LiteratureDiscoveryResult,
    run_literature_discovery,
)

__all__ = [
    "LiteratureDiscoveryRequest",
    "LiteratureDiscoveryResult",
    "run_literature_discovery",
]
