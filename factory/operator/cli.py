"""Factory operator command line interface.

The operator is the thin multi-cycle loop ABOVE the spec-003 StateMachine: for
each bounded cycle it drives ``StateMachine.run_cycle`` (live or mock) via the
``factory.operator.live`` cycle driver, ticks the C5 program-direction scheduler
between cycles, and prints the terminal ``EvidenceLedgerEntry``. It owns no gate
logic — that lives behind the StateMachine dispatch seam.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from factory.artifacts import CycleId, EvidenceLedgerEntry
from factory.budget import BudgetConfigError, BudgetError
from factory.logging_setup import configure_logging
from factory.operator.api import NonLoopbackBindRejected
from factory.operator.auth import is_mock_mode
from factory.operator.errors import (
    AmbiguousHypothesisId,
    ApprovalDenied,
    ConfigurationInvalid,
    CycleNotFound,
    FactoryNotRunning,
    OperatorError,
    TelemetryUnavailable,
)
from factory.operator.live import (
    DiscoveryBounds,
    aggregate_halt_active,
    append_operator_event,
    build_c5_scheduler,
    factory_is_paused,
    get_live_cycle_detail,
    get_live_mission_control,
    inspect_hypothesis,
    new_cycle_id,
    operator_budget_tracker,
    read_budget_snapshot,
    record_g6_decision,
    run_live_cycle,
    run_mock_cycle,
    wait_while_paused,
    write_control_event,
)
from factory.operator.mock import (
    get_mock_cycle_detail,
    get_mock_mission_control,
)

logger = logging.getLogger("factory.operator.cli")

# CLI exit-code taxonomy (spec 015 §5.1 / §6): success, config error, factory-state
# error, validation error, approval denied, non-loopback bind rejected, and a catch-all
# for any other FactoryError. The SSOT mapping is `_EXIT_CODES`; `_exit_code_for`
# resolves an exception to its code.
_EXIT_OK = 0
_EXIT_OTHER = 1
_EXIT_CONFIG = 2
_EXIT_FACTORY_STATE = 3
_EXIT_VALIDATION = 4
_EXIT_APPROVAL_DENIED = 5
_EXIT_NONLOOPBACK = 6

# Infrastructure config: the container/host deployment supplies the bind address
# and port via env (a single-host deploy maps the container port, which requires
# binding the container interface). Defaults stay loopback so a bare `factory
# serve` is safe by default.
_HOST_ENV_VAR = "FACTORY_HOST"
_PORT_ENV_VAR = "FACTORY_PORT"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _exit_code_for(exc: BaseException) -> int:
    """Map an exception to the CLI exit-code taxonomy (spec §5.1 / §6).

    Each operator failure surfaces a distinct, scriptable code: configuration (2),
    factory-state/telemetry (3), validation/cycle/ambiguity (4), approval denied (5),
    non-loopback bind (6); any other ``FactoryError`` is the catch-all (1). The
    mapping is checked most-specific-first.

    ``PackagingNotApproved`` is intentionally NOT listed here: it subclasses
    ``ApprovalDenied`` (an unapproved external handoff IS an approval denial), so it
    inherits the approval-denied code (5) via the ``ApprovalDenied`` branch — one SSOT,
    no duplicate mapping. ``ReportNotFound`` / ``FigureMissing`` /
    ``UnsupportedFigureFormat`` are validation faults (an unknown report id, a
    missing or format-invalid on-disk asset), so they map to 4.

    ``BudgetConfigError`` is a CONFIG fault (e.g. ``budget set`` with a per-hypothesis
    cap above the aggregate), so it maps to 2 — checked BEFORE the generic
    ``BudgetError`` branch (which maps the operational budget faults to factory-state 3),
    most-specific-first. This is the SSOT mapping for every ``set_cap`` caller, not just
    ``budget set``.
    """
    from factory.operator.release import (
        FigureMissing,
        ReportNotFound,
        UnsupportedFigureFormat,
    )

    if isinstance(exc, NonLoopbackBindRejected):
        return _EXIT_NONLOOPBACK
    if isinstance(exc, ApprovalDenied):
        return _EXIT_APPROVAL_DENIED
    if isinstance(exc, ConfigurationInvalid | BudgetConfigError):
        return _EXIT_CONFIG
    if isinstance(exc, FactoryNotRunning | TelemetryUnavailable | BudgetError):
        return _EXIT_FACTORY_STATE
    validation_errors = (
        CycleNotFound,
        AmbiguousHypothesisId,
        ReportNotFound,
        FigureMissing,
        UnsupportedFigureFormat,
    )
    if isinstance(exc, validation_errors):
        return _EXIT_VALIDATION
    return _EXIT_OTHER


def _resolve_mock_mode(args: argparse.Namespace) -> bool:
    """Resolve mock vs. live: the global/sub ``--mock-mode`` flag OR ``FACTORY_MOCK=1``.

    SSOT for the operator's mock decision on the CLI; mirrors ``auth.is_mock_mode`` for
    the env side so a command and the HTTP server agree on the mode.
    """
    return bool(getattr(args, "mock_mode", False)) or is_mock_mode()


def _apply_global_flags(args: argparse.Namespace) -> None:
    """Apply the cross-cutting global flags (verbosity + config-dir) before dispatch.

    ``--config-dir`` sets ``FACTORY_CONFIG_DIR`` so every downstream config read
    (lineup, budget, pricing) resolves under it (spec §LOCAL-DEBUG). ``--quiet`` and
    ``--verbose`` are mutually exclusive (both → ``ConfigurationInvalid``) and set the
    log level on the ``factory`` parent logger, which (via logger-hierarchy
    propagation) governs the verbosity of EVERY ``factory.*`` module — artifacts,
    ledger, telemetry, state_machine, operator — not just the operator. ``--quiet``
    suppresses the per-cycle INFO trace flood (ERROR+ only), ``--verbose`` surfaces
    DEBUG across the factory, and the default leaves the INFO baseline pinned by
    ``configure_logging``. A mock ``--mock-mode`` flag is propagated to the env so a
    spawned child / the auth layer sees it too.
    """
    quiet = bool(getattr(args, "quiet", False))
    verbose = bool(getattr(args, "verbose", False))
    if quiet and verbose:
        raise ConfigurationInvalid("--quiet and --verbose are mutually exclusive.")

    config_dir = getattr(args, "config_dir", None)
    if config_dir is not None:
        os.environ["FACTORY_CONFIG_DIR"] = str(config_dir)
    if getattr(args, "mock_mode", False):
        os.environ["FACTORY_MOCK"] = "1"

    level = logging.DEBUG if verbose else (logging.ERROR if quiet else logging.INFO)
    logging.getLogger("factory").setLevel(level)


@contextmanager
def _scoped_global_flags(args: argparse.Namespace) -> Iterator[None]:
    """Apply env-backed global flags for one CLI invocation, then restore them."""
    previous_config_dir = os.environ.get("FACTORY_CONFIG_DIR")
    previous_mock = os.environ.get("FACTORY_MOCK")
    config_changed = getattr(args, "config_dir", None) is not None
    mock_changed = bool(getattr(args, "mock_mode", False))
    try:
        _apply_global_flags(args)
        yield
    finally:
        if config_changed:
            _restore_env_var("FACTORY_CONFIG_DIR", previous_config_dir)
        if mock_changed:
            _restore_env_var("FACTORY_MOCK", previous_mock)


def _restore_env_var(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _emit(payload: dict[str, object], *, output_format: str, text: str, quiet: bool) -> None:
    """Print a command result as JSON (machine) or a human text line (honors --quiet)."""
    if output_format == "json":
        print(json.dumps(payload))
    elif not quiet:
        print(text)


def _operator_username() -> str:
    """The acting operator's username for control events + the audit log.

    Sourced from ``FACTORY_OPERATOR`` then the OS login, falling back to ``operator``;
    a non-secret identity attribute, recorded so every mutation names its actor.
    """
    return os.environ.get("FACTORY_OPERATOR") or _os_login() or "operator"


def _os_login() -> str | None:
    """Best-effort OS login name (None when it cannot be determined)."""
    try:
        return os.getlogin()
    except OSError:
        return os.environ.get("USER") or os.environ.get("LOGNAME")


def _bounded_cycle_count(cycles: int, multi_cycle: bool) -> int:
    """Resolve the bounded cycle count for a launch (>=1; >=2 when --multi-cycle)."""
    if cycles < 1:
        raise SystemExit("--cycles must be at least 1")
    if multi_cycle and cycles == 1:
        return 2
    return cycles


def _entry_payload(cycle_id: CycleId, entry: EvidenceLedgerEntry) -> dict[str, object]:
    """The terminal EvidenceLedgerEntry projected to the CLI's cycle_complete record.

    Surfaces the durable outcome of one cycle: the granular terminal state, the
    closed EvidenceResult, the hypothesis fingerprint, and the entry's content hash
    (its ledger identity), so a caller scripting the CLI sees the real result rather
    than a synthetic gate list.
    """
    return {
        "event": "cycle_complete",
        "cycle_id": str(cycle_id),
        "hypothesis_id": str(entry.hypothesis_id),
        "terminal_state": entry.terminal_state,
        "result": entry.result.value,
        "entry_hash": entry.provenance_hash,
    }


def _print_cycle_complete(
    cycle_id: CycleId, entry: EvidenceLedgerEntry, *, output_format: str
) -> None:
    """Print one cycle's terminal entry in the requested format (json|text)."""
    if output_format == "json":
        print(json.dumps(_entry_payload(cycle_id, entry)))
    else:
        print(
            f"{cycle_id}: {entry.terminal_state} "
            f"(result={entry.result.value}, hypothesis={entry.hypothesis_id})"
        )


