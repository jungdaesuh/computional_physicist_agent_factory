# api.py — Telemetry module interface
#
# This file implements the structured event logging system (telemetry) for the factory.
# All modules emit events here, which are validated against event namespaces and schemas
# registered in each module's events.py.
#
# Use cases:
# 1. Logging structured cycle events to runs/<cycle_id>/cycle.jsonl.
# 2. Emitting events using module-global entry point (emit).
# 3. Querying audit trails across cycles and hypotheses.
# 4. Running program-level metrics aggregation.

from __future__ import annotations

import datetime
import fcntl
import importlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from factory.artifacts.api import HypothesisId

# SSOT secret redaction. `_redact` in logging_setup owns the credential patterns
# (sk-/Bearer/<*key|token|secret|password>=...); telemetry reuses that exact logic
# rather than copying the patterns, so the disk sink and the log stream redact
# identically and a pattern only ever changes in one place. The function is private
# to logging_setup but is the only SSOT entry point and that module is closed to
# edits here, so we bind it directly instead of duplicating `_SECRET_PATTERNS`.
from factory.logging_setup import _redact as redact_secrets
from factory.telemetry.aggregator import (
    ModuleCostRow,
    TelemetryAggregateSnapshot,
    aggregate_jsonl_events,
)
from factory.telemetry.errors import (
    AggregatorBacklog,
    EventTaxonomyViolation,
    JSONLineCorrupted,
    LogFileLocked,
    RetentionPolicyConflict,
    TelemetryError,
)
from factory.telemetry.integrity import chain_path_for, next_digest, verify_chain

logger = logging.getLogger("factory.telemetry.api")

EventLevel = Literal["debug", "info", "warn", "error"]

# Closed set of MODULE NAMESPACES (the only closed dimension of the taxonomy).
# Event names are extensible per-namespace via each module's events.py.
#
# Spec 014 §4.2 lists 15 namespaces and closes the axis at *code-review time*: a new
# namespace requires an INDEX.md / ARCHITECTURE.md amendment, not a runtime add.
# `factory.strategy` is the 16th, added by that exact mechanism — Spec 016
# (docs/specs/016-strategy-archive.md) introduced the strategy module and amended
# ARCHITECTURE.md (the module tree lists `strategy/  Spec 016 ... (NEW)`). Spec 016 §0
# declares its `factory.strategy.attribute` / `factory.strategy.select_lineages`
# events as cycle.jsonl records and names telemetry (014) a soft dependency, so this
# entry is a sanctioned closed-set amendment, not an ad-hoc runtime injection.
KNOWN_NAMESPACES: frozenset[str] = frozenset(
    {
        "factory.council",
        "factory.catalog",
        "factory.selector",
        "factory.adapter",
        "factory.literature",
        "factory.genver",
        "factory.validation",
        "factory.surrogate",
        "factory.writer",
        "factory.ledger",
        "factory.budget",
        "factory.telemetry",
        "factory.operator",
        "factory.state_machine",
        "factory.artifacts",
        "factory.strategy",  # Spec 016 amendment (see note above)
        "factory.fidelity",  # Spec 017 amendment — closes the W5 namespace axis
    }
)


