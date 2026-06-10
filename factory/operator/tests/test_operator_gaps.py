"""Tests for the spec-015 operator gap fixes (W-OPERATOR rebuild).

Covers the production-readiness gaps closed in this wave:

* the live G2.5 genver client is a REAL injected DecisionClient (no None crash);
* pause HALTS the multi-cycle loop and resume CONTINUES it (real control, not a label);
* Mission Control + Settings surface REAL BudgetTracker caps (no hardcoded literals);
* the new CLI subcommands run against the real backends in mock mode;
* every command appends a structured ``operator.jsonl`` audit line.

All assertions are on observable behavior (return values / on-disk state / the
injected collaborator), not on mock interactions.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from factory.artifacts import CycleId
from factory.budget import BudgetTracker
from factory.catalog import Catalog
from factory.ledger import Ledger
from factory.llm_client import OpenRouterClient, RateLimitedDecisionClient
from factory.operator import live
from factory.operator.cli import _apply_global_flags, _build_parser, main
from factory.paths import config_dir
from factory.state_machine.api import gap_hypothesis_fingerprint, load_gate_config
from factory.state_machine.strategy_feedback import CycleStrategyFeedback
from factory.state_machine.types import Gate, GateContext
from factory.writer import Writer


@pytest.fixture(autouse=True)
def _clean_config_cache() -> object:
    """Clear the process-wide ``config_dir`` lru_cache around every test in this module.

    ``factory.paths.config_dir`` is ``@lru_cache``'d (the chosen config root is fixed
    for the process in production). Tests here override ``FACTORY_CONFIG_DIR`` to point
    at a temp tree, so the cache is cleared before each test (so the override is read)
    and after (so a temp dir never leaks into a later test).
    """
    config_dir.cache_clear()
    yield
    config_dir.cache_clear()


def _use_config_dir(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point config resolution at ``path`` for one test (cache cleared by the fixture)."""
    monkeypatch.setenv("FACTORY_CONFIG_DIR", str(path))
    config_dir.cache_clear()

# --------------------------------------------------------------------------
# P0-1 — the live gate deps inject a REAL genver DecisionClient (no None crash)
# --------------------------------------------------------------------------


def test_live_gate_deps_inject_a_real_genver_client() -> None:
    """``_live_gate_deps`` wires a real DecisionClient into genver (unblocks G2.5).

    The W3-genver crash was ``genver_client=None`` with ``genver_mock_mode=False`` (genver
    raises rather than going live). The deps must now carry a real DecisionClient so the
    live G2.5 harness build drives the real LLM.
    """
    client = RateLimitedDecisionClient(OpenRouterClient())
    deps = live._live_gate_deps(
        lineup_path=live._council_lineup_path(),
        budget_tracker=BudgetTracker(mock_mode=True),
        discovery=live.DiscoveryBounds(),
        decision_client=client,
    )
    assert deps.genver_client is not None
    # The injected client is the real rate-limited OpenRouter client (a DecisionClient),
    # NOT None — so genver's G2.5 harness build drives a live LLM instead of crashing.
    assert isinstance(deps.genver_client, RateLimitedDecisionClient)
    assert deps.genver_mock_mode is False


# --------------------------------------------------------------------------
# W4b — _live_gate_deps wires the FULL live collaborator set (real modules E2E)
# --------------------------------------------------------------------------


def _g5_gate_context(run_dir: Path) -> GateContext:
    """A minimal real GateContext for invoking the live writer_factory (G5).

    Carries the REAL per-cycle Ledger + DomainScope + Budget + loaded G5 GateConfig so
    the writer_factory builds its Writer exactly as the live G5 dispatcher would; only
    the gate inputs are empty (the factory reads ``run_dir`` + ``ledger``, not inputs).
    """
    gap = live._seed_gap_candidate("writer factory probe")
    return GateContext(
        gate=Gate.G5_INTERPRETATION_AND_REVIEW,
        cycle_id=CycleId("cycle-writer-probe"),
        inputs={},
        metadata={},
        config=load_gate_config(Gate.G5_INTERPRETATION_AND_REVIEW),
        run_dir=run_dir,
        ledger=Ledger(mock_mode=True),
        domain_scope=live._cycle_domain_scope(),
        budget=live._cycle_budget(gap_hypothesis_fingerprint(gap)),
        mock_mode=False,
    )