class _StopSignal:
    """A SIGINT/SIGTERM-set flag the multi-cycle loop checks between cycles.

    Lets a parked (paused) loop exit cleanly on Ctrl-C / docker stop instead of
    blocking forever on a resume that may never come (spec §5.3: SIGINT exits
    cleanly). The handler only sets the flag; the loop polls it at safe points.
    """

    def __init__(self) -> None:
        self._stop = False

    def requested(self) -> bool:
        """True once a stop signal has been received."""
        return self._stop

    def install(self) -> None:
        """Install SIGINT/SIGTERM handlers that flip the flag (best effort)."""
        def _handler(_signum: int, _frame: object) -> None:
            self._stop = True
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                # Not on the main thread (e.g. under a test runner) — skip; the loop
                # still honors an explicit stop flag, just not the OS signal.
                logger.debug("Could not install handler for signal %s", sig)


def _emit_factory_halt(output_format: str) -> None:
    """Emit the terminal ``factory_halt`` record when the aggregate kill switch tripped.

    Loud + scriptable: a JSON ``{"event": "factory_halt", ...}`` line (or a human line)
    AND a WARNING log, so an operator scripting the loop sees the program-global budget
    halt as a distinct terminal reason — not a silent stop or a generic cycle-bound end.
    """
    logger.warning(
        "Aggregate-cap kill switch is active (runs/_control/%s): STOPPING the "
        "multi-cycle loop before the next budget-spending cycle (spec 013 §5.5 / "
        "SPEC §10 #7). Clear the halt (factory budget set --aggregate-usd <higher> with "
        "an explicit operator decision) before relaunching.",
        "HALT_AGGREGATE_CAP",
    )
    if output_format == "json":
        print(json.dumps({"event": "factory_halt", "reason": "aggregate_cap_reached"}))
    else:
        print("factory halt: aggregate_cap_reached (program-wide budget kill switch)")


def _honor_control_gate(
    stop: _StopSignal, *, mock_mode: bool, output_format: str
) -> bool:
    """The between-cycle control gate: return True to run the next cycle, False to STOP.

    Three real controls are checked here, BEFORE the loop spends on another cycle:

    1. Aggregate-cap kill switch (safety-critical, spec 013 §5.5 / SPEC §10 #7): if the
       program-wide ``HALT_AGGREGATE_CAP`` sentinel is set, the loop STOPS immediately
       with a loud ``factory_halt`` record. The state machine routes only the cycle that
       tripped the cap to INTRACTABLE; this is what prevents every REMAINING cycle from
       re-tripping the sentinel-backed cap and burning as intractable too.
    2. Stop signal (SIGINT/SIGTERM): a clean exit without starting another cycle.
    3. Operator pause: parks here on the persisted pause/resume events until a ``resume``
       (real control, not a label) — emitting ``factory_paused`` on entry — or breaks if
       a stop arrives while parked. The same events are polled by the state machine
       between gates (W4b), so one pause halts both the loop and the in-flight cycle.
    """
    if aggregate_halt_active(mock_mode=mock_mode):
        _emit_factory_halt(output_format)
        return False
    if stop.requested():
        return False
    if not factory_is_paused(mock_mode=mock_mode):
        return True
    if output_format == "json":
        print(json.dumps({"event": "factory_paused", "reason": "operator_pause_event"}))
    elif output_format != "json":
        print("factory paused: awaiting operator resume")
    return wait_while_paused(mock_mode=mock_mode, should_stop=stop.requested)