class EventRegistry:
    """In-memory registry of {namespace -> frozenset[event_name]}.

    Built once at telemetry startup by importing each module in KNOWN_NAMESPACES
    and reading its events.py REGISTERED_EVENTS constant.
    Immutable after build(); emit() does an O(1) lookup against it.
    """

    def __init__(
        self,
        registered_events: frozenset[str],
        namespaces: frozenset[str],
        payload_schemas: dict[str, type[BaseModel]],
    ) -> None:
        """Initializes the EventRegistry.

        Args:
            registered_events: FQNs of all registered events.
            namespaces: FQNs of all namespaces.
            payload_schemas: FQNs mapped to validation model classes.
        """
        self._registered_events = registered_events
        self._namespaces = namespaces
        self._payload_schemas = payload_schemas

    @classmethod
    def build(cls, known: frozenset[str] = KNOWN_NAMESPACES) -> EventRegistry:
        """Dynamically imports and aggregates event definitions from all modules.

        Returns:
            The assembled EventRegistry instance.
        """
        logger.debug("EventRegistry.build called with known namespaces: %s", known)
        registered_events: set[str] = set()
        payload_schemas: dict[str, type[BaseModel]] = {}

        for ns in known:
            if not ns.startswith("factory."):
                raise ImportError(f"Namespace {ns} must start with 'factory.'")
            suffix = ns[8:]  # e.g., "council"
            module_name = f"factory.{suffix}.events"
            try:
                ev_mod = importlib.import_module(module_name)
            except ImportError as e:
                logger.error("Failed to import events module %s: %s", module_name, e)
                raise

            # Verify namespace match
            ns_val = getattr(ev_mod, "NAMESPACE", None)
            if ns_val != ns:
                raise ImportError(
                    f"Module {module_name} does not define NAMESPACE = '{ns}' (got '{ns_val}')"
                )

            # Collect REGISTERED_EVENTS
            events_tuple = getattr(ev_mod, "REGISTERED_EVENTS", None)
            if not isinstance(events_tuple, tuple):
                raise ImportError(
                    f"Module {module_name} must define REGISTERED_EVENTS as a tuple of strings"
                )

            for ev_suffix in events_tuple:
                fqn = f"{ns}.{ev_suffix}"
                registered_events.add(fqn)

            # Collect PAYLOAD_SCHEMAS if any
            schemas_dict = getattr(ev_mod, "PAYLOAD_SCHEMAS", {})
            if isinstance(schemas_dict, dict):
                for ev_suffix, schema_type in schemas_dict.items():
                    fqn = f"{ns}.{ev_suffix}"
                    payload_schemas[fqn] = schema_type

        return cls(
            registered_events=frozenset(registered_events),
            namespaces=frozenset(known),
            payload_schemas=payload_schemas,
        )

    def contains(self, event_name: str) -> bool:
        """Checks if a fully qualified event name is registered."""
        return event_name in self._registered_events

    def namespaces(self) -> frozenset[str]:
        """Returns the registered namespaces."""
        return self._namespaces

    def events_for(self, namespace: str) -> frozenset[str]:
        """Returns all registered events for a given namespace."""
        return frozenset(ev for ev in self._registered_events if ev.startswith(f"{namespace}."))


