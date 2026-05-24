"""Route-table validation: a cycle in the routes is refused at load (spec 003 §5.3, §7 #5).

The route table MUST be a DAG — loops are forbidden so a cycle can never spin
forever through the gates. ``validate_routes`` is the startup guard (the
``validate-routes`` CLI subcommand calls it); ``load_routes`` runs it as part of
loading ``gate_routes.yaml``. This proves:
  - the shipped ``gate_routes.yaml`` is a valid DAG (the factory can start);
  - injecting a back-edge into the table raises ``RouteCycleDetected``;
  - loading a YAML that contains a cycle raises ``RouteCycleDetected`` (the
    on-disk path the CLI guard protects);
  - an unrecognized route target raises ``GateRouteUndefined`` (routes are never
    silently defaulted).

Each behavior is its own test (DAMP). The cycle tests prove the guard fires where
the un-guarded loader would have happily produced a cyclic table.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.state_machine.api import (
    Gate,
    GateOutcome,
    GateRouteUndefined,
    RouteCycleDetected,
    RouteTable,
    load_routes,
    validate_routes,
)


def test_shipped_route_table_is_a_valid_dag() -> None:
    """The committed config/state_machine/gate_routes.yaml loads and validates clean —
    i.e. the factory can start (load_routes runs the DAG check internally)."""
    table = load_routes()
    # No raise from the internal validation; and re-validating is idempotent.
    validate_routes(table)
    assert Gate.G0_DOMAIN in table


def test_injected_back_edge_raises_route_cycle_detected() -> None:
    """A back edge to an ancestor gate (G4 fail -> G2) makes the table cyclic;
    validate_routes refuses it (where it accepted the original acyclic table)."""
    acyclic = load_routes()
    validate_routes(acyclic)  # the unmodified table is fine

    cyclic: RouteTable = {gate: dict(outcomes) for gate, outcomes in acyclic.items()}
    # G2 -> G2.5 -> G3 -> G4 -> (here) G2 closes a loop.
    cyclic[Gate.G4_VALIDATION][GateOutcome.FAIL] = Gate.G2_WORTHINESS

    with pytest.raises(RouteCycleDetected):
        validate_routes(cyclic)


def test_self_loop_raises_route_cycle_detected() -> None:
    """The tightest cycle — a gate routing back to itself — is detected."""
    table = load_routes()
    table[Gate.G3_SURROGATE][GateOutcome.PASS] = Gate.G3_SURROGATE
    with pytest.raises(RouteCycleDetected):
        validate_routes(table)


def test_loading_a_yaml_with_a_cycle_raises_route_cycle_detected(tmp_path: Path) -> None:
    """load_routes runs the DAG guard on the parsed file, so a cyclic YAML on disk is
    rejected at load time (the path the validate-routes CLI guard protects)."""
    cyclic_yaml = tmp_path / "cyclic_routes.yaml"
    cyclic_yaml.write_text(
        # G0 -> G1 -> G0 is a two-node cycle.
        "G0:\n  pass: G1\n  fail: terminate_discarded\n"
        "G1:\n  pass: G0\n  fail: terminate_discarded\n",
        encoding="utf-8",
    )
    with pytest.raises(RouteCycleDetected):
        load_routes(cyclic_yaml)


def test_unknown_route_target_raises_gate_route_undefined(tmp_path: Path) -> None:
    """A target that is neither a Gate nor a TerminalState is rejected loudly —
    routes are never silently defaulted (spec §5.3)."""
    bad_yaml = tmp_path / "bad_target_routes.yaml"
    bad_yaml.write_text(
        "G0:\n  pass: G99_NOT_A_GATE\n  fail: terminate_discarded\n",
        encoding="utf-8",
    )
    with pytest.raises(GateRouteUndefined):
        load_routes(bad_yaml)