def _start_mock(cycles: int, *, multi_cycle: bool, output_format: str) -> None:
    """Run N bounded cycles through the StateMachine in mock mode (no network/LLM).

    Each cycle is driven by ``run_mock_cycle`` (StateMachine(..., mock_mode=True)),
    writing the real on-disk layout into the isolated mock workspace. The C5
    scheduler is ticked between cycles (a no-op in mock mode — no council runner is
    wired, mirroring the StateMachine seam). The loop honors the between-cycle control
    gate (aggregate-cap kill switch, stop signal, operator pause/resume) before each
    cycle, so a tripped aggregate cap STOPS the loop instead of burning every remaining
    cycle as intractable.
    """
    cycle_count = _bounded_cycle_count(cycles, multi_cycle)
    scheduler = build_c5_scheduler(mock_mode=True)
    stop = _StopSignal()
    stop.install()
    if output_format == "json":
        print(json.dumps({"event": "factory_start", "mode": "mock", "cycles": cycle_count}))
    else:
        print(f"factory start: mock mode, cycles={cycle_count}")

    for _ in range(cycle_count):
        if not _honor_control_gate(stop, mock_mode=True, output_format=output_format):
            break
        cycle_id = new_cycle_id("mock-cycle")
        entry = run_mock_cycle(cycle_id, seed_query=f"mock seed {cycle_id}")
        _print_cycle_complete(cycle_id, entry, output_format=output_format)
        scheduler.tick()

    _stop(output_format)


def _live_seed(seed: str | None) -> str:
    """Require a non-empty live discovery seed (no open-problems registry yet)."""
    if seed is None or seed.strip() == "":
        raise SystemExit(
            "factory start live mode requires --seed until the open-problems registry is "
            "implemented"
        )
    return seed.strip()


def _start_live(
    seed: str | None,
    cycles: int,
    *,
    multi_cycle: bool,
    output_format: str,
    cycle_id: str | None,
    discovery: DiscoveryBounds,
) -> None:
    """Run N bounded real cycles, each driving ``StateMachine.run_cycle`` (spec 003).

    Per cycle: ``run_live_cycle`` builds the seed GapCandidate from ``seed``, the
    per-cycle Ledger/Budget/DomainScope, and the live dispatchers
    (``build_live_dispatchers``, with the bounded ``discovery`` knobs forwarded to
    G0), then runs the state machine to a terminal EvidenceLedgerEntry — which is
    printed. A unique cycle id (timestamp+uuid) is minted per cycle (the first may be
    supplied by the launcher via ``--cycle-id`` so the spawning operator and this
    child agree on the workspace). The C5 scheduler is ticked between cycles (§5.5).
    The loop honors the between-cycle control gate (aggregate-cap kill switch + operator
    pause/resume) via the persisted control sentinels/events, so a tripped aggregate cap
    STOPS the loop and a ``factory pause`` halts before the next budget-spending cycle.
    """
    seed_query = _live_seed(seed)
    cycle_count = _bounded_cycle_count(cycles, multi_cycle)
    scheduler = build_c5_scheduler(mock_mode=False)
    stop = _StopSignal()
    stop.install()
    if output_format == "json":
        print(json.dumps({"event": "factory_start", "mode": "live", "cycles": cycle_count}))
    else:
        print(f"factory start: live mode, cycles={cycle_count}")

    for index in range(cycle_count):
        # Between-cycle control gate BEFORE spending on the next cycle: STOP on the
        # aggregate-cap kill switch (safety: don't burn every remaining cycle as
        # intractable), park on an operator pause until a resume, or break cleanly if a
        # stop signal arrives.
        if not _honor_control_gate(stop, mock_mode=False, output_format=output_format):
            break
        # The launcher-supplied id seeds only the first cycle; the rest are minted
        # here so a multi-cycle launch never reuses one workspace directory.
        this_cycle = (
            CycleId(cycle_id) if index == 0 and cycle_id else new_cycle_id()
        )
        entry = run_live_cycle(seed_query, this_cycle, discovery=discovery)
        _print_cycle_complete(this_cycle, entry, output_format=output_format)
        scheduler.tick()

    _stop(output_format)


def _stop(output_format: str) -> None:
    """Print the terminal factory_stop record once the cycle bound is reached."""
    if output_format == "json":
        print(json.dumps({"event": "factory_stop", "reason": "cycle_bound_reached"}))
    else:
        print("factory stop: cycle_bound_reached")


def _run_start(args: argparse.Namespace) -> None:
    # Apply an optional pre-run daily dollar cap through the real BudgetTracker
    # (spec §5.1 `--daily-cap-usd`), never bypassing it — so the launched cycles are
    # bounded by the operator-set cap. Skipped in mock mode (the tracker is a no-op
    # persister there) to keep mock launches side-effect-isolated.
    if getattr(args, "daily_cap_usd", None) is not None and not args.mock_mode:
        operator_budget_tracker(mock_mode=False).set_cap(daily_usd=args.daily_cap_usd)
    if args.mock_mode:
        _start_mock(
            cycles=args.cycles,
            multi_cycle=args.multi_cycle,
            output_format=args.output_format,
        )
        return
    _start_live(
        seed=args.seed,
        cycles=args.cycles,
        multi_cycle=args.multi_cycle,
        output_format=args.output_format,
        cycle_id=args.cycle_id,
        discovery=DiscoveryBounds(
            max_depth=args.max_depth,
            branch_factor=args.branch_factor,
            max_nodes=args.max_nodes,
            max_pages=args.max_pages,
            wall_clock_seconds=args.wall_clock_seconds,
            promote_top_k=args.promote_top_k,
        ),
    )


def _is_loopback(host: str) -> bool:
    """Whether ``host`` is a loopback interface (safe to bind without opt-in)."""
    return host in _LOOPBACK_HOSTS


def _resolve_bind_host(cli_host: str | None) -> str:
    """Resolve the effective bind host and enforce the relaxed non-loopback guard.

    Precedence: ``$FACTORY_HOST`` (the deployment's explicit choice) wins, else the
    ``--host`` flag, else the loopback default. A non-loopback address is permitted
    ONLY when it came from ``$FACTORY_HOST`` being explicitly set — the deliberate
    container/host opt-in. A non-loopback ``--host`` flag WITHOUT ``$FACTORY_HOST``
    is rejected (``NonLoopbackBindRejected``), so the default posture stays
    loopback-only and a public bind is always an explicit, env-driven decision.
    """
    env_host = os.environ.get(_HOST_ENV_VAR)
    if env_host is not None and env_host.strip() != "":
        return env_host.strip()
    host = cli_host if cli_host is not None else _DEFAULT_HOST
    if not _is_loopback(host):
        raise NonLoopbackBindRejected(
            f"Non-loopback bind address {host!r} requires {_HOST_ENV_VAR} to be set "
            "explicitly (deliberate container/host opt-in)."
        )
    return host