class TelemetryEmitter:
    """Per-cycle event writer. One emitter per cycle, owned by the state machine."""

    def __init__(
        self,
        cycle_dir: Path | str,
        registry: EventRegistry,
        mock_mode: bool = False,
        flush_every_n: int = 1,
        cycle_id: str | None = None,
    ) -> None:
        """Initializes the TelemetryEmitter.

        Args:
            cycle_dir: Output log directory.
            registry: Configured event registry.
            mock_mode: True to bypass filesystem operations in memory.
            flush_every_n: Write count between fsync calls.
            cycle_id: Identifier of the cycle (defaults to cycle_dir name).
        """
        logger.debug("TelemetryEmitter.__init__(cycle_dir=%s, mock_mode=%s)", cycle_dir, mock_mode)
        self.cycle_dir = Path(cycle_dir)
        self._registry = registry
        self.mock_mode = mock_mode
        self.flush_every_n = flush_every_n
        self.cycle_id = cycle_id or self.cycle_dir.name
        self._log_file = self.cycle_dir / "cycle.jsonl"
        self._chain_file = chain_path_for(self._log_file)
        self._is_closed = False
        self._write_count = 0
        # Last hash-chain digest, kept in memory so each append is O(1) rather than
        # re-reading the growing sidecar (spec §8: emit() < 1 ms). One emitter owns one
        # cycle's sequential writes (see class docstring); on replay a fresh emitter
        # re-seeds from the existing sidecar's tail so it continues the same chain.
        self._last_digest = self._read_last_chain_digest()

        if not self.mock_mode:
            self.cycle_dir.mkdir(parents=True, exist_ok=True)

    def _read_last_chain_digest(self) -> str:
        """Return the final digest in the sidecar, or "" if there is no chain yet."""
        if not self._chain_file.exists():
            return ""
        existing = self._chain_file.read_text(encoding="utf-8").splitlines()
        return existing[-1] if existing else ""

    def emit(self, event: str, payload: dict[str, Any], level: EventLevel = "info") -> None:
        """Emits an event to the cycle log file.

        Args:
            event: Dotted event name (e.g. factory.council.deliberation_complete)
            payload: Payload dictionary.
            level: Severity level.
        """
        if self._is_closed:
            raise TelemetryError("Emitter is closed.")

        if "." not in event:
            raise EventTaxonomyViolation(f"Event name must be dotted, got: {event}")

        namespace, suffix = event.rsplit(".", 1)

        # 1. Namespace check
        if namespace not in KNOWN_NAMESPACES:
            raise EventTaxonomyViolation(f"unknown namespace: {namespace}")

        # 2. Event suffix check
        if not self._registry.contains(event):
            raise EventTaxonomyViolation(f"unregistered event in known namespace: {event}")

        # 3. Payload validation check if schema exists
        schema = self._registry._payload_schemas.get(event)
        if schema is not None:
            try:
                schema.model_validate(payload)
            except ValidationError as e:
                raise EventTaxonomyViolation(
                    f"payload schema mismatch: {event}. Details: {e}"
                ) from e

        # Construct log record
        record = {
            "ts": datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z"),
            "cycle_id": self.cycle_id,
            "module": namespace,
            "level": level,
            "event": event,
            "payload": payload,
        }

        # Redact ONCE at serialization, then reuse the same redacted line for both the
        # disk sink and the log stream. The integrity boundary is "secrets never hit
        # disk or logs": redacting here makes that hold regardless of whether
        # configure_logging installed the root SecretRedactingFilter.
        redacted_line = redact_secrets(json.dumps(record))

        logger.debug("Telemetry event emitted: %s", redacted_line)

        if not self.mock_mode:
            self._append_record(redacted_line)

    def _append_record(self, redacted_line: str) -> None:
        """Append the already-redacted JSONL line under an exclusive lock.

        Extends the tamper-evidence chain sidecar (integrity.py) in the same locked
        critical section so the data line and its digest commit atomically with
        respect to other writers; fsync is amortized per ``flush_every_n``.
        """
        start_time = time.time()
        timeout = 5.0

        try:
            f = self._log_file.open("a", encoding="utf-8")
        except OSError as e:
            raise TelemetryError(f"Failed to open log file {self._log_file}: {e}") from e

        try:
            locked = False
            while not locked:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except OSError as e:
                    if time.time() - start_time > timeout:
                        raise LogFileLocked(
                            f"Could not acquire exclusive write lock on {self._log_file} "
                            f"within {timeout}s"
                        ) from e
                    time.sleep(0.05)

            f.write(redacted_line + "\n")
            self._append_chain_digest(redacted_line)
            self._write_count += 1

            if self.flush_every_n == 1 or self._write_count % self.flush_every_n == 0:
                f.flush()
                with suppress(OSError):
                    os.fsync(f.fileno())
        finally:
            with suppress(Exception):
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            f.close()

    def _append_chain_digest(self, redacted_line: str) -> None:
        """Extend the sidecar hash chain with the digest of ``redacted_line``.

        Called while the data-file lock is held, so the data line and its digest
        commit together. Chains off the cached ``_last_digest`` (seeded from disk at
        construction), keeping the binding to the exact appended bytes without an
        O(n) re-read of the sidecar per write.
        """
        digest = next_digest(self._last_digest, redacted_line)
        with self._chain_file.open("a", encoding="utf-8") as cf:
            cf.write(digest + "\n")
        self._last_digest = digest

    def close(self) -> None:
        """Closes the emitter."""
        self._is_closed = True


# --------------------------------------------------------------------------
# Active-emitter context (spec §5.2 step 1)
# --------------------------------------------------------------------------