def test_live_gate_deps_wire_catalog_writer_and_decision_client(tmp_path: Path) -> None:
    """``_live_gate_deps`` (live) populates catalog_factory / writer_factory / decision_client.

    The W4b defect was a live operator cycle running G4 with the MOCK portfolio (no
    catalog_factory), G5 with the OFFLINE fixture writer (no writer_factory), and the
    G0 GapJudge with no decision_client. This asserts all three are now the REAL types:
    catalog_factory builds a real ``Catalog``, writer_factory builds a real STRICT
    (non-degraded) ``Writer`` grounded on the cycle's PaperStore, and decision_client is
    the same shared live ``RateLimitedDecisionClient`` threaded into genver too.
    """
    monkeypatch_runs = tmp_path / "runs"
    monkeypatch_runs.mkdir()
    client = RateLimitedDecisionClient(OpenRouterClient())
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(monkeypatch_runs)}):
        deps = live._live_gate_deps(
            lineup_path=live._council_lineup_path(),
            budget_tracker=BudgetTracker(mock_mode=True),
            discovery=live.DiscoveryBounds(),
            decision_client=client,
        )

        # decision_client is the shared live client, and genver shares the SAME instance.
        assert deps.decision_client is client
        assert deps.genver_client is client

        # catalog_factory builds a real Catalog over the live registry (not None).
        assert deps.catalog_factory is not None
        catalog = deps.catalog_factory()
        assert isinstance(catalog, Catalog)
        assert catalog.mock_mode is False

        # writer_factory builds a real, STRICT (non-fixture) Writer for a live G5.
        assert deps.writer_factory is not None
        writer = deps.writer_factory(_g5_gate_context(monkeypatch_runs / "cycle-writer-probe"))
        assert isinstance(writer, Writer)
        # The live writer stays strict: allow_empty_related_work is False, so an empty
        # PaperStore raises PaperStoreEmpty LOUD — the opposite of the offline fixture
        # writer (_fixture_writer) the dispatcher falls back to only when None is wired.
        assert writer.config.allow_empty_related_work is False


def test_build_strategy_feedback_is_a_real_cycle_strategy_feedback(tmp_path: Path) -> None:
    """``_build_strategy_feedback`` (live) yields a real spec-016 CycleStrategyFeedback.

    The W4b defect ran a live cycle with NO strategy attribution. ``run_live_cycle`` now
    builds a real ``CycleStrategyFeedback`` over a real StrategyArchive + the ledger
    surprise sink and injects it into the StateMachine, so cycle surprise/reward fires.
    """
    with patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path / "runs")}):
        ledger = Ledger(mock_mode=True)
        feedback = live._build_strategy_feedback(
            ledger, BudgetTracker(mock_mode=True), CycleId("cycle-strategy-probe")
        )
        assert isinstance(feedback, CycleStrategyFeedback)