def _resolve_bind_port(cli_port: int | None) -> int:
    """Resolve the bind port: ``$FACTORY_PORT`` > ``--port`` flag > default.

    A malformed ``$FACTORY_PORT`` is an infrastructure misconfiguration the
    operator must see, so it is rejected loudly rather than silently falling back.
    """
    raw = os.environ.get(_PORT_ENV_VAR)
    if raw is not None and raw.strip() != "":
        try:
            return int(raw)
        except ValueError as exc:
            raise SystemExit(f"{_PORT_ENV_VAR}={raw!r} is not a valid port integer") from exc
    return cli_port if cli_port is not None else _DEFAULT_PORT


def _warn_public_bind(host: str) -> None:
    """Emit a LOUD warning when binding a non-loopback (publicly reachable) interface.

    Binding beyond loopback exposes the control plane to the network. The Wave-1
    bearer-token auth on mutations is necessary but NOT sufficient on its own — a
    network boundary (reverse proxy / firewall) must front the service. This is an
    integrity boundary, so the warning is loud and unmissable in the logs.
    """
    logger.warning(
        "Binding NON-LOOPBACK interface %r: the operator control plane is now "
        "network-reachable. Ensure bearer-token auth (FACTORY_OPERATOR_TOKEN) AND a "
        "network boundary (reverse proxy / firewall) are in place; read (GET) routes "
        "are open per the Wave-1 policy.",
        host,
    )


def _run_serve(args: argparse.Namespace) -> None:
    configure_logging()
    mock_mode = args.mock_mode or os.environ.get("FACTORY_MOCK") == "1"
    try:
        host = _resolve_bind_host(args.host)
    except NonLoopbackBindRejected as exc:
        # Spec §5.2: the rejected bind attempt is auditable. Record it on the operator
        # trail (the FactoryControlEvent enum has no bind type; the audit log is the
        # mutation trail) then re-raise so the CLI still refuses to bind + exits 6.
        append_operator_event(
            event="serve_bind_rejected", actor=_operator_username(), outcome="error",
            mock_mode=mock_mode, command="serve", args={"host": args.host},
            detail=str(exc),
        )
        raise
    port = _resolve_bind_port(args.port)

    if not _is_loopback(host):
        _warn_public_bind(host)

    if not mock_mode and "OPENROUTER_API_KEY" not in os.environ:
        logger.warning(
            "OPENROUTER_API_KEY not set; live council deliberation and "
            "agentic LLM calls will fail"
        )

    if mock_mode:
        os.environ["FACTORY_MOCK"] = "1"

    import uvicorn

    log_level = os.environ.get("FACTORY_LOG_LEVEL", "info").lower()
    logger.info("Starting operator HTTP server on %s:%d (mock_mode=%s)", host, port, mock_mode)
    uvicorn.run("factory.operator.http:app", host=host, port=port, log_level=log_level)