# The active emitter is the per-cycle TelemetryEmitter that the module-global emit()
# resolves against. It is a ContextVar — not a plain module global — so resolution is
# thread-safe and async-safe: each thread / asyncio task that runs a cycle sees the
# emitter set in its own context, and concurrent cycles never clobber one another's
# binding (spec §8 thread-safety; the sink itself is already flock+fsync guarded).
# The state machine owns the call: it sets this at cycle start so every module's
# emit() flows to that cycle's cycle.jsonl, and resets it at cycle end.
_active_emitter: ContextVar[TelemetryEmitter | None] = ContextVar(
    "factory_telemetry_active_emitter", default=None
)


def set_active_emitter(emitter: TelemetryEmitter | None) -> None:
    """Bind (or clear with ``None``) the active emitter for the current context.

    Sets the ContextVar in the calling thread/task's context. Pass ``None`` at cycle
    end so a later emit() outside a cycle degrades to a no-op rather than appending to
    a stale cycle's log.
    """
    _active_emitter.set(emitter)


def emit(event: str, payload: dict[str, Any], *, level: EventLevel = "info") -> None:
    """Module-global convenience entry point that resolves the active emitter.

    Resolution (spec §5.2 step 1): read the active TelemetryEmitter from the
    ContextVar set by the state machine at cycle start; when one is bound the event is
    validated and appended to that cycle's ``cycle.jsonl``.

    Soft-dependency contract: a no-op if ``FACTORY_TELEMETRY_DISABLED=1`` or if no
    emitter is bound in the current context — callers (any factory module) keep
    working without observability, never raising for a missing sink. Taxonomy and
    payload-schema violations from a *bound* emitter are caller bugs and are logged at
    error level, not raised, so a mistyped event name never breaks the caller's path.
    """
    if os.environ.get("FACTORY_TELEMETRY_DISABLED") == "1":
        return
    emitter = _active_emitter.get()
    if emitter is None:
        logger.debug("No active telemetry emitter configured. Event '%s' dropped.", event)
        return
    try:
        emitter.emit(event, payload, level=level)
    except Exception as e:
        logger.error("Telemetry emitter failed to log event '%s': %s", event, e)


# --------------------------------------------------------------------------
# Retention (spec §5.5)
# --------------------------------------------------------------------------


def enforce_indefinite_retention(target: Path | str) -> None:
    """Reject any attempt to delete a per-cycle event log.

    SSOT for the spec §5.5 invariant: per-cycle ``cycle.jsonl`` logs are kept
    indefinitely (auditability over disk economy). A delete request aimed at a
    ``cycle.jsonl`` (or its integrity sidecar) raises ``RetentionPolicyConflict`` so
    the deletion never happens silently; the runbook directs operators to archive to
    cold storage instead. Callers that legitimately reclaim space do so by archiving,
    never by deleting in place.
    """
    # Matches the log itself and its integrity sidecar (cycle.jsonl.chain).
    if Path(target).name.startswith("cycle.jsonl"):
        raise RetentionPolicyConflict(
            f"refusing to delete per-cycle log {target}: per-cycle logs are retained "
            f"indefinitely (spec §5.5). Archive to cold storage instead of deleting."
        )


# --------------------------------------------------------------------------
# Audit and Aggregation
# --------------------------------------------------------------------------


