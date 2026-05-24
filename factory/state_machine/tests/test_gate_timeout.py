"""Gate timeout: a hung gate body fires GateTimeoutError and routes to intractable
(spec 003 §6, §7 #3).

A gate body that exceeds its configured ``timeout_seconds`` must not pin the
orchestrator: ``run_gate`` bounds the dispatcher in a worker thread and raises
``GateTimeoutError`` on overrun, shutting the pool down NON-blocking (it does not
wait on the hung thread). ``run_cycle`` catches that at the loop boundary and ends
the cycle at ``terminate_intractable`` (-> ``EvidenceResult.intractable``).

This drives a dispatcher that blocks far longer than the gate's timeout and asserts:
  - the cycle terminates ``intractable`` (the documented timeout terminal), and
  - it does so PROMPTLY — within a small multiple of the (sub-second) timeout, far
    under the dispatcher's block — which is the observable proof that the executor
    shutdown is non-blocking (a blocking ``shutdown(wait=True)`` would stall here for
    the full block duration).

The gate's ``timeout_seconds`` is forced to a sub-second value for the test by
swapping in a short-timeout ``GateConfig`` (the real G0 timeout is 5 s — too slow to
assert "promptly" against). The hung worker waits on a release Event that the test
sets in teardown so no thread is leaked.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from factory.artifacts import Budget, DomainScope, EvidenceResult, GapCandidate
from factory.ledger import Ledger
from factory.state_machine.api import Gate, GateOutcome, GateTimeoutError, StateMachine
from factory.state_machine.mock import build_mock_dispatchers
from factory.state_machine.types import GateContext, GateDispatcher, GateResult, TerminalState

# The gate timeout we force for the test, and the (much longer) time the hung gate
# would block if never interrupted. The gap between them is what makes "promptly"
# meaningful: a non-blocking shutdown returns near _TIMEOUT_S; a blocking one near
# _BLOCK_S.
_TIMEOUT_S = 1
_BLOCK_S = 30.0
# Generous upper bound for a prompt return (timeout + thread/scheduler slack), still
# far below _BLOCK_S so it can only pass if the shutdown did not wait on the worker.
_PROMPT_CEILING_S = 8.0


@pytest.fixture
def release() -> Iterator[threading.Event]:
    """An Event the hung gate body waits on; set in teardown to free the worker."""
    event = threading.Event()
    try:
        yield event
    finally:
        event.set()


def _force_short_timeout(machine: StateMachine, gate: Gate, seconds: int) -> None:
    """Swap in a GateConfig with a short timeout for one gate (test seam).

    The loaded per-gate timeout is the only knob that decides the gate's wall-clock
    bound; the suite cannot edit the shipped YAML, so it replaces the in-memory
    GateConfig for this one gate with a short-timeout copy.
    """
    config = machine._gate_configs[gate]  # noqa: SLF001 — white-box timeout seam
    machine._gate_configs[gate] = replace(config, timeout_seconds=seconds)  # noqa: SLF001


def _hanging_dispatcher(gate: Gate, release: threading.Event) -> GateDispatcher:
    """Build a dispatcher whose body blocks until released (or _BLOCK_S elapses)."""

    def _dispatch(context: GateContext) -> GateResult:
        del context  # the hung body ignores its context; it only blocks
        release.wait(timeout=_BLOCK_S)
        return GateResult(
            gate=gate,
            outcome=GateOutcome.PASS,
            output_artifact_hash=None,
            duration_s=0.0,
            cost_usd=0.0,
            notes="hung gate body (should have timed out)",
            metadata={},
            next_step=Gate.TERMINATE,
        )

    return _dispatch


def test_hung_gate_times_out_to_intractable_promptly(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    release: threading.Event,
) -> None:
    """A G0 body that blocks far past its timeout ends the cycle intractable, and the
    cycle returns promptly (proving the non-blocking executor shutdown)."""
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G0_DOMAIN] = _hanging_dispatcher(Gate.G0_DOMAIN, release)

    machine = StateMachine(
        cycle_id="cycle-timeout",  # type: ignore[arg-type]  # CycleId is a NewType[str]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=tmp_path / "cycle-timeout",
        ledger=Ledger(cycle_id=None, mock_mode=True),
        dispatchers=dispatchers,
    )
    _force_short_timeout(machine, Gate.G0_DOMAIN, _TIMEOUT_S)

    started = time.monotonic()
    entry = machine.run_cycle(seed_gap)
    elapsed = time.monotonic() - started

    # The timeout routed to the intractable terminal (spec §6 table).
    assert entry.result is EvidenceResult.INTRACTABLE
    assert entry.terminal_state == TerminalState.INTRACTABLE.value
    # Prompt: returned near the timeout, NOT after the gate's long block.
    assert elapsed < _PROMPT_CEILING_S


def test_run_gate_raises_gate_timeout_error_on_overrun(
    tmp_path: Path,
    seed_gap: GapCandidate,
    domain_scope: DomainScope,
    budget: Budget,
    ledger: Ledger,
    release: threading.Event,
) -> None:
    """run_gate itself raises the typed GateTimeoutError when a gate body overruns its
    timeout (the error the run loop catches and maps to intractable)."""
    dispatchers = dict(build_mock_dispatchers())
    dispatchers[Gate.G0_DOMAIN] = _hanging_dispatcher(Gate.G0_DOMAIN, release)

    machine = StateMachine(
        cycle_id="cycle-timeout",  # type: ignore[arg-type]
        domain_scope=domain_scope,
        budget=budget,
        run_dir=tmp_path / "cycle-timeout",
        ledger=ledger,
        dispatchers=dispatchers,
    )
    _force_short_timeout(machine, Gate.G0_DOMAIN, _TIMEOUT_S)

    # run_gate's required-artifact check is satisfied by the inputs map (G0 requires a
    # GapCandidate); the event emitter creates the run dir on first use, so run_gate
    # stands alone here.
    started = time.monotonic()
    with pytest.raises(GateTimeoutError):
        machine.run_gate(Gate.G0_DOMAIN, {seed_gap.artifact_type: seed_gap.provenance_hash})
    elapsed = time.monotonic() - started

    assert elapsed < _PROMPT_CEILING_S
