"""Unit tests for the pure C5 cadence directive parser (spec 003 §5.5 / SPEC §2, §11).

``parse_c5_cadence`` extracts four directive families from strategy-archive summaries —
domain shifts, simulator-id shifts, cluster retirements, and a per-hypothesis budget set —
and is PURE and I/O-free (it never touches a DomainScope, the ledger, or a BudgetTracker).
These tests assert the parsed directive set (the observable output of the parser), not how
the scheduler later applies it. One behavior per test (DAMP).
"""

from __future__ import annotations

import pytest

from factory.state_machine.c5 import (
    C5DirectiveParseError,
    StrategyArchiveSummary,
    parse_c5_cadence,
)


def _summary(summary_md: str, sha: str = "s1") -> tuple[StrategyArchiveSummary, ...]:
    return (StrategyArchiveSummary(strategy_sha=sha, summary_md=summary_md),)


def test_no_directive_lines_yield_no_consensus() -> None:
    """A summary of pure prose (no recognized directive) parses to no_consensus."""
    result = parse_c5_cadence(_summary("just a paragraph of human reasoning, no directives"))
    assert result.outcome == "no_consensus"
    assert result.allowed_domain_shifts == ()
    assert result.allowed_simulator_shifts == ()
    assert result.cluster_retirements == ()
    assert result.budget_directives == ()


def test_domain_shift_directives_still_parse_unchanged() -> None:
    """The legacy domain-shift grammar is unchanged: add (Allowed-domain-shift) + remove
    (Retire-domain) yield DomainShifts carrying their action."""
    result = parse_c5_cadence(
        _summary(
            "Allowed-domain-shift: dom_a | opened up\n"
            "Retire-domain: dom_b | saturated"
        )
    )
    assert result.outcome == "domain_shift"
    actions = {(s.domain, s.action) for s in result.allowed_domain_shifts}
    assert actions == {("dom_a", "add"), ("dom_b", "remove")}


def test_simulator_shift_parses_plus_and_minus_tokens() -> None:
    """Allowed-simulator-shift yields one SimulatorShift per +id (add) / -id (remove) token,
    sharing the line's rationale."""
    result = parse_c5_cadence(
        _summary("Allowed-simulator-shift: +sim_x -sim_y +sim_z | toolchain change")
    )
    assert result.outcome == "domain_shift"
    parsed = {(s.simulator_id, s.action) for s in result.allowed_simulator_shifts}
    assert parsed == {("sim_x", "add"), ("sim_y", "remove"), ("sim_z", "add")}
    assert all(s.rationale == "toolchain change" for s in result.allowed_simulator_shifts)


def test_simulator_shift_with_a_bad_token_is_loud() -> None:
    """A recognized simulator-shift directive with a token missing a sign/id is a malformed
    structured directive -> C5DirectiveParseError (never a silent no-op)."""
    with pytest.raises(C5DirectiveParseError):
        parse_c5_cadence(_summary("Allowed-simulator-shift: sim_no_sign | bad"))


def test_retire_cluster_parses_the_hypothesis_id_on_its_own_axis() -> None:
    """Retire-cluster yields a ClusterRetirement naming the saturated cluster's hypothesis_id,
    and is DISTINCT from Retire-domain (a domain shift): the two never cross families, so a
    retire-cluster id is never mistaken for a removed domain (the B3-G2 axis fix)."""
    result = parse_c5_cadence(
        _summary(
            "Retire-cluster: hyp-abc123 | gap-cluster saturated\n"
            "Retire-domain: plasma | domain exhausted"
        )
    )
    assert result.outcome == "domain_shift"
    assert [(r.hypothesis_id, r.rationale) for r in result.cluster_retirements] == [
        ("hyp-abc123", "gap-cluster saturated")
    ]
    # The Retire-domain line is a DomainShift(remove), NOT a cluster retirement.
    assert [(s.domain, s.action) for s in result.allowed_domain_shifts] == [("plasma", "remove")]


def test_retire_cluster_with_empty_id_is_a_skipped_no_op() -> None:
    """A Retire-cluster directive with no hypothesis_id is prose-tolerant (skipped, not loud),
    mirroring the empty-domain directive — a retire with no target carries no decision."""
    result = parse_c5_cadence(_summary("Retire-cluster:  | nothing named"))
    assert result.outcome == "no_consensus"
    assert result.cluster_retirements == ()


def test_set_budget_parses_a_positive_dollar_amount() -> None:
    """Set-hypothesis-budget yields a BudgetDirective carrying the per-hypothesis USD."""
    result = parse_c5_cadence(_summary("Set-hypothesis-budget: 1200.5 | a >$1k run"))
    assert result.outcome == "domain_shift"
    assert len(result.budget_directives) == 1
    directive = result.budget_directives[0]
    assert directive.per_hypothesis_usd == 1200.5
    assert directive.rationale == "a >$1k run"


@pytest.mark.parametrize("body", ["abc", "0", "-50", "inf", "nan"])
def test_set_budget_rejects_non_positive_or_non_finite(body: str) -> None:
    """A recognized Set-hypothesis-budget directive whose value is non-numeric, <= 0, or
    non-finite is loud (C3-G3 integrity: a budget the council authored must not silently
    degrade)."""
    with pytest.raises(C5DirectiveParseError):
        parse_c5_cadence(_summary(f"Set-hypothesis-budget: {body} | bad"))


def test_all_four_families_coexist_in_one_summary() -> None:
    """A summary mixing all four directive families yields each set, with outcome domain_shift."""
    result = parse_c5_cadence(
        _summary(
            "Allowed-domain-shift: dom_a | grow\n"
            "Allowed-simulator-shift: +sim_x | add a sim\n"
            "Retire-cluster: hyp-xyz | saturated\n"
            "Set-hypothesis-budget: 500 | headroom\n"
            "some trailing prose that is not a directive"
        )
    )
    assert result.outcome == "domain_shift"
    assert [s.domain for s in result.allowed_domain_shifts] == ["dom_a"]
    assert [s.simulator_id for s in result.allowed_simulator_shifts] == ["sim_x"]
    assert [r.hypothesis_id for r in result.cluster_retirements] == ["hyp-xyz"]
    assert [b.per_hypothesis_usd for b in result.budget_directives] == [500.0]


def test_directives_are_separator_and_case_insensitive() -> None:
    """Directive prefixes normalize underscores/case, mirroring the domain-shift grammar."""
    result = parse_c5_cadence(
        _summary("ALLOWED_SIMULATOR_SHIFT: +sim_x | mixed case + underscores")
    )
    assert [s.simulator_id for s in result.allowed_simulator_shifts] == ["sim_x"]


def test_parser_leaves_decision_record_fields_none() -> None:
    """The parser is the producer of directives ONLY: the scheduler-owned decision_record /
    decision_record_hash fields are None on a parse-only result (the parser persists nothing)."""
    result = parse_c5_cadence(_summary("Allowed-domain-shift: dom_a | grow"))
    assert result.decision_record is None
    assert result.decision_record_hash is None