def test_mock_cycle_never_constructs_a_live_openrouter_client(tmp_path: Path) -> None:
    """FACTORY_MOCK isolation: the mock cycle path constructs NO live OpenRouterClient.

    Patches ``OpenRouterClient`` in the live module to explode if instantiated, then
    drives a full ``run_mock_cycle``. The mock path uses ``StateMachine(mock_mode=True)``
    with scripted dispatchers, the offline fixture writer, and no strategy feedback — so
    a live client (genver/council/writer/GuideLLM) is NEVER built in mock mode. A clean
    terminal entry proves the offline path ran end-to-end without a live client.
    """

    def _explode(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("OpenRouterClient must NOT be constructed in mock mode")

    with (
        patch.dict(os.environ, {"FACTORY_RUNS_DIR": str(tmp_path / "runs")}),
        patch.object(live, "OpenRouterClient", _explode),
    ):
        entry = live.run_mock_cycle(CycleId("mock-cycle-no-live-client"))
        # The offline mock cycle reached a real terminal with no live client built.
        assert entry.terminal_state == "terminate_published_external"


# --------------------------------------------------------------------------
# P0-2 — real budget caps from the BudgetTracker (no fabricated literals)
# --------------------------------------------------------------------------


def test_budget_snapshot_reads_real_caps_from_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read_budget_snapshot`` projects the real config caps, not the old literals.

    Writes a budget config with non-default caps and asserts the snapshot reflects THEM
    (so Mission Control / Settings render a real denominator). The old code hardcoded
    aggregate=500 / daily=100 / per-hyp=100 regardless of config.
    """
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "budget.yaml").write_text(
        "program:\n  aggregate_dollar_cap: 321.0\n"
        "day:\n  dollars: 42.0\n  tokens: 7000000\n  wall_clock_seconds: 86400\n"
        "default_hypothesis:\n  dollars: 17.0\n  tokens: 2000000\n"
        "  wall_clock_seconds: 7200\n  iterations: 10\n",
        encoding="utf-8",
    )
    _use_config_dir(cfg_dir, monkeypatch)
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))

    snapshot = live.read_budget_snapshot()
    assert snapshot.aggregate_cap_usd == pytest.approx(321.0)
    assert snapshot.daily_cap_usd == pytest.approx(42.0)
    assert snapshot.per_hypothesis_cap_usd == pytest.approx(17.0)
    # No spend recorded yet -> burn is zero against the real caps.
    assert snapshot.aggregate_used_usd == pytest.approx(0.0)
    assert snapshot.daily_used_usd == pytest.approx(0.0)


def test_mission_control_daily_cap_is_real_not_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mission Control's ``daily_cap_usd`` comes from the BudgetTracker, not 100.0."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "budget.yaml").write_text(
        "day:\n  dollars: 73.5\n  tokens: 1000000\n  wall_clock_seconds: 86400\n",
        encoding="utf-8",
    )
    _use_config_dir(cfg_dir, monkeypatch)
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    mc = live.get_live_mission_control()
    assert mc.daily_cap_usd == pytest.approx(73.5)


def test_settings_rate_limits_are_real_not_fabricated_tpm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings rate limits report the real limiter RPM + day token headroom (no fake TPM)."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)
    monkeypatch.setenv("COUNCIL_OPENROUTER_RPS", "5")

    settings = live.get_live_settings()
    # 5 rps * 60 = 300 rpm from the real limiter SSOT (not the old literal 200).
    assert settings.rate_limits["requests_per_minute"] == pytest.approx(300.0)
    # The fabricated tokens_per_minute key is gone; the real day-token headroom is present.
    assert "tokens_per_minute" not in settings.rate_limits
    assert "daily_token_headroom" in settings.rate_limits


# --------------------------------------------------------------------------
# P1-3 — real per-gate durations from telemetry (no derived 30.0s)
# --------------------------------------------------------------------------


def test_gate_durations_are_measured_from_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate pipeline durations are the real gate_enter->gate_exit deltas, never 30.0s."""
    runs_dir = tmp_path / "runs"
    cycle_dir = runs_dir / "cycle-dur"
    cycle_dir.mkdir(parents=True)
    (cycle_dir / "cycle.jsonl").write_text(
        json.dumps({"ts": "2026-05-29T10:00:00Z", "event": "factory.state_machine.gate_enter",
                    "payload": {"gate": "G0"}}) + "\n"
        + json.dumps({"ts": "2026-05-29T10:00:07Z", "event": "factory.state_machine.gate_exit",
                      "payload": {"gate": "G0", "outcome": "pass"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    pipeline = live.get_live_gate_pipeline("cycle-dur")
    g0 = next(g for g in pipeline.gates if g["name"].startswith("G0"))
    assert g0["status"] == "passed"
    # Real 7-second delta, not the old fabricated 30.0.
    assert g0["duration"] == pytest.approx(7.0)
    assert g0["duration"] != 30.0


# --------------------------------------------------------------------------
# P0-1 (loop) — pause HALTS the multi-cycle loop; resume CONTINUES it
# --------------------------------------------------------------------------


def test_factory_is_paused_reads_latest_pause_resume_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``factory_is_paused`` tracks the latest pause/resume; approve/reject do not flip it."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert live.factory_is_paused(mock_mode=True) is False

    live.write_control_event(action="pause", operator="op", mock_mode=True)
    assert live.factory_is_paused(mock_mode=True) is True

    # A G6 decision after a pause must NOT silently un-pause the factory.
    live.record_g6_decision(
        decision="approve", report_hash="a" * 64, operator="op", reason="sig", mock_mode=True
    )
    assert live.factory_is_paused(mock_mode=True) is True

    live.write_control_event(action="resume", operator="op", mock_mode=True)
    assert live.factory_is_paused(mock_mode=True) is False


def test_wait_while_paused_blocks_until_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``wait_while_paused`` parks while paused and returns True once a resume lands.

    Drives the injected ``sleep`` to write the resume event on the first poll, proving
    the loop actually blocks on the persisted pause and proceeds only after resume —
    not a cosmetic label.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    live.write_control_event(action="pause", operator="op", mock_mode=True)

    polls = {"n": 0}

    def fake_sleep(_seconds: float) -> None:
        polls["n"] += 1
        # Resume on the first poll so the wait loop exits on the next check.
        live.write_control_event(action="resume", operator="op", mock_mode=True)

    resumed = live.wait_while_paused(mock_mode=True, sleep=fake_sleep)
    assert resumed is True
    assert polls["n"] == 1


def test_wait_while_paused_stops_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop request while paused exits the wait (False) without needing a resume."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    live.write_control_event(action="pause", operator="op", mock_mode=True)

    resumed = live.wait_while_paused(
        mock_mode=True, should_stop=lambda: True, sleep=lambda _s: None
    )
    assert resumed is False


def test_paused_multi_cycle_loop_runs_no_cycles_when_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A paused factory halts the mock multi-cycle loop before any cycle executes.

    With a pause event persisted and the pause-poll wired to a stop, ``factory start
    --mock-mode`` parks at the first cycle boundary and completes ZERO cycles — proving
    pause is a real control over the loop, not a label.
    """
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    live.write_control_event(action="pause", operator="op", mock_mode=True)

    # Model a stop arriving while parked (e.g. SIGINT): wait_while_paused returns False,
    # so the loop breaks WITHOUT running a cycle. Patched at the cli import site.
    import factory.operator.cli as operator_cli

    def _stopped(**_kw: object) -> bool:
        return False

    monkeypatch.setattr(operator_cli, "wait_while_paused", _stopped)

    main(("start", "--mock-mode", "--multi-cycle", "--format", "json"))
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [r["event"] for r in records]
    # Loop announced start + paused, then stopped — NO cycle_complete was emitted.
    assert "factory_start" in events
    assert "factory_paused" in events
    assert "cycle_complete" not in events


# --------------------------------------------------------------------------
# P1-1 / P1-4 — new CLI subcommands run against real backends + audit log
# --------------------------------------------------------------------------


def _audit_lines(runs_dir: Path) -> list[dict[str, object]]:
    """Read the operator.jsonl audit trail from the mock workspace."""
    log = runs_dir / "_mock" / "_operator" / "operator.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


def test_status_subcommand_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`factory --mock-mode status --format json` returns the fixture snapshot (§7 acceptance)."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    code = main(("--mock-mode", "status", "--format", "json"))
    assert code == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["factory_state"] in ("running", "paused", "human-gated", "idle")
    assert "daily_cap_usd" in payload


def test_pause_resume_subcommands_write_events_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory pause` / `resume` append control events AND one audit line each."""
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))

    assert main(("--mock-mode", "pause")) == 0
    assert live.factory_is_paused(mock_mode=True) is True
    assert main(("--mock-mode", "resume")) == 0
    assert live.factory_is_paused(mock_mode=True) is False

    audit = _audit_lines(runs_dir)
    commands = [r.get("command") for r in audit if r.get("event") == "command"]
    assert "pause" in commands
    assert "resume" in commands
    assert all(r["outcome"] == "ok" for r in audit if r.get("event") == "command")


def test_budget_set_drives_the_real_tracker_and_persists_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory budget set` calls the real ``BudgetTracker.set_cap`` and persists it.

    Observable behavior within the operator's scope: the command exits 0 and the
    tracker writes the new daily cap to its durable state file (proving it drove the
    real tracker, never bypassing it — spec §13/§5.6). NOTE: a fresh ``BudgetTracker``
    re-reads day/aggregate *spend* but not the day/aggregate *cap* from state (W-BUDGET
    ``_load_state`` gap), so cross-process ``budget show`` reflecting a day-cap change
    is out of this module's scope; the persisted state file is the seam this asserts.
    """
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "budget.yaml").write_text(
        "day:\n  dollars: 100.0\n  tokens: 1000000\n  wall_clock_seconds: 86400\n",
        encoding="utf-8",
    )
    _use_config_dir(cfg_dir, monkeypatch)
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)

    assert main(("budget", "set", "--daily-usd", "55.0")) == 0

    # The mutation went through the real tracker, which fsynced its state snapshot.
    state = json.loads((runs_dir / "_budget" / "state.json").read_text())
    assert state["day"]["cap"]["dollars"] == pytest.approx(55.0)


def test_budget_set_requires_a_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory budget set` with no cap flag exits 2 (configuration error)."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert main(("--mock-mode", "budget", "set")) == 2


def test_inspect_unknown_hypothesis_exits_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory inspect <unknown>` exits 4 (validation) via CycleNotFound."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert main(("--mock-mode", "inspect", "no-such-hyp")) == 4


def test_inspect_mock_status_hypothesis_returns_fixture_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The hypothesis id shown by mock status is inspectable on a fresh checkout."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert main(("--mock-mode", "inspect", "H-STELLA-001", "--format", "json")) == 0

    entries = json.loads(capsys.readouterr().out)
    assert len(entries) == 1
    assert entries[0]["hypothesis_id"] == "H-STELLA-001"
    assert entries[0]["result"] == "passed"


def test_inspect_mock_start_hypothesis_reads_durable_mock_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Hypothesis ids emitted by `factory --mock-mode start` remain inspectable."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert main(("--mock-mode", "start", "--cycles", "1", "--format", "json")) == 0
    start_records = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip()
    ]
    complete = next(record for record in start_records if record["event"] == "cycle_complete")
    hypothesis_id = complete["hypothesis_id"]

    assert main(("--mock-mode", "inspect", hypothesis_id, "--format", "json")) == 0
    entries = json.loads(capsys.readouterr().out)
    assert len(entries) == 1
    assert entries[0]["hypothesis_id"] == hypothesis_id
    assert entries[0]["provenance_hash"] == complete["entry_hash"]


def test_replay_unknown_cycle_exits_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory replay <unknown-cycle>` (live) exits 4 — the cycle dir does not exist."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.delenv("FACTORY_MOCK", raising=False)
    assert main(("replay", "no-such-cycle")) == 4


def test_reject_records_decision_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`factory reject <hash> --reason` records a G6 decision event + an audit line."""
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))
    assert main(("--mock-mode", "reject", "f" * 64, "--reason", "missing appendix")) == 0

    events_dir = runs_dir / "_mock" / "_control" / "events"
    decisions = [json.loads(p.read_text()) for p in events_dir.glob("*.json")]
    assert any(d["event_type"] == "reject" for d in decisions)
    audit = _audit_lines(runs_dir)
    assert any(r.get("command") == "reject" for r in audit)


def test_help_lists_all_fifteen_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    """`factory --help` enumerates the full canonical CLI surface (spec §2 acceptance)."""
    with pytest.raises(SystemExit):
        main(("--help",))
    out = capsys.readouterr().out
    for sub in (
        "start", "stop", "pause", "resume", "status", "inspect", "discover", "replay",
        "approve", "reject", "catalog", "council", "budget", "serve",
    ):
        assert sub in out


def test_mock_command_does_not_write_real_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mock-mode mutation is isolated to runs/_mock; the real runs/ stays clean."""
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(runs_dir))
    main(("--mock-mode", "pause"))
    # The real control dir is untouched; the event landed under the mock workspace.
    assert not (runs_dir / "_control" / "events").exists()
    assert (runs_dir / "_mock" / "_control" / "events").exists()


def test_quiet_and_verbose_are_mutually_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--quiet` + `--verbose` together exits 2 (configuration error)."""
    monkeypatch.setenv("FACTORY_RUNS_DIR", str(tmp_path / "runs"))
    assert main(("--mock-mode", "status", "--quiet", "--verbose")) == 2


@pytest.mark.parametrize(
    ("flag", "expected_level"),
    [
        ("--quiet", logging.ERROR),
        ("--verbose", logging.DEBUG),
        (None, logging.INFO),
    ],
)
def test_verbosity_flag_governs_whole_factory_namespace(
    flag: str | None, expected_level: int
) -> None:
    """`--quiet`/`--verbose` re-level the WHOLE ``factory.*`` namespace, not just the operator.

    Regression for QA finding T2: the flag previously set the level on
    ``factory.operator`` alone, so ``factory.artifacts``/``ledger``/``telemetry``/
    ``state_machine`` still flooded INFO under ``--quiet``. The fix sets the level on
    the ``factory`` parent, which a representative non-operator child inherits as its
    EFFECTIVE level. Asserted via ``getEffectiveLevel()`` on a fresh ``factory.<module>``
    logger that carries no level of its own (so the value is purely inherited).
    """
    factory_logger = logging.getLogger("factory")
    previous_level = factory_logger.level
    try:
        argv = ("status", *(() if flag is None else (flag,)))
        args = _build_parser().parse_args(argv)
        _apply_global_flags(args)
        # A non-operator child with no level of its own: its effective level is the
        # one propagated down from the ``factory`` parent we just configured.
        child = logging.getLogger("factory.artifacts.core")
        assert child.level == logging.NOTSET
        assert child.getEffectiveLevel() == expected_level
    finally:
        factory_logger.setLevel(previous_level)