def _run_stop(args: argparse.Namespace) -> int:
    """`factory stop`: terminate any running factory + record a halt control event.

    Two real effects: (1) the ProcessRegistry SIGTERM-group→grace→SIGKILLs the
    tracked run subprocess (the same drain the HTTP shutdown does), turning a
    budget-spending run into a clean stop; (2) a ``pause`` FactoryControlEvent is
    appended so an in-flight cycle's between-gate poll (W4b) halts even before the
    signal lands. Idempotent: stopping an idle factory still records the event.
    """
    from factory.operator.live import runs_root
    from factory.operator.process_registry import get_registry

    mock_mode = _resolve_mock_mode(args)
    if not mock_mode:
        get_registry(runs_root()).terminate_all()
    response = write_control_event(
        action="pause", operator=_operator_username(), mock_mode=mock_mode
    )
    _emit(
        {"event": "factory_stop", "factory_state": response.factory_state,
         "event_id": response.event_id},
        output_format=args.output_format,
        text=f"factory stop: terminated run(s); state={response.factory_state}",
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_control(args: argparse.Namespace, action: Literal["pause", "resume"]) -> int:
    """Shared body for `factory pause` / `factory resume`: append the control event.

    Pause/resume are append-only FactoryControlEvents the state machine + the
    multi-cycle loop consume (real control, not a label): a ``pause`` halts the loop
    before the next cycle and the in-flight cycle at its next between-gate poll; a
    ``resume`` releases both. The operator does not transition gates itself.
    """
    mock_mode = _resolve_mock_mode(args)
    response = write_control_event(
        action=action, operator=_operator_username(), mock_mode=mock_mode
    )
    _emit(
        {"event": f"factory_{action}", "factory_state": response.factory_state,
         "event_id": response.event_id},
        output_format=args.output_format,
        text=f"factory {action}: state={response.factory_state} (event {response.event_id})",
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_pause(args: argparse.Namespace) -> int:
    """`factory pause`: append a pause FactoryControlEvent (halts the running factory)."""
    return _run_control(args, "pause")


def _run_resume(args: argparse.Namespace) -> int:
    """`factory resume`: append a resume FactoryControlEvent (releases a paused factory)."""
    return _run_control(args, "resume")


def _run_status(args: argparse.Namespace) -> int:
    """`factory status`: print the live factory snapshot (mock-mode → fixture snapshot).

    The §7 acceptance command (``factory --mock-mode status`` must work on a fresh
    checkout): projects Mission Control (factory state, active cycle, today's burn,
    real daily cap/headroom, recent verdicts) from the runs workspace, or the
    deterministic fixture in mock mode.
    """
    mock_mode = _resolve_mock_mode(args)
    snapshot = get_mock_mission_control() if mock_mode else get_live_mission_control()
    if args.output_format == "json":
        print(snapshot.model_dump_json())
    elif not args.quiet:
        print(
            f"factory status: {snapshot.factory_state} | "
            f"cycle={snapshot.current_cycle_id or '-'} | "
            f"today=${snapshot.today_cost_usd:.4f}/{snapshot.daily_cap_usd:.2f} | "
            f"active={len(snapshot.active_cycles)}"
        )
    return _EXIT_OK


def _run_inspect(args: argparse.Namespace) -> int:
    """`factory inspect <hypothesis-id>`: print a hypothesis's ledger entries (§5.4).

    Accepts the full id or the 7-char prefix the UI shows; an ambiguous prefix exits
    4 with the candidate list, an unknown id exits 4. Reads the EvidenceLedger only;
    invents no data shapes.
    """
    mock_mode = _resolve_mock_mode(args)
    entries = inspect_hypothesis(args.hypothesis_id, mock_mode=mock_mode)
    if args.output_format == "json":
        print(json.dumps([json.loads(e.model_dump_json()) for e in entries]))
    elif not args.quiet:
        for entry in entries:
            print(
                f"{entry.hypothesis_id}: {entry.terminal_state} "
                f"(result={entry.result.value}, entry={entry.provenance_hash[:12]})"
            )
    return _EXIT_OK


def _run_discover(args: argparse.Namespace) -> int:
    """`factory discover --seed "<topic>"`: launch a discovery-seeded research cycle.

    A discovery run IS a bounded cycle whose G0 dispatcher mines the spec-007
    literature graph around the seed; this enqueues exactly one such cycle via the
    same single-flight launcher ``factory start`` uses, so two concurrent discoveries
    cannot collide. In mock mode no subprocess is spawned.
    """
    from factory.operator.live import start_factory_run

    mock_mode = _resolve_mock_mode(args)
    response = start_factory_run(seed=args.seed, cycles=1, max_cycles=1, mock_mode=mock_mode)
    _emit(
        {"event": "factory_discover", "status": response.status,
         "cycle_id": response.cycle_id, "seed": response.seed},
        output_format=args.output_format,
        text=(
            f"factory discover: {response.status} "
            f"cycle={response.cycle_id} seed={response.seed!r}"
        ),
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_replay(args: argparse.Namespace) -> int:
    """`factory replay <cycle-id>`: re-render a past cycle's artifacts (Phase A: dry-run).

    Per spec §9 the Phase-A posture is re-render only (re-execute is Phase B), so this
    reads the cycle's on-disk artifacts/logs (verified on read) and prints the
    rendered detail. ``CycleNotFound`` (unknown/pruned cycle) exits 4.
    """
    mock_mode = _resolve_mock_mode(args)
    if mock_mode:
        detail = get_mock_cycle_detail(args.cycle_id)
    else:
        # The cycle-detail projection returns empty defaults for an absent cycle rather
        # than raising, so replay verifies the cycle exists on disk first and exits 4
        # (CycleNotFound) when it does not (unknown id or a pruned run dir, §6).
        from factory.operator.live import runs_root, safe_path_segment

        cycle_dir = runs_root() / safe_path_segment(args.cycle_id, kind="cycle_id")
        if not cycle_dir.is_dir():
            raise CycleNotFound(f"Cycle {args.cycle_id!r} not found.")
        detail = get_live_cycle_detail(args.cycle_id)
    if args.output_format == "json":
        print(detail.model_dump_json())
    elif not args.quiet:
        print(
            f"factory replay (dry-run): cycle={detail.cycle_id} status={detail.status} "
            f"hypothesis={detail.hypothesis_id} artifacts={len(detail.artifacts)}"
        )
    return _EXIT_OK


def _run_approve(args: argparse.Namespace) -> int:
    """`factory approve <run-report-hash>`: record a signed G6 human-gate approval.

    Durably appends an ``approve`` FactoryControlEvent the state machine's G6
    dispatcher consumes (the report hash is resolved to its owning cycle id so the
    gate matches it). The approver signature is mandatory (``--signature``, or
    derived from the operator identity) — an empty approval is rejected.
    """
    mock_mode = _resolve_mock_mode(args)
    operator = _operator_username()
    signature = args.signature or f"{operator} approved {args.run_report_hash[:12]}"
    response = record_g6_decision(
        decision="approve",
        report_hash=args.run_report_hash,
        operator=operator,
        reason=signature,
        mock_mode=mock_mode,
    )
    _emit(
        {"event": "g6_approve", "target_id": response.target_id,
         "event_id": response.event_id, "recorded": response.recorded},
        output_format=args.output_format,
        text=f"factory approve: recorded approval for report {response.target_id[:12]}",
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_reject(args: argparse.Namespace) -> int:
    """`factory reject <run-report-hash> --reason "<text>"`: record a G6 rejection.

    A non-empty reason is mandatory (spec §5.5); the rejection keeps the preprint
    internal-only. Durably appends a ``reject`` FactoryControlEvent the G6 dispatcher
    consumes (resolved to the owning cycle id).
    """
    mock_mode = _resolve_mock_mode(args)
    if args.reason is None or args.reason.strip() == "":
        raise ConfigurationInvalid("factory reject requires a non-empty --reason.")
    response = record_g6_decision(
        decision="reject",
        report_hash=args.run_report_hash,
        operator=_operator_username(),
        reason=args.reason.strip(),
        mock_mode=mock_mode,
    )
    _emit(
        {"event": "g6_reject", "target_id": response.target_id,
         "event_id": response.event_id, "recorded": response.recorded},
        output_format=args.output_format,
        text=f"factory reject: recorded rejection for report {response.target_id[:12]}",
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_package(args: argparse.Namespace) -> int:
    """`factory package <run-report-hash>` (alias `release`): stage the arXiv handoff.

    The G6 external-publication handoff (spec 011 §2 / SPEC §4 G6): packages an approved
    RunReport's bundle (report.tex + references.bib + figures/) into a content-named
    ``.tar.gz`` under ``<runs>/<cycle>/arxiv_staging/``. Refused with
    ``PackagingNotApproved`` unless the report's cycle carries a human ``approve``
    decision; makes NO network call — the arXiv upload is the human's out-of-band step.
    The runs root follows the mock/live boundary so a mock packaging reads the mock
    workspace where mock approvals + reports live.
    """
    from factory.operator.live import mutation_runs_dir
    from factory.operator.release import package_arxiv_submission

    root = mutation_runs_dir(mock_mode=_resolve_mock_mode(args))
    tarball = package_arxiv_submission(args.run_report_hash, runs_root=root, staging_root=root)
    _emit(
        {"event": "package_arxiv", "report_hash": args.run_report_hash,
         "tarball": str(tarball)},
        output_format=args.output_format,
        text=f"factory package: staged arXiv submission -> {tarball}",
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_catalog_onboard(args: argparse.Namespace) -> int:
    """`factory catalog onboard <manifest.yaml> [--approver ID]`: run real onboarding.

    Delegates to ``Catalog.onboard`` (spec 004): license audit → container build →
    smoke test → registry insert. Before activation the human approval is persisted as
    an auditable, content-addressed onboarding-decision record bound to the manifest's
    content hash (spec 004 §5.9: the approval is an audit record consulted to attribute
    the ``entry_onboarded`` event, NEVER an in-code branch on origin). The approver
    defaults to the operator identity. Mock mode uses the mock builder backend offline.
    """
    import yaml

    from factory.catalog import (
        SimulatorManifest,
        approve_onboarding,
        compute_manifest_hash,
        record_onboarding_decision,
    )
    from factory.catalog.api import Catalog
    from factory.operator.live import mutation_runs_dir

    mock_mode = _resolve_mock_mode(args)
    control_root = mutation_runs_dir(mock_mode=mock_mode) / "catalog"

    manifest_path = Path(args.manifest)
    manifest = SimulatorManifest.model_validate(
        yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    )
    approver = args.approver or _operator_username()
    record_onboarding_decision(
        approve_onboarding(
            compute_manifest_hash(manifest),
            manifest.simulator_id,
            approver,
            reason=args.approval_reason,
        ),
        control_root=control_root,
    )

    catalog = Catalog(
        registry_path=control_root / "registry.sqlite",
        manifest_root=control_root / "manifests",
        license_db_path=Path("factory/catalog/data"),
        mock_mode=mock_mode,
    )
    entry = catalog.onboard(manifest_path, control_root=control_root)
    _emit(
        {"event": "catalog_onboard", "simulator_id": entry.simulator_id,
         "image_sha": entry.image_sha, "approver": approver},
        output_format=args.output_format,
        text=(
            f"factory catalog onboard: {entry.simulator_id} "
            f"(image {entry.image_sha}, approver {approver})"
        ),
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_council_calibrate(args: argparse.Namespace) -> int:
    """`factory council calibrate`: run the 4-vendor disagreement probe set (§5.7).

    Drives the real ``Council.calibrate`` against the lineup, then writes the
    calibration report. The acceptance floor is disagreement-rate ≥ 0.40: a report
    below it sets ``flagged_sycophancy`` and exits non-zero with the redesign-trigger
    banner (vendor heterogeneity IS the sycophancy defense). Mock mode runs the probes
    deterministically offline.
    """
    import datetime as _dt

    from factory.council.cli import make_report_serializable
    from factory.council.deliberation import Council
    from factory.operator.live import _council_lineup_path, mutation_runs_dir

    mock_mode = _resolve_mock_mode(args)
    lineup_path = _council_lineup_path()
    from factory.council.cli import load_lineup

    runs_dir = mutation_runs_dir(mock_mode=mock_mode)
    council = Council(
        lineup=load_lineup(lineup_path),
        session_dir=runs_dir / "_calibration_sessions",
        mock_mode=mock_mode,
    )
    from factory.paths import config_file

    probes_path = config_file("council", "probes.yaml")
    report = council.calibrate(probe_set=probes_path)

    stamp = _dt.datetime.now(_dt.UTC).strftime("%Y%m%dT%H%M%S")
    out_dir = runs_dir / "_calibration" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps(make_report_serializable(report), indent=2), encoding="utf-8"
    )

    passed = not report.flagged_sycophancy
    _emit(
        {"event": "council_calibrate", "overall_disagreement_rate":
         report.overall_disagreement_rate, "flagged_sycophancy": report.flagged_sycophancy,
         "passed": passed, "report_dir": str(out_dir)},
        output_format=args.output_format,
        text=(
            f"factory council calibrate: disagreement={report.overall_disagreement_rate:.4f} "
            f"(floor 0.40) -> {'PASS' if passed else 'FAIL (redesign trigger)'}"
        ),
        quiet=args.quiet,
    )
    if not passed and not args.quiet:
        logger.warning(
            "Council calibration BELOW the 0.40 disagreement floor: lineup may be "
            "sycophantic. Review vendor heterogeneity before relying on verdicts."
        )
    return _EXIT_OK if passed else _EXIT_OTHER


def _run_budget_show(args: argparse.Namespace) -> int:
    """`factory budget show`: print the real budget caps + burn from the BudgetTracker.

    Reads the tracker's public snapshot (config + persisted ``set_cap`` mutations):
    aggregate / daily caps and burn, plus the default per-hypothesis cap. Never a
    fabricated literal.
    """
    snapshot = read_budget_snapshot()
    payload = {
        "event": "budget_show",
        "aggregate_cap_usd": round(snapshot.aggregate_cap_usd, 6),
        "aggregate_burn_usd": round(snapshot.aggregate_used_usd, 6),
        "daily_cap_usd": round(snapshot.daily_cap_usd, 6),
        "daily_burn_usd": round(snapshot.daily_used_usd, 6),
        "per_hypothesis_cap_usd": round(snapshot.per_hypothesis_cap_usd, 6),
    }
    _emit(
        payload,
        output_format=args.output_format,
        text=(
            f"budget: aggregate ${snapshot.aggregate_used_usd:.2f}/"
            f"${snapshot.aggregate_cap_usd:.2f} | daily ${snapshot.daily_used_usd:.2f}/"
            f"${snapshot.daily_cap_usd:.2f} | per-hyp cap ${snapshot.per_hypothesis_cap_usd:.2f}"
        ),
        quiet=args.quiet,
    )
    return _EXIT_OK


def _run_budget_set(args: argparse.Namespace) -> int:
    """`factory budget set --aggregate-usd [...]`: mutate caps via ``BudgetTracker.set_cap``.

    Each supplied flag (aggregate / per-hypothesis / daily) calls the real
    ``set_cap`` once (never bypassing the tracker, spec §13/§5.6) and the applied
    caps are recorded in one FactoryControlEvent for audit. At least one cap is
    required; none supplied exits 2. ``set_cap`` itself rejects an incoherent
    combination (a per-hypothesis cap above the aggregate, spec 013 §4.1) with
    ``BudgetConfigError``, which the dispatch seam maps to the same config exit code (2)
    via ``_exit_code_for`` — a loud, scriptable config failure, never a crash to 1.
    """
    if args.aggregate_usd is None and args.per_hypothesis_usd is None and args.daily_usd is None:
        raise ConfigurationInvalid(
            "factory budget set requires at least one of "
            "--aggregate-usd / --per-hypothesis-usd / --daily-usd."
        )
    mock_mode = _resolve_mock_mode(args)
    # The tracker is rooted at the configured runs/ workspace (and is a no-op persister
    # in mock mode), so a mock `budget set` is side-effect-isolated like every other
    # mock mutation while a live one persists to the same state the cycles use.
    tracker = operator_budget_tracker(mock_mode=mock_mode)
    tracker.set_cap(
        aggregate_usd=args.aggregate_usd,
        per_hypothesis_usd=args.per_hypothesis_usd,
        daily_usd=args.daily_usd,
    )
    applied = {
        "aggregate_usd": args.aggregate_usd,
        "per_hypothesis_usd": args.per_hypothesis_usd,
        "daily_usd": args.daily_usd,
    }
    _emit(
        {"event": "budget_set", "applied": applied},
        output_format=args.output_format,
        text="factory budget set: applied "
        + ", ".join(f"{k}={v}" for k, v in applied.items() if v is not None),
        quiet=args.quiet,
    )
    return _EXIT_OK


# Subcommands whose argv args (post-parse) carry no secret and are safe to record in
# the audit log verbatim; the audit writer additionally redacts any secret-named keys.
_AUDIT_ARG_KEYS: tuple[str, ...] = (
    "seed", "hypothesis_id", "cycle_id", "run_report_hash", "reason", "manifest",
    "aggregate_usd", "per_hypothesis_usd", "daily_usd", "cycles",
)


def _audit_args(args: argparse.Namespace) -> dict[str, object]:
    """Collect the recordable (non-secret) argv values for the operator audit log."""
    return {
        key: getattr(args, key)
        for key in _AUDIT_ARG_KEYS
        if getattr(args, key, None) is not None
    }


def _print_operator_error(command: str, exc: OperatorError | BudgetError, *, quiet: bool) -> None:
    if not quiet:
        print(f"factory {command}: {exc}", file=sys.stderr)


def _dispatch(args: argparse.Namespace) -> int:
    """Apply global flags, run the subcommand handler, and audit-log the outcome.

    The single mutation/command seam: every subcommand flows through here so the
    ``operator.jsonl`` audit trail (spec §5.1.7) records one ``event=command`` line
    per invocation — success or failure — and the failure is mapped to its exit code
    (§5.1/§6). Read-only ``serve``/``start`` keep their own streaming handlers.
    """
    handler = args.handler
    command = args.command
    mock_mode = _resolve_mock_mode(args)
    actor = _operator_username()
    try:
        with _scoped_global_flags(args):
            code: int = handler(args)
    except (OperatorError, BudgetError) as exc:
        append_operator_event(
            event="command", actor=actor, outcome="error", mock_mode=mock_mode,
            command=command, args=_audit_args(args), detail=f"{type(exc).__name__}: {exc}",
        )
        _print_operator_error(command, exc, quiet=getattr(args, "quiet", False))
        return _exit_code_for(exc)
    append_operator_event(
        event="command", actor=actor, outcome="ok", mock_mode=mock_mode,
        command=command, args=_audit_args(args),
    )
    return code


def _add_global_flags(parser: argparse.ArgumentParser, *, top_level: bool) -> None:
    """Attach the four global flags (spec §2) to a parser.

    ``--mock-mode``/``--quiet``/``--verbose``/``--config-dir`` apply to EVERY
    subcommand AND to the top-level parser, so the operator may place them either
    before OR after the subcommand (both documented). To make both positions work
    without the subparser's copy clobbering a value set on the top-level parser,
    the SUBPARSER copies default to ``argparse.SUPPRESS``: when the flag is absent
    from the subcommand, argparse leaves the namespace attribute untouched, so the
    top-level value survives. The top-level parser keeps real defaults so the
    attribute always exists.
    """
    bool_default: object = False if top_level else argparse.SUPPRESS
    str_default: object = None if top_level else argparse.SUPPRESS
    parser.add_argument(
        "--mock-mode", action="store_true", default=bool_default, help="Run in mock mode"
    )
    parser.add_argument(
        "--quiet", action="store_true", default=bool_default,
        help="Suppress informational stdout",
    )
    parser.add_argument(
        "--verbose", action="store_true", default=bool_default,
        help="DEBUG-level operator logs",
    )
    parser.add_argument(
        "--config-dir", default=str_default,
        help="Config root override (sets FACTORY_CONFIG_DIR for this invocation)",
    )


def _add_format_flag(parser: argparse.ArgumentParser) -> None:
    """Attach the ``--format text|json`` flag (text default) to a read/command parser."""
    parser.add_argument(
        "--format", choices=("text", "json"), default="text", dest="output_format",
        help="Output format",
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the full ``factory`` argparse surface: 15 subcommands + 4 global flags.

    The canonical CLI per spec §2: start / stop / pause / resume / status / inspect /
    discover / replay / approve / reject / catalog onboard / council calibrate /
    budget show / budget set / serve. Every subparser carries the four global flags;
    state-changing commands route through ``_dispatch`` (audit + exit codes), while
    the long-running ``start``/``serve`` keep their streaming handlers.
    """
    parser = argparse.ArgumentParser(description="Operator CLI")
    _add_global_flags(parser, top_level=True)
    subparsers = parser.add_subparsers(dest="command")

    # start (streaming, multi-cycle loop)
    start_parser = subparsers.add_parser("start", help="Start the factory control loop")
    _add_global_flags(start_parser, top_level=False)
    start_parser.add_argument("--seed", help="Live literature-discovery seed topic")
    start_parser.add_argument(
        "--cycle-id", default=None,
        help="Optional explicit id for the first cycle (shared launcher<->child)",
    )
    start_parser.add_argument("--daily-cap-usd", type=float, default=None,
                              help="Set the daily dollar cap before the run starts")
    start_parser.add_argument("--max-depth", type=int, default=2)
    start_parser.add_argument("--branch-factor", type=int, default=10)
    start_parser.add_argument("--max-nodes", type=int, default=500)
    start_parser.add_argument("--max-pages", type=int, default=5)
    start_parser.add_argument("--wall-clock-seconds", type=float, default=120.0)
    start_parser.add_argument("--promote-top-k", type=int, default=3)
    start_parser.add_argument("--multi-cycle", action="store_true", help="Run at least two cycles")
    start_parser.add_argument("--cycles", type=int, default=1, help="Bounded cycle count")
    _add_format_flag(start_parser)
    start_parser.set_defaults(handler=_run_start, streaming=True)

    # stop / pause / resume
    for name, handler, helptext in (
        ("stop", _run_stop, "Terminate the running factory and record a stop event"),
        ("pause", _run_pause, "Append a pause control event (halts the running factory)"),
        ("resume", _run_resume, "Append a resume control event (releases a paused factory)"),
    ):
        sub = subparsers.add_parser(name, help=helptext)
        _add_global_flags(sub, top_level=False)
        _add_format_flag(sub)
        sub.set_defaults(handler=handler)

    # status
    status_parser = subparsers.add_parser("status", help="Print the live factory snapshot")
    _add_global_flags(status_parser, top_level=False)
    _add_format_flag(status_parser)
    status_parser.set_defaults(handler=_run_status)

    # inspect <hypothesis-id>
    inspect_parser = subparsers.add_parser("inspect", help="Inspect a hypothesis's ledger entries")
    _add_global_flags(inspect_parser, top_level=False)
    inspect_parser.add_argument("hypothesis_id", help="Hypothesis id (full or 7-char prefix)")
    _add_format_flag(inspect_parser)
    inspect_parser.set_defaults(handler=_run_inspect)

    # discover --seed
    discover_parser = subparsers.add_parser("discover", help="Enqueue a discovery-seeded cycle")
    _add_global_flags(discover_parser, top_level=False)
    discover_parser.add_argument("--seed", required=True, help="Discovery seed topic")
    _add_format_flag(discover_parser)
    discover_parser.set_defaults(handler=_run_discover)

    # replay <cycle-id>
    replay_parser = subparsers.add_parser("replay", help="Re-render a past cycle's artifacts")
    _add_global_flags(replay_parser, top_level=False)
    replay_parser.add_argument("cycle_id", help="Cycle id to replay")
    replay_parser.add_argument("--dry-run", action="store_true", default=True,
                               help="Re-render only (Phase A default; re-execute is Phase B)")
    _add_format_flag(replay_parser)
    replay_parser.set_defaults(handler=_run_replay)

    # approve <run-report-hash>
    approve_parser = subparsers.add_parser("approve", help="Record a G6 human-gate approval")
    _add_global_flags(approve_parser, top_level=False)
    approve_parser.add_argument("run_report_hash", help="Content hash of the RunReport to approve")
    approve_parser.add_argument("--signature", default=None,
                                help="Approver signature (defaults to the operator identity)")
    _add_format_flag(approve_parser)
    approve_parser.set_defaults(handler=_run_approve)

    # reject <run-report-hash> --reason
    reject_parser = subparsers.add_parser("reject", help="Record a G6 human-gate rejection")
    _add_global_flags(reject_parser, top_level=False)
    reject_parser.add_argument("run_report_hash", help="Content hash of the RunReport to reject")
    reject_parser.add_argument("--reason", required=True, help="Rejection reason (mandatory)")
    _add_format_flag(reject_parser)
    reject_parser.set_defaults(handler=_run_reject)

    # package / release <run-report-hash> — G6 external-publication handoff
    for _pkg_name, _pkg_help in (
        ("package", "Stage an approved RunReport as an arXiv-ready tarball (G6 handoff)"),
        ("release", "Alias of 'package'"),
    ):
        pkg_parser = subparsers.add_parser(_pkg_name, help=_pkg_help)
        _add_global_flags(pkg_parser, top_level=False)
        pkg_parser.add_argument(
            "run_report_hash", help="Content hash of the approved RunReport to package"
        )
        _add_format_flag(pkg_parser)
        pkg_parser.set_defaults(handler=_run_package)

    # catalog onboard <manifest>
    catalog_parser = subparsers.add_parser("catalog", help="Catalog operations")
    catalog_sub = catalog_parser.add_subparsers(dest="catalog_command")
    onboard_parser = catalog_sub.add_parser("onboard", help="Onboard a simulator manifest")
    _add_global_flags(onboard_parser, top_level=False)
    onboard_parser.add_argument("manifest", help="Path to the simulator manifest YAML")
    onboard_parser.add_argument(
        "--approver",
        default=None,
        help="Human approver id (documented allowlist; defaults to the operator identity)",
    )
    onboard_parser.add_argument(
        "--approval-reason",
        default="approved",
        help="Reason recorded with the persisted onboarding approval",
    )
    _add_format_flag(onboard_parser)
    onboard_parser.set_defaults(handler=_run_catalog_onboard)

    # council calibrate
    council_parser = subparsers.add_parser("council", help="Council operations")
    council_sub = council_parser.add_subparsers(dest="council_command")
    calibrate_parser = council_sub.add_parser("calibrate", help="Run the calibration probe set")
    _add_global_flags(calibrate_parser, top_level=False)
    _add_format_flag(calibrate_parser)
    calibrate_parser.set_defaults(handler=_run_council_calibrate)

    # budget show / budget set
    budget_parser = subparsers.add_parser("budget", help="Budget operations")
    budget_sub = budget_parser.add_subparsers(dest="budget_command")
    show_parser = budget_sub.add_parser("show", help="Show real budget caps + burn")
    _add_global_flags(show_parser, top_level=False)
    _add_format_flag(show_parser)
    show_parser.set_defaults(handler=_run_budget_show)
    set_parser = budget_sub.add_parser("set", help="Mutate budget caps via BudgetTracker.set_cap")
    _add_global_flags(set_parser, top_level=False)
    set_parser.add_argument("--aggregate-usd", type=float, default=None, dest="aggregate_usd")
    set_parser.add_argument("--per-hypothesis-usd", type=float, default=None,
                            dest="per_hypothesis_usd")
    set_parser.add_argument("--daily-usd", type=float, default=None, dest="daily_usd")
    _add_format_flag(set_parser)
    set_parser.set_defaults(handler=_run_budget_set)

    # serve (long-running HTTP server)
    serve_parser = subparsers.add_parser("serve", help="Start the FastAPI HTTP server")
    _add_global_flags(serve_parser, top_level=False)
    serve_parser.add_argument(
        "--host", default=None,
        help=f"Host to bind to (overridden by ${_HOST_ENV_VAR}; default {_DEFAULT_HOST})",
    )
    serve_parser.add_argument(
        "--port", type=int, default=None,
        help=f"Port to bind to (overridden by ${_PORT_ENV_VAR}; default {_DEFAULT_PORT})",
    )
    serve_parser.set_defaults(handler=_run_serve, streaming=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for the operator module; returns the process exit code.

    Parses the full ``factory`` surface, then dispatches: the long-running
    ``start``/``serve`` handlers run directly (they stream / block), while every
    state-changing command routes through ``_dispatch`` for the audit log + the
    failure→exit-code mapping (spec §5.1). With no subcommand it prints usage.
    """
    configure_logging()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    logger.info("main() called with args=%s", raw_args)
    parser = _build_parser()
    args = parser.parse_args(raw_args)

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return _EXIT_OK

    # `catalog`/`council`/`budget` with no sub-subcommand have no handler set.
    if getattr(args, "command", None) in ("catalog", "council", "budget") and (
        getattr(args, "catalog_command", None) is None
        and getattr(args, "council_command", None) is None
        and getattr(args, "budget_command", None) is None
    ):
        parser.parse_args([args.command, "--help"])
        return _EXIT_OK

    if getattr(args, "streaming", False):
        # start/serve own their lifecycle (streaming cycle events / blocking on the
        # socket), but documented operator failures still return the spec's stable
        # exit codes. The handler owns any streaming-specific audit record, such as
        # a rejected bind attempt.
        try:
            with _scoped_global_flags(args):
                handler(args)
        except (OperatorError, BudgetError) as exc:
            _print_operator_error(args.command, exc, quiet=getattr(args, "quiet", False))
            return _exit_code_for(exc)
        return _EXIT_OK

    return _dispatch(args)


if __name__ == "__main__":
    sys.exit(main())
