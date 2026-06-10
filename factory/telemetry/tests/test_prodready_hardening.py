# test_prodready_hardening.py — production-readiness hardening of the telemetry sink.
#
# Covers the four integrity/observability guarantees added on top of the base sink:
#   1. emit() resolves the active emitter from context and reaches the sink (G1);
#      a safe, documented no-op when none is bound.
#   2. Secrets are redacted on the disk sink AND in the DEBUG log via the shared
#      logging_setup SSOT before bytes ever land (G3).
#   3. cycle.jsonl carries a tamper-evidence hash chain; a modified line is detected
#      LOUDLY by the AuditQuery reader (G4), and a benign truncated line is skipped
#      with a registered factory.telemetry.line_corrupted side-event (G5).
#   4. The previously-dead error classes are wired to their real conditions:
#      RetentionPolicyConflict on a delete request (§5.5) and AggregatorBacklog when
#      the aggregator is behind tail (§6).

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from factory.telemetry.api import (
    Aggregator,
    AuditQuery,
    EventRegistry,
    TelemetryEmitter,
    emit,
    enforce_indefinite_retention,
    set_active_emitter,
    verify_chain,
)
from factory.telemetry.errors import (
    AggregatorBacklog,
    JSONLineCorrupted,
    RetentionPolicyConflict,
)
from factory.telemetry.integrity import chain_path_for


def _emitter(tmp_path: Path) -> TelemetryEmitter:
    return TelemetryEmitter(tmp_path / "cyc-x", EventRegistry.build(), cycle_id="cyc-x")


# ----------------------------- G1: emit() resolution -----------------------------


def test_emit_reaches_sink_when_active_emitter_is_bound(tmp_path: Path) -> None:
    """emit() resolves the context-bound emitter and writes the event to cycle.jsonl."""
    emitter = _emitter(tmp_path)
    set_active_emitter(emitter)
    try:
        emit("factory.genver.iteration_start", {"index": 7})
    finally:
        emitter.close()
        set_active_emitter(None)

    log_file = tmp_path / "cyc-x" / "cycle.jsonl"
    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["event"] == "factory.genver.iteration_start"
    assert records[0]["payload"]["index"] == 7


def test_emit_is_safe_noop_when_no_active_emitter(tmp_path: Path) -> None:
    """With no emitter bound, emit() drops the event without raising or writing."""
    set_active_emitter(None)
    emit("factory.genver.iteration_start", {"index": 1})  # must not raise
    assert not (tmp_path / "cyc-x" / "cycle.jsonl").exists()


def test_active_emitter_is_isolated_per_thread(tmp_path: Path) -> None:
    """The active emitter is a ContextVar: a worker thread does not see the binding
    made on the main thread, proving concurrent cycles cannot clobber one another."""
    import threading

    emitter = _emitter(tmp_path)
    set_active_emitter(emitter)
    seen_in_thread: list[object] = []

    def worker() -> None:
        from factory.telemetry import api

        seen_in_thread.append(api._active_emitter.get())

    try:
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
    finally:
        emitter.close()
        set_active_emitter(None)

    assert seen_in_thread == [None]


# ----------------------------- G3: secret redaction ------------------------------

_SECRET_PAYLOAD = {
    "api_key": "sk-or-abcdEFGH1234 ".strip(),
    "authorization": "Bearer tok_supersecret_value",
    "OPENROUTER_API_KEY": "sk-proj-zzz999888777",
    "cost_usd": 0.42,
}
_SECRET_LITERALS = ("sk-or-abcdEFGH1234", "tok_supersecret_value", "sk-proj-zzz999888777")


def test_secrets_are_redacted_on_disk(tmp_path: Path) -> None:
    """No credential material reaches cycle.jsonl; benign fields survive."""
    emitter = _emitter(tmp_path)
    emitter.emit("factory.budget.cap_warning", dict(_SECRET_PAYLOAD))
    emitter.close()

    disk = (tmp_path / "cyc-x" / "cycle.jsonl").read_text(encoding="utf-8")
    for literal in _SECRET_LITERALS:
        assert literal not in disk
    assert disk.count("***REDACTED***") == 3
    # Non-secret payload survives and the line is still valid JSON.
    record = json.loads(disk.splitlines()[0])
    assert record["payload"]["cost_usd"] == 0.42


