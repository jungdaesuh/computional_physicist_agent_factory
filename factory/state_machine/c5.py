"""C5 cadence parsing over strategy archive summaries.

The C5 program-direction council deliberates over a slow cadence and may EXPAND or
CONTRACT the ``DomainScope`` on BOTH of its scope axes (spec 003 §5.5 / SPEC §2:
``allowed_domains`` AND ``allowed_simulator_ids``), RETIRE saturated gap-clusters by id
(SPEC §3.3 — a distinct action from contracting a domain), and SET the per-hypothesis
budget (SPEC §11 Phase C). The strategy-archive summaries it reads carry the directives in
a small line grammar:

  - ``Allowed-domain-shift: <domain> | <rationale>``     -> add ``<domain>``    (action="add")
  - ``Retire-domain: <domain> | <rationale>``            -> remove ``<domain>`` (action="remove")
  - ``Contract-domain: <domain> | <rationale>``          -> remove ``<domain>`` (alias of Retire)
  - ``Allowed-simulator-shift: +<id> -<id> | <rationale>`` -> add/remove simulator ids
  - ``Retire-cluster: <hypothesis_id> | <rationale>``    -> retire that saturated gap-cluster
  - ``Set-hypothesis-budget: <usd> | <rationale>``       -> set the per-hypothesis dollar cap

A domain directive yields a :class:`DomainShift` carrying an ``action`` (``add`` default).
A simulator-shift directive yields one :class:`SimulatorShift` per ``+id``/``-id`` token. A
``Retire-cluster`` directive yields a :class:`ClusterRetirement` naming the saturated
cluster's ``hypothesis_id`` — the SAME identifier the saturation query keys on, so the
scheduler can tag that measured cluster ``retired`` end-to-end (NOT a domain-name match: a
gap-cluster id and a physics-domain name are disjoint identifier spaces). Retirement is
ENFORCED, not recorded-only (SPEC §3.3, T7): the scheduler persists each retired id into the
ledger's ``retired_clusters`` set, and the G0 dedup pre-check PARKS a re-entering hypothesis
whose ``gap_hypothesis_fingerprint`` (== that ``hypothesis_id`` axis) is in the set — unless a
``relitigate_if`` trigger revives it. A budget directive
yields a :class:`BudgetDirective` carrying the requested per-hypothesis USD. The parser is
PURE and I/O-free (it never touches the DomainScope, the ledger, or a BudgetTracker — the
scheduler applies the parsed directives); it is loud only on a genuinely malformed
structured directive (a recognized prefix whose value cannot parse). A line that is not a
recognized directive is ignored (the summary is human prose with embedded directives, not a
strict format).

The ``qualified`` track is NOT a grammar token: it is the council's ``chairman_decision``
applied to the whole mutation (spec 003 §5.5 — ``qualified`` applies the recommendation
with a ``qualified_track`` flag). The C5 scheduler (``factory.state_machine.api``) stamps
that on the persisted decision; this module only extracts the directive set the council
deliberates over.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from factory.artifacts import ArtifactHash

if TYPE_CHECKING:
    # Type-only: the C5 scheduler attaches the persisted decision record to the cadence
    # result it returns from tick(). c5_decision depends only on factory.artifacts, but
    # the field annotation is all the parser needs — importing it at runtime would make
    # this pure parser depend on the decision artifact for no runtime gain. The default is
    # None and the parser never sets it (it stays I/O-free); only the scheduler populates
    # it (via dataclasses.replace) after persisting the record.
    from factory.state_machine.c5_decision import C5DecisionRecord

C5Outcome = Literal["domain_shift", "no_consensus"]

# A DomainShift/SimulatorShift either widens (``add``) or narrows (``remove``) the
# DomainScope on its axis. ``add`` is the back-compat default for DomainShift so a summary
# with only legacy ``Allowed-domain-shift:`` lines behaves exactly as before this field
# existed.
DomainShiftAction = Literal["add", "remove"]

# Domain directive prefix -> action (SSOT for the domain grammar). Keys are normalized
# lower-case with hyphens; ``_normalize_prefix`` normalizes each line the same way before
# matching so ``Allowed_domain_shift`` / ``allowed-domain-shift`` both match.
# ``contract-domain`` is a documented alias of ``retire-domain`` (both narrow the scope).
_DIRECTIVE_ACTIONS: dict[str, DomainShiftAction] = {
    "allowed-domain-shift": "add",
    "retire-domain": "remove",
    "contract-domain": "remove",
}

# The normalized prefixes for the second scope axis, the cluster-retirement directive, and
# the budget directive (kept as named constants so the parser dispatch and any future
# grammar doc share one SSOT). ``retire-cluster`` is distinct from ``retire-domain``: the
# former names a saturated gap-cluster's hypothesis_id (SPEC §3.3), the latter a physics
# domain in ``allowed_domains`` — the two never share an identifier.
_SIMULATOR_SHIFT_PREFIX = "allowed-simulator-shift"
_RETIRE_CLUSTER_PREFIX = "retire-cluster"
_SET_BUDGET_PREFIX = "set-hypothesis-budget"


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
class SimulatorShift:
    """An approved simulator-id movement on the DomainScope's second axis (SPEC §2).

    ``action`` is ``add`` (admit ``simulator_id`` into ``allowed_simulator_ids``) or
    ``remove`` (retire it). Parsed from the ``+<id>``/``-<id>`` tokens of an
    ``Allowed-simulator-shift:`` directive; the scheduler threads add/remove ids into the
    SAME ``domain.update_domain_scope`` call as the domain shifts (one provenance link per
    decision).
    """

    strategy_sha: str
    simulator_id: str
    rationale: str
    action: DomainShiftAction


@dataclass(frozen=True, slots=True)
class ClusterRetirement:
    """An approved C5 retirement of a saturated gap-cluster (SPEC §3.3 / §11 Phase B).

    ``hypothesis_id`` is the saturated cluster the council decided to retire — the SAME
    identifier the ledger saturation query keys on (``SaturatedCluster.hypothesis_id``), so
    the scheduler tags that measured row ``retired`` on the correct axis. This is a DISTINCT
    action from ``Retire-domain`` (which narrows ``allowed_domains``): a gap-cluster id and a
    physics-domain name are different identifier spaces. The parser only EXTRACTS it (pure,
    I/O-free); the scheduler records which measured clusters a decision retired AND persists
    them into the ledger's ``retired_clusters`` suppression set, so the G0 dedup pre-check
    parks a matching re-entering hypothesis (SPEC §3.3 enforcement, T7) unless a
    ``relitigate_if`` trigger revives it.
    """

    strategy_sha: str
    hypothesis_id: str
    rationale: str


@dataclass(frozen=True, slots=True)
class BudgetDirective:
    """An approved C5 per-hypothesis budget change (SPEC §11 Phase C).

    ``per_hypothesis_usd`` is the new per-hypothesis dollar cap the council set via a
    ``Set-hypothesis-budget:`` directive. The parser only EXTRACTS it (pure, I/O-free); the
    scheduler applies it through an injected ``BudgetTracker.set_cap`` and records whether
    the tracker accepted or rejected it.
    """

    strategy_sha: str
    per_hypothesis_usd: float
    rationale: str


@dataclass(frozen=True, slots=True)
class C5CadenceResult:
    """C5 direction result; no_consensus is explicit when no directive is extracted.

    ``allowed_domain_shifts`` / ``allowed_simulator_shifts`` / ``cluster_retirements`` /
    ``budget_directives`` are the parsed directive sets the council deliberates over (all but
    the first default empty so a v1 summary with only domain-shift lines yields an unchanged
    result shape). ``outcome`` is ``domain_shift`` iff ANY directive of any kind was
    extracted, else ``no_consensus``.

    ``decision_record`` / ``decision_record_hash`` are populated by the C5 scheduler (NOT the
    parser) after a due tick applies the chairman decision and persists the measurable
    decision record — the handle the operator hub sinks for the slow-cadence audit. They are
    None on a parse-only result (the parser never persists anything).
    """

    outcome: C5Outcome
    allowed_domain_shifts: tuple[DomainShift, ...]
    allowed_simulator_shifts: tuple[SimulatorShift, ...] = field(default_factory=tuple)
    cluster_retirements: tuple[ClusterRetirement, ...] = field(default_factory=tuple)
    budget_directives: tuple[BudgetDirective, ...] = field(default_factory=tuple)
    decision_record: C5DecisionRecord | None = None
    decision_record_hash: ArtifactHash | None = None


class C5DirectiveParseError(ValueError):
    """A recognized C5 directive prefix carried a malformed value (spec 003 §5.5).

    Raised only when a line's prefix IS a recognized structured directive
    (``Allowed-simulator-shift:`` / ``Set-hypothesis-budget:``) but its value cannot
    parse (an empty simulator token, or a non-finite/non-positive budget number). Loud at
    the parse boundary, because a directive the council plainly authored to change scope or
    budget must never silently degrade to a no-op. A line whose prefix is NOT a recognized
    directive is not an error — it is ignored prose.
    """


def parse_c5_cadence(summaries: tuple[StrategyArchiveSummary, ...]) -> C5CadenceResult:
    """Parse the C5 directive set from strategy summaries (spec 003 §5.5 / SPEC §2, §11).

    Recognizes four directive families across every summary line:
      - domain shifts (``Allowed-domain-shift:`` add / ``Retire-domain:`` /
        ``Contract-domain:`` remove) -> :class:`DomainShift`;
      - simulator-id shifts (``Allowed-simulator-shift: +<id> -<id>``) -> one
        :class:`SimulatorShift` per token;
      - cluster retirements (``Retire-cluster: <hypothesis_id>``) -> :class:`ClusterRetirement`;
      - a per-hypothesis budget set (``Set-hypothesis-budget: <usd>``) ->
        :class:`BudgetDirective`.
    Lines that are not a recognized directive are skipped (the summary is prose).
    ``outcome`` is ``domain_shift`` iff ANY directive was extracted, else ``no_consensus``.
    Loud (``C5DirectiveParseError``) only on a recognized structured directive with a
    malformed value.
    """
    domain_shifts: list[DomainShift] = []
    simulator_shifts: list[SimulatorShift] = []
    cluster_retirements: list[ClusterRetirement] = []
    budget_directives: list[BudgetDirective] = []
    for summary in summaries:
        for raw_line in summary.summary_md.splitlines():
            _parse_line(
                summary.strategy_sha,
                raw_line,
                domain_shifts,
                simulator_shifts,
                cluster_retirements,
                budget_directives,
            )

    if (
        not domain_shifts
        and not simulator_shifts
        and not cluster_retirements
        and not budget_directives
    ):
        return C5CadenceResult(outcome="no_consensus", allowed_domain_shifts=())

    return C5CadenceResult(
        outcome="domain_shift",
        allowed_domain_shifts=tuple(domain_shifts),
        allowed_simulator_shifts=tuple(simulator_shifts),
        cluster_retirements=tuple(cluster_retirements),
        budget_directives=tuple(budget_directives),
    )


def _parse_line(
    strategy_sha: str,
    raw_line: str,
    domain_shifts: list[DomainShift],
    simulator_shifts: list[SimulatorShift],
    cluster_retirements: list[ClusterRetirement],
    budget_directives: list[BudgetDirective],
) -> None:
    """Dispatch one summary line to its directive family, appending any parsed directive(s).

    A directive is ``<prefix>: <value>`` where ``<prefix>`` is case- and separator-
    insensitive. An unrecognized prefix (or a line with no ``:``) is ignored prose. The
    four families append to their own list so a single line never produces a cross-family
    directive.
    """
    prefix, separator, remainder = raw_line.strip().partition(":")
    if separator == "":
        return
    normalized = prefix.strip().lower().replace("_", "-")
    value = remainder.strip()

    domain_action = _DIRECTIVE_ACTIONS.get(normalized)
    if domain_action is not None:
        shift = _parse_domain_shift(strategy_sha, value, domain_action)
        if shift is not None:
            domain_shifts.append(shift)
        return
    if normalized == _SIMULATOR_SHIFT_PREFIX:
        simulator_shifts.extend(_parse_simulator_shifts(strategy_sha, value))
        return
    if normalized == _RETIRE_CLUSTER_PREFIX:
        retirement = _parse_cluster_retirement(strategy_sha, value)
        if retirement is not None:
            cluster_retirements.append(retirement)
        return
    if normalized == _SET_BUDGET_PREFIX:
        budget_directives.append(_parse_budget_directive(strategy_sha, value))


def _split_rationale(value: str) -> tuple[str, str]:
    """Split a directive value into ``(body, rationale)`` on the first ``|`` (rationale ⇒ '')."""
    body, pipe, rationale = value.partition("|")
    return body.strip(), (rationale.strip() if pipe != "" else "")


def _parse_domain_shift(
    strategy_sha: str, value: str, action: DomainShiftAction
) -> DomainShift | None:
    """Parse a domain directive value into a :class:`DomainShift` (None if the target is empty).

    An empty domain after the prefix is skipped (a directive with no target is a no-op, not
    an error) — preserving the pre-existing prose-tolerant behavior for the domain axis.
    """
    domain, rationale = _split_rationale(value)
    if domain == "":
        return None
    return DomainShift(
        strategy_sha=strategy_sha, domain=domain, rationale=rationale, action=action
    )


def _parse_simulator_shifts(strategy_sha: str, value: str) -> tuple[SimulatorShift, ...]:
    """Parse ``+<id> -<id> ... | <rationale>`` into one :class:`SimulatorShift` per token.

    Each whitespace-separated token must start with ``+`` (add) or ``-`` (remove) followed
    by a non-empty id. A bare ``+``/``-`` (no id) or a token with no sign is a malformed,
    recognized directive -> ``C5DirectiveParseError`` (never a silent no-op). An empty value
    (the directive carried no tokens) yields no shifts.
    """
    body, rationale = _split_rationale(value)
    shifts: list[SimulatorShift] = []
    for token in body.split():
        sign, simulator_id = token[0], token[1:].strip()
        if sign not in ("+", "-") or simulator_id == "":
            raise C5DirectiveParseError(
                f"Allowed-simulator-shift token {token!r} must be '+<id>' or '-<id>' "
                f"with a non-empty id"
            )
        shifts.append(
            SimulatorShift(
                strategy_sha=strategy_sha,
                simulator_id=simulator_id,
                rationale=rationale,
                action="add" if sign == "+" else "remove",
            )
        )
    return tuple(shifts)


def _parse_cluster_retirement(strategy_sha: str, value: str) -> ClusterRetirement | None:
    """Parse a ``Retire-cluster`` value into a :class:`ClusterRetirement` (None if id empty).

    The body is the saturated cluster's ``hypothesis_id``; an empty id after the prefix is a
    no-op (skipped, not an error) — mirroring the prose-tolerant domain directive, since a
    retire directive with no target carries no decision.
    """
    hypothesis_id, rationale = _split_rationale(value)
    if hypothesis_id == "":
        return None
    return ClusterRetirement(
        strategy_sha=strategy_sha, hypothesis_id=hypothesis_id, rationale=rationale
    )


def _parse_budget_directive(strategy_sha: str, value: str) -> BudgetDirective:
    """Parse ``<usd> | <rationale>`` into a :class:`BudgetDirective` (loud on a bad number).

    The body must be a finite, strictly-positive dollar amount; anything else (non-numeric,
    NaN/Inf, <= 0) is a malformed recognized directive -> ``C5DirectiveParseError``. The
    scheduler — not this parser — applies it via ``BudgetTracker.set_cap``.
    """
    body, rationale = _split_rationale(value)
    try:
        usd = float(body)
    except ValueError as exc:
        raise C5DirectiveParseError(
            f"Set-hypothesis-budget value {body!r} is not a number"
        ) from exc
    if not math.isfinite(usd) or usd <= 0.0:
        raise C5DirectiveParseError(
            f"Set-hypothesis-budget value {body!r} must be a finite positive dollar amount"
        )
    return BudgetDirective(
        strategy_sha=strategy_sha, per_hypothesis_usd=usd, rationale=rationale
    )
