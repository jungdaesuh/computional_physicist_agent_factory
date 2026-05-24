# errors.py — Exception hierarchy for the state_machine orchestrator (spec 003 §6).
#
# Every error here subclasses the canonical factory.artifacts.FactoryError so the
# operator and ledger can catch one base type. There is NO local FactoryError
# redefinition — the previous bare-Exception copy was a spec violation (design §1).
#
# These are integrity/configuration boundaries: a missing route, an unimportable
# implementing module, or a missing input artifact is a bug in configuration or an
# upstream gate, never a recoverable runtime edge. They are raised loudly and are
# not absorbed (spec §6).

from __future__ import annotations

from factory.artifacts import FactoryError


class StateMachineError(FactoryError):
    """Base exception for non-gate state_machine faults (e.g. checkpoint I/O).

    Kept (now correctly rooted at the canonical FactoryError, not a local bare
    Exception) because the reusable checkpoint helper raises it.
    """


class GateError(FactoryError):
    """Base class for every state-machine gate failure (spec 003 §6)."""


class GateTimeoutError(GateError):
    """A gate body exceeded its configured ``timeout_seconds``.

    The run loop routes this to ``TerminalState.INTRACTABLE`` rather than
    propagating it (spec §6 table); it is raised by ``run_gate`` and caught at the
    loop boundary.
    """


class GateRouteUndefined(GateError):
    """A gate returned an outcome with no successor in ``gate_routes.yaml``.

    A configuration bug — the route table must be exhaustive for every outcome a
    gate can emit. Never defaulted (spec §5.3).
    """


class ArtifactNotFound(GateError):
    """A required input artifact hash was absent from the cycle's ``inputs`` map.

    Indicates an upstream gate did not persist its output. The run loop routes this
    to ``TerminalState.INCONCLUSIVE`` (spec §6 table).
    """


class RouteCycleDetected(GateError):
    """The route table contains a cycle; it must be a DAG (spec §5.3).

    Raised by startup route validation (``validate_routes`` / the ``validate-routes``
    CLI subcommand). The factory refuses to run cycles until the YAML is fixed.
    """


class ImplementingModuleMissing(GateError):
    """A live gate dispatch was requested but no dispatcher was provided for it.

    Raised when a ``StateMachine`` is constructed without ``dispatchers`` and not in
    ``mock_mode`` (spec §6). Live dispatchers are injected by the operator (W2-B's
    ``build_live_dispatchers``); the state machine never imports them itself.
    """
