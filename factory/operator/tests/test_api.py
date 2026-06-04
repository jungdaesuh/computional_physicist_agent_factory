"""Unit tests for Phase B operator surfaces."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.artifacts import CycleId, EvidenceLedgerEntry
from factory.operator.api import (
    SecretRef,
    SecretResolver,
    create_g6_approval_event,
    create_g6_rejection_event,
)
from factory.operator.cli import main
from factory.operator.errors import OperatorError
from factory.state_machine.api import C5CadenceResult


class MockKeyring:
    def get_password(self, service_name: str, username: str) -> str | None:
        if service_name == "factory" and username == "operator":
            return "keyring-secret"
        return None


def test_secret_resolver_prefers_env_and_supports_keyring() -> None:
    env_resolver = SecretResolver(env={"FACTORY_TOKEN": "env-secret"})
    env_secret = env_resolver.resolve(SecretRef(name="token", env_var="FACTORY_TOKEN"))
    assert env_secret.value == "env-secret"
    assert env_secret.source == "env:FACTORY_TOKEN"

    keyring_resolver = SecretResolver(env={}, keyring_backend=MockKeyring())
    keyring_secret = keyring_resolver.resolve(
        SecretRef(
            name="token",
            keyring_service="factory",
            keyring_username="operator",
        )
    )
    assert keyring_secret.value == "keyring-secret"
    assert keyring_secret.source == "keyring"


def test_g6_approval_requires_signature_and_rejection_requires_reason() -> None:
    approval = create_g6_approval_event(
        target_id="report-1",
        operator="ada",
        approval_signature="ada@example.com sha256:abc",
    )
    assert approval.event_type == "g6_approve"
    assert approval.approval_signature == "ada@example.com sha256:abc"
    assert approval.reject_reason is None

    rejection = create_g6_rejection_event(
        target_id="report-1",
        operator="ada",
        reject_reason="missing validation appendix",
    )
    assert rejection.event_type == "g6_reject"
    assert rejection.reject_reason == "missing validation appendix"
    assert rejection.approval_signature is None

    with pytest.raises(OperatorError, match="approval signature"):
        create_g6_approval_event(target_id="report-1", operator="ada", approval_signature=" ")

    with pytest.raises(OperatorError, match="requires a reason"):
        create_g6_rejection_event(target_id="report-1", operator="ada", reject_reason="")


def test_factory_start_mock_multi_cycle_cli(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`start --mock-mode --multi-cycle` drives two StateMachine mock cycles to a
    terminal entry each, writing the real on-disk layout into the isolated mock
    workspace (never the real runs/ tree)."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path))
    main(("start", "--mock-mode", "--multi-cycle", "--format", "json"))

    lines = capsys.readouterr().out.splitlines()
    records = [json.loads(line) for line in lines]

    assert records[0] == {"event": "factory_start", "mode": "mock", "cycles": 2}
    complete = [r for r in records if r["event"] == "cycle_complete"]
    assert len(complete) == 2
    # Observable terminal outcome (not a synthetic gate list): the default mock
    # scenario publishes externally -> a PASSED EvidenceResult.
    for rec in complete:
        assert rec["result"] == "passed"
        assert rec["terminal_state"] == "terminate_published_external"
        assert rec["hypothesis_id"].startswith("hyp-")
        assert len(rec["entry_hash"]) == 64
    # Unique cycle ids (no colliding mock-cycle-1/2).
    assert complete[0]["cycle_id"] != complete[1]["cycle_id"]
    # Durable mock ledgers must not make the bounded loop self-dedup repeated default seeds.
    assert complete[0]["hypothesis_id"] != complete[1]["hypothesis_id"]
    assert records[-1] == {"event": "factory_stop", "reason": "cycle_bound_reached"}

    # The mock cycles wrote their artifacts under the isolated mock workspace, and
    # nothing leaked into the real runs/ root.
    mock_root = tmp_path / "_mock"
    manifests = list(mock_root.glob("*/MANIFEST.json"))
    assert len(manifests) == 2
    assert not list(tmp_path.glob("mock-cycle-*"))


def test_factory_start_live_requires_seed() -> None:
    with pytest.raises(SystemExit, match="requires --seed"):
        main(("start",))


def test_factory_start_live_runs_cycles_cli(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`start --seed ...` drives one live cycle via run_live_cycle and prints its
    terminal EvidenceLedgerEntry. The live driver is stubbed at the StateMachine seam
    so the test makes NO network/LLM call; the discovery bounds are threaded through."""
    # Hermetic workspace: the multi-cycle loop honors persisted pause events between
    # cycles, so the test must run against a clean runs/ (not the developer's, which
    # may hold a pause event) for the (stubbed) cycle to actually execute.
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    import factory.operator.cli as operator_cli
    from factory.operator.live import DiscoveryBounds

    seen: list[tuple[str, str, DiscoveryBounds]] = []

    def fake_run_live_cycle(
        seed_query: str, cycle_id: CycleId, *, discovery: DiscoveryBounds
    ) -> EvidenceLedgerEntry:
        seen.append((seed_query, str(cycle_id), discovery))
        return _terminal_entry()

    def fake_build_c5_scheduler(*, mock_mode: bool) -> _NoopScheduler:  # noqa: ARG001
        return _NoopScheduler()

    monkeypatch.setattr(operator_cli, "run_live_cycle", fake_run_live_cycle)
    # C5 tick must not call a live council in the test; stub the scheduler builder.
    monkeypatch.setattr(operator_cli, "build_c5_scheduler", fake_build_c5_scheduler)

    main(
        (
            "start",
            "--seed",
            "stellarator coil",
            "--cycle-id",
            "live-cycle-under-test",
            "--format",
            "json",
            "--max-depth",
            "1",
            "--branch-factor",
            "2",
            "--max-nodes",
            "20",
            "--max-pages",
            "1",
            "--wall-clock-seconds",
            "30",
            "--promote-top-k",
            "1",
        )
    )

    lines = capsys.readouterr().out.splitlines()
    records = [json.loads(line) for line in lines]
    assert len(seen) == 1
    seed_query, cycle_id, discovery = seen[0]
    assert seed_query == "stellarator coil"
    assert cycle_id == "live-cycle-under-test"  # launcher id seeds the first cycle
    assert discovery.max_depth == 1
    assert discovery.branch_factor == 2
    assert discovery.max_nodes == 20
    assert discovery.max_pages == 1
    assert discovery.wall_clock_seconds == 30.0
    assert discovery.promote_top_k == 1

    assert records[0] == {"event": "factory_start", "mode": "live", "cycles": 1}
    assert records[1]["event"] == "cycle_complete"
    assert records[1]["cycle_id"] == "live-cycle-under-test"
    assert records[1]["result"] == "passed"
    assert records[-1] == {"event": "factory_stop", "reason": "cycle_bound_reached"}


