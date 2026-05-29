# integrity.py — Tamper-evidence hash chain for the per-cycle event log.
#
# The per-cycle `cycle.jsonl` is the run-time audit SSOT (SPEC.md principle 8).
# "Append-only" via `open("a")` is not tamper-*evident*: any process can rewrite a
# line in place and leave no trace. This module adds a positional hash chain stored
# in a sidecar `cycle.jsonl.chain` (one hex digest per data line, same order):
#
#     chain[i] = sha256( chain[i-1] || raw_jsonl_line_bytes[i] )   (genesis prev = "")
#
# Why a sidecar and not a 7th record field: spec §4.1 closes the `cycle.jsonl` line
# schema to exactly {ts,cycle_id,module,level,event,payload} ("No extra top-level
# keys"), and both AuditQuery.by_cycle and aggregate_jsonl_events reject extra keys.
# The chain therefore rides alongside the data, leaving each line schema-pure while
# binding the exact bytes that were written.
#
# Detection semantics (LOUD at the integrity boundary):
#   - A line whose bytes changed → its digest and every following digest diverge.
#   - Truncation of either file (fewer data lines than chain entries, or vice versa)
#     → length mismatch.
# Absence of a sidecar is NOT tamper — it marks a log written without integrity
# protection (legacy or third-party). `verify_chain` is a documented no-op then, so
# the verifier never raises on logs that simply predate the chain.

from __future__ import annotations

import hashlib
from pathlib import Path

CHAIN_SUFFIX = ".chain"


def chain_path_for(log_file: Path) -> Path:
    """Return the sidecar chain path for a `cycle.jsonl` log file."""
    return log_file.with_name(log_file.name + CHAIN_SUFFIX)


def next_digest(prev_digest: str, raw_line: str) -> str:
    """Compute the chain digest for one data line given the previous digest.

    `raw_line` is the exact serialized JSONL line *without* its trailing newline; the
    chain binds the bytes that land on disk. `prev_digest` is "" for the genesis line.
    """
    hasher = hashlib.sha256()
    hasher.update(prev_digest.encode("utf-8"))
    hasher.update(raw_line.encode("utf-8"))
    return hasher.hexdigest()


def verify_chain(log_file: Path) -> None:
    """Verify the tamper-evidence chain for `log_file`, raising LOUD on any break.

    No-op when the sidecar is absent (log not integrity-protected). When present,
    recomputes the chain over the log's data lines and compares to the recorded
    digests; raises JSONLineCorrupted on the first divergence or on a length
    mismatch (truncation/extension of either file).
    """
    # Imported here (not at module top) only to keep this leaf module free of the
    # api/errors import edge; errors.py has no dependencies so there is no cycle.
    from factory.telemetry.errors import JSONLineCorrupted

    chain_file = chain_path_for(log_file)
    if not chain_file.exists():
        return

    recorded = chain_file.read_text(encoding="utf-8").splitlines()
    data_lines = [
        line for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()
    ]

    if len(recorded) != len(data_lines):
        raise JSONLineCorrupted(
            f"integrity chain length mismatch for {log_file}: "
            f"{len(data_lines)} data line(s) vs {len(recorded)} chain entry(ies) "
            f"(truncation or tampering)"
        )

    prev = ""
    for index, (line, expected) in enumerate(zip(data_lines, recorded, strict=True), start=1):
        computed = next_digest(prev, line)
        if computed != expected:
            raise JSONLineCorrupted(
                f"integrity chain broken at {log_file} line {index}: "
                f"recorded {expected[:12]}… but recomputed {computed[:12]}… "
                f"(line modified or reordered)"
            )
        prev = computed