class AuditQuery:
    """Query interface over per-cycle logs + EvidenceLedger index."""

    def __init__(
        self, runs_dir: Path | str = "runs", ledger_db_path: Path | str = "runs/ledger.db"
    ) -> None:
        """Initializes the AuditQuery helper.

        Args:
            runs_dir: Runs root folder containing cycle-id/cycle.jsonl.
            ledger_db_path: SQLite DB path.
        """
        self.runs_dir = Path(runs_dir)
        self.ledger_db_path = Path(ledger_db_path)

    def by_cycle(self, cycle_id: str) -> Iterator[dict[str, Any]]:
        """Yields all valid events recorded within a specific cycle log.

        Integrity boundary (SPEC.md principle 8): before reading, the tamper-evidence
        chain is verified. If a chain sidecar exists and disagrees with the log
        (a line was modified, reordered, or the file was truncated), this raises
        ``JSONLineCorrupted`` LOUDLY rather than serving a tampered audit trail. A log
        without a sidecar is read as-is (verify_chain is a no-op).

        A single mid-flush-truncated line (the benign writer-crash case) is skipped,
        recorded to the ``corrupt.jsonl`` side log as a ``factory.telemetry.line_corrupted``
        event carrying its ``byte_offset`` (runbook §3d), and reading continues.
        """
        log_file = self.runs_dir / cycle_id / "cycle.jsonl"
        if not log_file.exists():
            return

        # LOUD on tampering/truncation of an integrity-protected log.
        verify_chain(log_file)

        byte_offset = 0
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line_bytes = len(line.encode("utf-8"))
                offset_at_line_start = byte_offset
                byte_offset += line_bytes
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    for k in ("ts", "cycle_id", "module", "level", "event", "payload"):
                        if k not in record:
                            raise JSONLineCorrupted(f"Missing field '{k}' in record")
                    yield record
                except (json.JSONDecodeError, JSONLineCorrupted) as e:
                    logger.warning("Corrupt JSONL line detected in cycle %s: %s", cycle_id, e)
                    self._record_line_corrupted(cycle_id, offset_at_line_start, str(e), line)

    def _record_line_corrupted(
        self, cycle_id: str, byte_offset: int, error: str, raw_line: str
    ) -> None:
        """Append a ``factory.telemetry.line_corrupted`` event to the cycle side log.

        This is the registered side-channel event (§5.3/§6): a full taxonomy record
        whose payload carries the ``byte_offset`` of the bad line so an auditor can
        locate the truncation. Written to ``corrupt.jsonl`` rather than the active
        sink because the reader has no live emitter and must not perturb the chain of
        the log it is auditing.
        """
        side_log = self.runs_dir / cycle_id / "corrupt.jsonl"
        corruption_event = {
            "ts": datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z"),
            "cycle_id": cycle_id,
            "module": "factory.telemetry",
            "level": "warn",
            "event": "factory.telemetry.line_corrupted",
            "payload": {"byte_offset": byte_offset, "error": error, "raw_line": raw_line},
        }
        try:
            side_log.parent.mkdir(parents=True, exist_ok=True)
            with open(side_log, "a", encoding="utf-8") as sf:
                sf.write(redact_secrets(json.dumps(corruption_event)) + "\n")
        except Exception as le:
            logger.error("Failed to write to side log: %s", le)

    def by_hypothesis(self, hypothesis_id: HypothesisId) -> Iterator[dict[str, Any]]:
        """Resolves cycle IDs via SQLite EvidenceLedger and returns log events."""
        if not self.ledger_db_path.exists():
            logger.warning("Ledger DB not found. Cannot query by hypothesis.")
            return

        cycle_ids: list[str] = []
        try:
            conn = sqlite3.connect(self.ledger_db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT DISTINCT cycle_id FROM entries WHERE hypothesis_id = ?", (hypothesis_id,)
            )
            cycle_ids = [row["cycle_id"] for row in cursor.fetchall()]
            conn.close()
        except Exception as e:
            logger.error("Failed to query cycle IDs from Ledger DB: %s", e)

        for cid in sorted(cycle_ids):
            yield from self.by_cycle(cid)

    def by_event_name(
        self, event_name: str, since: str | None = None, until: str | None = None
    ) -> Iterator[dict[str, Any]]:
        """Queries events matching the given name and optional timestamps across cycles."""
        if not self.runs_dir.exists():
            return

        for p in sorted(self.runs_dir.iterdir()):
            if p.is_dir() and (p / "cycle.jsonl").exists():
                for record in self.by_cycle(p.name):
                    if record.get("event") == event_name:
                        ts = record.get("ts", "")
                        if since and ts < since:
                            continue
                        if until and ts > until:
                            continue
                        yield record


class AggregatorReport:
    """Rolled up metrics report."""

    def __init__(
        self,
        sycophancy_rate: float,
        ood_escalation_rate: float,
        dollar_burn_by_module: dict[str, float],
    ) -> None:
        """Initializes the AggregatorReport."""
        self.sycophancy_rate = sycophancy_rate
        self.ood_escalation_rate = ood_escalation_rate
        self.dollar_burn_by_module = dollar_burn_by_module


