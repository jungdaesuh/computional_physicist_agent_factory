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
import sys
from collections.abc import Sequence

from factory.artifacts import CycleId, EvidenceLedgerEntry
from factory.logging_setup import configure_logging
from factory.operator.api import NonLoopbackBindRejected
from factory.operator.live import (
    DiscoveryBounds,
    build_c5_scheduler,
    new_cycle_id,
    run_live_cycle,
    run_mock_cycle,
)

logger = logging.getLogger("factory.operator.cli")

# Infrastructure config: the container/host deployment supplies the bind address
# and port via env (a single-host deploy maps the container port, which requires
# binding the container interface). Defaults stay loopback so a bare `factory
# serve` is safe by default.
_HOST_ENV_VAR = "FACTORY_HOST"
_PORT_ENV_VAR = "FACTORY_PORT"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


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


def _start_mock(cycles: int, *, multi_cycle: bool, output_format: str) -> None:
    """Run N bounded cycles through the StateMachine in mock mode (no network/LLM).

    Each cycle is driven by ``run_mock_cycle`` (StateMachine(..., mock_mode=True)),
    writing the real on-disk layout into the isolated mock workspace. The C5
    scheduler is ticked between cycles (a no-op in mock mode — no council runner is
    wired, mirroring the StateMachine seam).
    """
    cycle_count = _bounded_cycle_count(cycles, multi_cycle)
    scheduler = build_c5_scheduler(mock_mode=True)
    if output_format == "json":
        print(json.dumps({"event": "factory_start", "mode": "mock", "cycles": cycle_count}))
    else:
        print(f"factory start: mock mode, cycles={cycle_count}")

    for _ in range(cycle_count):
        cycle_id = new_cycle_id("mock-cycle")
        entry = run_mock_cycle(cycle_id)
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
    """
    seed_query = _live_seed(seed)
    cycle_count = _bounded_cycle_count(cycles, multi_cycle)
    scheduler = build_c5_scheduler(mock_mode=False)
    if output_format == "json":
        print(json.dumps({"event": "factory_start", "mode": "live", "cycles": cycle_count}))
    else:
        print(f"factory start: live mode, cycles={cycle_count}")

    for index in range(cycle_count):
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
    host = _resolve_bind_host(args.host)
    port = _resolve_bind_port(args.port)
    mock_mode = args.mock_mode or os.environ.get("FACTORY_MOCK") == "1"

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


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point for the operator module."""
    configure_logging()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    logger.info("main() called with args=%s", raw_args)
    parser = argparse.ArgumentParser(description="Operator CLI")
    parser.add_argument("--mock-mode", action="store_true", help="Run in mock mode")
    subparsers = parser.add_subparsers(dest="command")

    start_parser = subparsers.add_parser("start", help="Start the factory control loop")
    start_parser.add_argument("--mock-mode", action="store_true", help="Run in mock mode")
    start_parser.add_argument("--seed", help="Live literature-discovery seed topic")
    start_parser.add_argument(
        "--cycle-id",
        default=None,
        help="Optional explicit id for the first cycle (shared launcher<->child)",
    )
    start_parser.add_argument("--max-depth", type=int, default=2)
    start_parser.add_argument("--branch-factor", type=int, default=10)
    start_parser.add_argument("--max-nodes", type=int, default=500)
    start_parser.add_argument("--max-pages", type=int, default=5)
    start_parser.add_argument("--wall-clock-seconds", type=float, default=120.0)
    start_parser.add_argument("--promote-top-k", type=int, default=3)
    start_parser.add_argument("--multi-cycle", action="store_true", help="Run at least two cycles")
    start_parser.add_argument("--cycles", type=int, default=1, help="Bounded cycle count")
    start_parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        dest="output_format",
        help="Output format",
    )
    start_parser.set_defaults(handler=_run_start)

    serve_parser = subparsers.add_parser("serve", help="Start the FastAPI HTTP server")
    serve_parser.add_argument(
        "--host",
        default=None,
        help=f"Host to bind to (overridden by ${_HOST_ENV_VAR}; default {_DEFAULT_HOST})",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Port to bind to (overridden by ${_PORT_ENV_VAR}; default {_DEFAULT_PORT})",
    )
    serve_parser.set_defaults(handler=_run_serve)

    args = parser.parse_args(raw_args)

    handler = getattr(args, "handler", None)
    if handler is not None:
        handler(args)
        return

    if args.mock_mode:
        logger.info("Running operator in mock mode (no subcommand given).")
    else:
        logger.info("Running operator in live mode (no subcommand given).")


if __name__ == "__main__":
    main()
