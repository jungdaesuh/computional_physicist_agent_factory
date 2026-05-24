"""Cross-module invariant: every relitigation check_fn the state machine stamps onto
a terminal EvidenceLedgerEntry must resolve in the ledger's audited trigger registry.

If they drift, a *parked* entry re-entering G0 calls ``Ledger.evaluate_triggers`` →
``UnknownTriggerCheck`` (the registry rejects code-from-data loudly), crashing the
re-litigation path. This test pins the two sides together so the drift W2-D hit
(bare ``catalog_supports_hypothesis`` vs dotted registry keys) cannot reappear.
"""

from __future__ import annotations

from factory.ledger.queries import _TRIGGER_CHECKS
from factory.state_machine.api import _TERMINAL_RELITIGATION


def test_every_emitted_relitigation_check_fn_is_registered() -> None:
    """Each check_fn in the terminal→relitigation table is a key in the ledger registry."""
    emitted = {check_fn for (_condition, check_fn) in _TERMINAL_RELITIGATION.values()}
    missing = emitted - set(_TRIGGER_CHECKS)
    assert not missing, (
        "state-machine relitigation check_fn(s) absent from the ledger registry "
        f"(parked re-entry would raise UnknownTriggerCheck): {sorted(missing)}"
    )