class Aggregator:
    """Optional process that tails per-cycle logs and computes program-level metrics."""

    # Per-cycle unprocessed-byte backlog past which the aggregator is judged "behind
    # tail" (spec §6 AggregatorBacklog). Infrastructure config — an operational
    # threshold the deployment tunes via FACTORY_AGGREGATOR_BACKLOG_BYTES; the default
    # (1 MiB) is a small fraction of a typical 100 KB–5 MB cycle log (spec §8).
    _DEFAULT_BACKLOG_THRESHOLD_BYTES: int = 1_048_576

    def __init__(self, runs_dir: Path | str = "runs") -> None:
        """Initializes the Aggregator."""
        self.runs_dir = Path(runs_dir)
        self._state_file = self.runs_dir / "_aggregator" / "state.json"
        self._metrics_file = self.runs_dir / "_aggregator" / "metrics.jsonl"
        self._offsets: dict[str, int] = {}
        self._sycophancy_detected = 0
        self._deliberations_completed = 0
        self._ood_escalations = 0
        self._surrogates_evaluated = 0
        self._dollar_burn: dict[str, float] = {}
        # Cycles found behind tail on the most recent pass: {cycle_id -> backlog_bytes}.
        self._backlog: dict[str, int] = {}
        self._backlog_threshold_bytes = int(
            os.environ.get(
                "FACTORY_AGGREGATOR_BACKLOG_BYTES", self._DEFAULT_BACKLOG_THRESHOLD_BYTES
            )
        )

        self._load_state()

    def _load_state(self) -> None:
        if self._state_file.exists():
            try:
                with open(self._state_file) as f:
                    data = json.load(f)
                    self._offsets = data.get("offsets", {})
                    self._sycophancy_detected = data.get("sycophancy_detected", 0)
                    self._deliberations_completed = data.get("deliberations_completed", 0)
                    self._ood_escalations = data.get("ood_escalations", 0)
                    self._surrogates_evaluated = data.get("surrogates_evaluated", 0)
                    self._dollar_burn = data.get("dollar_burn", {})
            except Exception as e:
                logger.warning("Failed to load aggregator state: %s", e)

    def _save_state(self) -> None:
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self._state_file, "w") as f:
                json.dump(
                    {
                        "offsets": self._offsets,
                        "sycophancy_detected": self._sycophancy_detected,
                        "deliberations_completed": self._deliberations_completed,
                        "ood_escalations": self._ood_escalations,
                        "surrogates_evaluated": self._surrogates_evaluated,
                        "dollar_burn": self._dollar_burn,
                    },
                    f,
                    indent=2,
                )
        except Exception as e:
            logger.error("Failed to save aggregator state: %s", e)

    def run(self, once: bool = False) -> None:
        """Tails per-cycle logs and processes new events."""
        logger.debug("Aggregator.run(once=%s)", once)
        while True:
            if self.runs_dir.exists():
                for p in sorted(self.runs_dir.iterdir()):
                    if p.is_dir() and not p.name.startswith("_") and (p / "cycle.jsonl").exists():
                        self._process_cycle_log(p.name)
            self._save_state()
            self._write_metrics()

            if once:
                break
            time.sleep(5.0)

    def _process_cycle_log(self, cycle_id: str) -> None:
        log_file = self.runs_dir / cycle_id / "cycle.jsonl"
        offset = self._offsets.get(cycle_id, 0)

        try:
            file_size = log_file.stat().st_size
            if file_size < offset:
                offset = 0
            elif file_size == offset:
                self._backlog.pop(cycle_id, None)
                return

            # Bytes appended since the last processed offset = how far behind tail this
            # cycle is at the start of this pass (spec §6 AggregatorBacklog input).
            backlog_bytes = file_size - offset
            if backlog_bytes > self._backlog_threshold_bytes:
                self._backlog[cycle_id] = backlog_bytes
            else:
                self._backlog.pop(cycle_id, None)

            with open(log_file, encoding="utf-8") as f:
                f.seek(offset)
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                        self._process_event(record)
                    except json.JSONDecodeError:
                        pass
                self._offsets[cycle_id] = f.tell()
        except Exception as e:
            logger.error("Failed to process cycle log %s: %s", cycle_id, e)

    def check_backlog(self) -> None:
        """Raise ``AggregatorBacklog`` if any cycle is behind tail past the threshold.

        The streaming ``run`` loop never crashes itself on backlog (it keeps draining
        and alerts via the metrics stream); a monitor or the operator calls this to
        assert aggregator health and get the loud, actionable signal of spec §6.
        """
        if self._backlog:
            worst_cycle = max(self._backlog, key=lambda cid: self._backlog[cid])
            raise AggregatorBacklog(
                f"aggregator is {self._backlog[worst_cycle]} bytes behind tail of "
                f"{worst_cycle} (threshold {self._backlog_threshold_bytes}); "
                f"{len(self._backlog)} cycle(s) backlogged"
            )

    def _process_event(self, event_record: dict[str, Any]) -> None:
        event = event_record.get("event")
        module = event_record.get("module")
        payload = event_record.get("payload", {})

        if event == "factory.council.sycophancy_detected":
            self._sycophancy_detected += 1
        elif event == "factory.council.deliberation_complete":
            self._deliberations_completed += 1
        elif event == "factory.surrogate.ood_escalation":
            self._ood_escalations += 1
        elif event == "factory.surrogate.evaluated":
            self._surrogates_evaluated += 1

        cost = payload.get("cost_usd") or payload.get("total_cost_usd")
        if cost is not None and module:
            with suppress(ValueError):
                self._dollar_burn[module] = self._dollar_burn.get(module, 0.0) + float(cost)

    def snapshot(self) -> AggregatorReport:
        """Returns the current metrics snapshot."""
        sycophancy_rate = 0.0
        if self._deliberations_completed > 0:
            sycophancy_rate = self._sycophancy_detected / self._deliberations_completed

        ood_escalation_rate = 0.0
        if self._surrogates_evaluated > 0:
            ood_escalation_rate = self._ood_escalations / self._surrogates_evaluated

        return AggregatorReport(
            sycophancy_rate=sycophancy_rate,
            ood_escalation_rate=ood_escalation_rate,
            dollar_burn_by_module=self._dollar_burn.copy(),
        )

    def _write_metrics(self) -> None:
        snap = self.snapshot()
        self._metrics_file.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")
        try:
            with open(self._metrics_file, "a", encoding="utf-8") as f:
                record = {
                    "ts": now,
                    "sycophancy_rate": snap.sycophancy_rate,
                    "ood_escalation_rate": snap.ood_escalation_rate,
                    "dollar_burn_by_module": snap.dollar_burn_by_module,
                }
                f.write(json.dumps(record) + "\n")
                # Alert channel (spec §6 recovery "alert via UI"): when behind tail,
                # record the registered factory.telemetry.aggregator_backlog event so
                # C5 / Spec-015 consumers of metrics.jsonl surface the backlog.
                for cycle_id, backlog_bytes in sorted(self._backlog.items()):
                    backlog_event = {
                        "ts": now,
                        "cycle_id": cycle_id,
                        "module": "factory.telemetry",
                        "level": "warn",
                        "event": "factory.telemetry.aggregator_backlog",
                        "payload": {
                            "backlog_bytes": backlog_bytes,
                            "threshold_bytes": self._backlog_threshold_bytes,
                        },
                    }
                    f.write(json.dumps(backlog_event) + "\n")
        except Exception as e:
            logger.error("Failed to write metrics output: %s", e)


__all__ = [
    "AuditQuery",
    "Aggregator",
    "AggregatorReport",
    "EventLevel",
    "EventRegistry",
    "KNOWN_NAMESPACES",
    "ModuleCostRow",
    "TelemetryAggregateSnapshot",
    "TelemetryEmitter",
    "aggregate_jsonl_events",
    "emit",
    "enforce_indefinite_retention",
    "set_active_emitter",
    "verify_chain",
]