class _NoopScheduler:
    """A C5Scheduler stand-in whose tick is a no-op (keeps the CLI test offline).

    ``tick`` is annotated with the real ``C5CadenceResult | None`` return type the
    operator now wires (it returns None; the CLI discards the value — persistence is
    in-scheduler), so the stub matches the scheduler contract rather than ``object``.
    """

    def tick(self) -> C5CadenceResult | None:
        return None


def _terminal_entry() -> EvidenceLedgerEntry:
    """A minimal PASSED EvidenceLedgerEntry for stubbing the live cycle driver."""
    from datetime import UTC, datetime

    from factory.artifacts import (
        EvidenceResult,
        HypothesisId,
        ProvenanceBlock,
        UncertaintyBlock,
    )

    entry = EvidenceLedgerEntry(
        artifact_type="EvidenceLedgerEntry",
        created_at=datetime.now(UTC),
        provenance_hash="0" * 64,
        parent_hashes=(),
        hypothesis_id=HypothesisId("hyp-test"),
        result=EvidenceResult.PASSED,
        terminal_state="terminate_published_external",
        provenance=ProvenanceBlock(
            code_hash="0" * 64,
            env_hash="0" * 64,
            input_hash="0" * 64,
            seed=None,
            simulator_id=None,
            simulator_version=None,
            container_sha=None,
        ),
        uncertainty=UncertaintyBlock(
            metric_name="terminal",
            point_estimate=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
            ci_method="t_interval",
            n_seeds=0,
        ),
        relitigate_if=(),
        council_verdict_hashes=(),
        run_report_hash=None,
    )
    return entry.model_copy(update={"provenance_hash": entry.compute_hash()})
