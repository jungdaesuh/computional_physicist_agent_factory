"""C5 cadence parsing over strategy archive summaries.

The C5 program-direction council deliberates over a slow cadence and may EXPAND or
CONTRACT the ``DomainScope`` (spec 003 §5.5: "add/remove ``allowed_domains``"). The
strategy-archive summaries it reads carry the directives in a small line grammar:

  - ``Allowed-domain-shift: <domain> | <rationale>``  -> add ``<domain>``   (action="add")
  - ``Retire-domain: <domain> | <rationale>``         -> remove ``<domain>`` (action="remove")
  - ``Contract-domain: <domain> | <rationale>``       -> remove ``<domain>`` (alias of Retire)

Each parsed directive is a :class:`DomainShift` carrying an ``action``. ``add`` is the
default so a v1 summary (only ``Allowed-domain-shift:`` lines) parses unchanged. The
parser is pure and loud only on a genuinely malformed structured directive; a line that
is not a recognized directive is ignored (the summary is human prose with embedded
directives, not a strict format).

The ``qualified`` track is NOT a grammar token: it is the council's ``chairman_decision``
applied to the whole mutation (spec 003 §5.5 — ``qualified`` applies the recommendation
with a ``qualified_track`` flag). The C5 scheduler (``factory.state_machine.api``) stamps
that on the persisted decision; this module only extracts the add/remove directive set the
council deliberates over.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

C5Outcome = Literal["domain_shift", "no_consensus"]

# A DomainShift either widens (``add``) or narrows (``remove``) the DomainScope. ``add``
# is the back-compat default so a summary with only legacy ``Allowed-domain-shift:`` lines
# behaves exactly as before this field existed.
DomainShiftAction = Literal["add", "remove"]

# Directive prefix -> action (SSOT for the grammar). Keys are normalized lower-case with
# hyphens; ``parse_c5_cadence`` normalizes each line the same way before matching so
# ``Allowed_domain_shift`` / ``allowed-domain-shift`` both match. ``contract-domain`` is a
# documented alias of ``retire-domain`` (both narrow the scope).
_DIRECTIVE_ACTIONS: dict[str, DomainShiftAction] = {
    "allowed-domain-shift": "add",
    "retire-domain": "remove",
    "contract-domain": "remove",
}


@dataclass(frozen=True, slots=True)
class StrategyArchiveSummary:
    """Minimal strategy archive view needed by the C5 cadence parser."""

    strategy_sha: str
    summary_md: str


@dataclass(frozen=True, slots=True)
class DomainShift:
    """Approved domain movement extracted from strategy archive summaries.

    ``action`` is ``add`` (widen the scope with ``domain``) or ``remove`` (retire/contract
    ``domain`` out of the scope). ``add`` is the default for backward compatibility with
    callers/fixtures predating the contract directive.
    """

    strategy_sha: str
    domain: str
    rationale: str
    action: DomainShiftAction = "add"


@dataclass(frozen=True, slots=True)
class C5CadenceResult:
    """C5 direction result; no_consensus is explicit when no shift is extracted."""

    outcome: C5Outcome
    allowed_domain_shifts: tuple[DomainShift, ...]


def parse_c5_cadence(summaries: tuple[StrategyArchiveSummary, ...]) -> C5CadenceResult:
    """Parse add/remove domain-shift directives from strategy summaries (spec 003 §5.5).

    Recognizes the ``Allowed-domain-shift:`` (add), ``Retire-domain:`` and
    ``Contract-domain:`` (remove) directives. Each yields a :class:`DomainShift` carrying
    its ``action``. Lines that are not a recognized directive are skipped (the summary is
    prose). ``no_consensus`` when no directive is extracted.
    """
    shifts: list[DomainShift] = []
    for summary in summaries:
        for raw_line in summary.summary_md.splitlines():
            shift = _parse_directive(summary.strategy_sha, raw_line)
            if shift is not None:
                shifts.append(shift)

    if not shifts:
        return C5CadenceResult(outcome="no_consensus", allowed_domain_shifts=())

    return C5CadenceResult(outcome="domain_shift", allowed_domain_shifts=tuple(shifts))


def _parse_directive(strategy_sha: str, raw_line: str) -> DomainShift | None:
    """Parse one summary line into a :class:`DomainShift`, or None if it is not a directive.

    A directive is ``<prefix>: <domain> [| <rationale>]`` where ``<prefix>`` (case- and
    separator-insensitive) is one of ``_DIRECTIVE_ACTIONS``. An empty domain after the
    prefix is skipped (a directive with no target is a no-op, not an error).
    """
    line = raw_line.strip()
    prefix, separator, remainder = line.partition(":")
    if separator == "":
        return None
    action = _DIRECTIVE_ACTIONS.get(prefix.strip().lower().replace("_", "-"))
    if action is None:
        return None
    domain, pipe, rationale = remainder.strip().partition("|")
    clean_domain = domain.strip()
    if clean_domain == "":
        return None
    return DomainShift(
        strategy_sha=strategy_sha,
        domain=clean_domain,
        rationale=rationale.strip() if pipe != "" else "",
        action=action,
    )