def test_secrets_are_redacted_in_the_emitted_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The DEBUG 'event emitted' log line carries the redacted record, not the secret,
    independent of whether configure_logging installed the root filter."""
    emitter = _emitter(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="factory.telemetry.api"):
        emitter.emit("factory.budget.cap_warning", dict(_SECRET_PAYLOAD))
    emitter.close()

    emitted_logs = "\n".join(
        r.getMessage() for r in caplog.records if "event emitted" in r.getMessage()
    )
    assert emitted_logs  # the log line was produced
    for literal in _SECRET_LITERALS:
        assert literal not in emitted_logs
    assert "***REDACTED***" in emitted_logs


# --------------------- G4/G5: append-only integrity + corruption -----------------


def test_hash_chain_is_written_alongside_the_log(tmp_path: Path) -> None:
    """Each emitted line gets exactly one chain digest in the sidecar, and a fresh log
    verifies clean."""
    emitter = _emitter(tmp_path)
    emitter.emit("factory.genver.iteration_start", {"index": 0})
    emitter.emit("factory.genver.iteration_end", {"index": 0})
    emitter.close()

    log_file = tmp_path / "cyc-x" / "cycle.jsonl"
    chain_file = chain_path_for(log_file)
    assert len(chain_file.read_text(encoding="utf-8").splitlines()) == 2
    verify_chain(log_file)  # must not raise on an untampered log


def test_chain_continues_across_emitter_reconstruction(tmp_path: Path) -> None:
    """A fresh emitter on an existing cycle dir (replay/restart) re-seeds from the
    sidecar tail and continues the same chain, so the whole log still verifies."""
    registry = EventRegistry.build()
    first = TelemetryEmitter(tmp_path / "cyc-x", registry, cycle_id="cyc-x")
    first.emit("factory.genver.iteration_start", {"index": 0})
    first.close()

    second = TelemetryEmitter(tmp_path / "cyc-x", registry, cycle_id="cyc-x")
    second.emit("factory.genver.iteration_end", {"index": 0})
    second.close()

    log_file = tmp_path / "cyc-x" / "cycle.jsonl"
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 2
    verify_chain(log_file)  # the chain spans both emitter lifetimes
    assert len(list(AuditQuery(runs_dir=tmp_path).by_cycle("cyc-x"))) == 2


def test_tampering_with_a_line_is_detected_loudly(tmp_path: Path) -> None:
    """Rewriting a committed line breaks the chain; the AuditQuery reader raises."""
    emitter = _emitter(tmp_path)
    emitter.emit("factory.genver.iteration_start", {"index": 0})
    emitter.emit("factory.genver.iteration_end", {"index": 0})
    emitter.close()

    log_file = tmp_path / "cyc-x" / "cycle.jsonl"
    lines = log_file.read_text(encoding="utf-8").splitlines()
    tampered = lines[0].replace('"index": 0', '"index": 999')
    assert tampered != lines[0]
    log_file.write_text(tampered + "\n" + lines[1] + "\n", encoding="utf-8")

    with pytest.raises(JSONLineCorrupted, match="integrity chain"):
        list(AuditQuery(runs_dir=tmp_path).by_cycle("cyc-x"))


def test_truncating_the_log_is_detected_loudly(tmp_path: Path) -> None:
    """Dropping a committed data line (file truncation) is a length mismatch → raise."""
    emitter = _emitter(tmp_path)
    emitter.emit("factory.genver.iteration_start", {"index": 0})
    emitter.emit("factory.genver.iteration_end", {"index": 0})
    emitter.close()

    log_file = tmp_path / "cyc-x" / "cycle.jsonl"
    first_line = log_file.read_text(encoding="utf-8").splitlines()[0]
    log_file.write_text(first_line + "\n", encoding="utf-8")  # chain still has 2 entries

    with pytest.raises(JSONLineCorrupted, match="length mismatch"):
        list(AuditQuery(runs_dir=tmp_path).by_cycle("cyc-x"))


def test_benign_truncated_tail_line_emits_line_corrupted_side_event(tmp_path: Path) -> None:
    """A mid-flush-truncated line in a log WITHOUT a chain sidecar (legacy/crash) is
    skipped and recorded as a factory.telemetry.line_corrupted event with byte_offset."""
    cycle_dir = tmp_path / "cyc-c"
    cycle_dir.mkdir()
    good = json.dumps(
        {
            "ts": "2026-05-23T00:00:00Z",
            "cycle_id": "cyc-c",
            "module": "factory.genver",
            "level": "info",
            "event": "factory.genver.iteration_start",
            "payload": {"idx": 1},
        }
    )
    (cycle_dir / "cycle.jsonl").write_text(good + "\n" + '{"truncated":\n', encoding="utf-8")

    records = list(AuditQuery(runs_dir=tmp_path).by_cycle("cyc-c"))
    assert len(records) == 1  # the good line is still served

    side_events = [
        json.loads(line)
        for line in (cycle_dir / "corrupt.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(side_events) == 1
    assert side_events[0]["event"] == "factory.telemetry.line_corrupted"
    # byte_offset locates the start of the bad line (after the good line + its newline).
    assert side_events[0]["payload"]["byte_offset"] == len((good + "\n").encode("utf-8"))


# --------------- item 5: previously-dead error classes wired to conditions --------


def test_enforce_indefinite_retention_rejects_cycle_log_deletion(tmp_path: Path) -> None:
    """A delete request aimed at a per-cycle log raises RetentionPolicyConflict (§5.5)."""
    with pytest.raises(RetentionPolicyConflict, match="indefinitely"):
        enforce_indefinite_retention(tmp_path / "cyc-x" / "cycle.jsonl")
    # A non-log path is not guarded by this invariant.
    enforce_indefinite_retention(tmp_path / "scratch.txt")


def test_aggregator_backlog_fires_when_behind_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a tiny backlog threshold, an unprocessed cycle log trips AggregatorBacklog
    and the aggregator records a factory.telemetry.aggregator_backlog metrics event."""
    monkeypatch.setenv("FACTORY_AGGREGATOR_BACKLOG_BYTES", "10")
    runs = tmp_path / "runs"
    cyc = runs / "cyc-big"
    cyc.mkdir(parents=True)
    line = json.dumps(
        {
            "ts": "2026-05-23T00:00:00Z",
            "cycle_id": "cyc-big",
            "module": "factory.surrogate",
            "level": "info",
            "event": "factory.surrogate.evaluated",
            "payload": {},
        }
    )
    (cyc / "cycle.jsonl").write_text(line + "\n", encoding="utf-8")

    agg = Aggregator(runs_dir=runs)
    agg.run(once=True)

    with pytest.raises(AggregatorBacklog, match="behind tail"):
        agg.check_backlog()

    metrics = (runs / "_aggregator" / "metrics.jsonl").read_text(encoding="utf-8")
    assert "factory.telemetry.aggregator_backlog" in metrics
