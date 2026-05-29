"""Per-cycle execution faults route to a terminal; they never crash the run loop.

SM-P0-1 (spec 003 §6): a gate body that raises a per-cycle EXECUTION fault — an
exhausted/refused LLM council (``CouncilError``), an OpenAlex / literature API failure
(``LiteratureError``), a simulator-adapter failure (``AdapterError``), a writer failure
(``WriterError``), a selector failure (``SelectorError``), or a transient LLM transport
fault (``TransientAPIError``) — must NOT escape ``run_cycle``. An autonomous factory
routes the cycle to ``terminate_intractable`` and moves on to the next hypothesis,
rather than dying on a transient vendor 429. Before the fix the run loop caught only
``{budget caps, GateTimeoutError, GenVerError, ArtifactNotFound}``, so every one of
these escaped uncaught and a single transient LLM failure aborted the whole multi-cycle
run.

A CONFIG/auth fault (``OpenAlexAuthError`` / ``OpenAlexPermanentError``) is the
deliberate exception: it is a misconfiguration, not a per-cycle condition, so it
re-raises LOUD (fail fast) instead of being absorbed into a terminal — consistent with
``OpenRouterAuthError`` on the LLM side staying loud.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.adapter.errors import AdapterContractViolation, AdapterError
from factory.artifacts import Budget, DomainScope, EvidenceResult, GapCandidate
from factory.council.errors import CouncilError
from factory.fidelity.errors import AdapterRunFailed, LadderEmpty, TierOutOfOrder
from factory.ledger import Ledger
from factory.literature.config.policy import PolicyConfigError
from factory.literature.errors import (
    GraphStoreCorruption,
    LiteratureError,
    OpenAlexAuthError,
    OpenAlexPermanentError,
)
from factory.llm_client import OpenRouterRateLimitError, TransientAPIError
from factory.selector.errors import SelectorConfigError, SelectorError
from factory.state_machine.api import Gate, StateMachine
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import GateContext, GateDispatcher, GateResult, TerminalState
from factory.writer.errors import CitationFabrication, NoCouncilVerdictsToEmbed, WriterError


def _raising_dispatcher(exc: Exception) -> GateDispatcher:
    """A gate body that raises ``exc`` the instant it runs (ignores its context)."""

    def _dispatch(context: GateContext) -> GateResult:
        del context
        raise exc

    return _dispatch


def _machine_raising_at_g0(
    tmp_path: Path,
    cycle_id: str,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    exc: Exception,
) -> StateMachine:
    """A StateMachine whose G0 body raises ``exc`` (the rest are mock-happy-path)."""
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G0_DOMAIN] = _raising_dispatcher(exc)
    return StateMachine(
        cycle_id=cycle_id,  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=tmp_path / cycle_id,
        ledger=ledger,
        dispatchers=dispatchers,
    )


@pytest.mark.parametrize(
    "exc",
    [
        CouncilError("LLM council exhausted its retries"),
        LiteratureError("OpenAlex API exhausted"),
        AdapterError("simulator adapter crashed"),
        WriterError("writer drafting failed"),
        SelectorError("selector failed"),
        TransientAPIError("transient transport fault"),
        OpenRouterRateLimitError("429 rate limited"),
        AdapterRunFailed("oracle-tier simulator run failed"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_execution_fault_routes_to_intractable(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    exc: Exception,
) -> None:
    """Each per-cycle execution fault at a gate ends the cycle intractable, not a crash.

    ``run_cycle`` returns a real terminal ``EvidenceLedgerEntry`` (result=intractable)
    instead of propagating the exception out of the loop — the observable proof that the
    autonomous factory survives a transient gate fault.
    """
    machine = _machine_raising_at_g0(
        tmp_path, "cycle-exec-fault", domain_scope, budget, ledger, exc
    )

    entry = machine.run_cycle(seed_gap)

    assert entry.result is EvidenceResult.INTRACTABLE
    assert entry.terminal_state == TerminalState.INTRACTABLE.value


@pytest.mark.parametrize(
    "exc",
    [
        # config / auth (operator misconfiguration)
        OpenAlexAuthError("missing/invalid OpenAlex credential"),
        OpenAlexPermanentError("permanent 401 from OpenAlex", status_code=401),
        PolicyConfigError("traversal policy invalid"),
        SelectorConfigError("selector weights do not sum to 1"),
        # integrity / corruption (never define away)
        CitationFabrication("an emitted \\cite traces to no Paper Store / Ledger entry"),
        GraphStoreCorruption("OpenAlex graph cache schema marker invalid"),
        # state-machine / adapter / ladder bug (a should-never-happen invariant violation)
        NoCouncilVerdictsToEmbed("G5 invoked the Writer before C3+C4 ran"),
        AdapterContractViolation("adapter emitted output violating its run-artifact contract"),
        LadderEmpty("ExperimentSpec.fidelity_ladder is empty"),
        TierOutOfOrder("fidelity ladder driven out of order"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_loud_fault_propagates(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    exc: Exception,
) -> None:
    """A config/auth, integrity, or state-machine-bug fault is NOT absorbed — it fails loud.

    Each of these subclasses an execution-fault base (LiteratureError/WriterError/
    SelectorError) caught by the run loop, but is re-raised via `_LOUD_FAULTS` rather than
    routed to intractable: a misconfiguration, a fabricated citation, a corrupted cache,
    or an orchestration bug must surface for operator/developer attention, never be
    silently downgraded to a transient per-cycle dead-end.
    """
    machine = _machine_raising_at_g0(
        tmp_path, "cycle-loud-fault", domain_scope, budget, ledger, exc
    )

    with pytest.raises(type(exc)):
        machine.run_cycle(seed_gap)
