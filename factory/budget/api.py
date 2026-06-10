# api.py — Budget Tracker Logic and Cap Enforcement
#
# This file implements the BudgetTracker cost governor, checking caps,
# recording spend, managing active reservations, and driving resets.
#
# Use cases:
# 1. Opening a hypothesis run and allocating its budget caps.
# 2. Reserving tokens and USD before executing LLM completion calls or simulations.
# 3. Recording actual spending after completion, updating totals.
# 4. Enforcing program-wide aggregate dollar caps via a hard stop sentinel.

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Never

import yaml

from factory.artifacts.api import (
    Budget,
    BudgetLedgerEntry,
    FactoryError,
    HypothesisId,
)
from factory.budget.events import (
    EVENT_AGGREGATE_HALT,
    EVENT_CAP_EXHAUSTED,
    EVENT_CAP_WARNING,
    EVENT_DAY_RESET,
    emit_event,
)
from factory.budget.types import (
    CostBreakdown,
    HypothesisCaps,
    RemainingBudget,
    Reservation,
    TimeWindowCaps,
)
from factory.paths import config_file

logger = logging.getLogger("factory.budget.api")

# Spec 013 §5.4: the daily window is exactly 24h wide, anchored at a UTC midnight.
_DAY_WINDOW = timedelta(hours=24)

# Fraction of a per-hypothesis cap surface at which a (non-fatal) cap_warning is
# emitted once, as an early heads-up before the hard BudgetExhausted stop. This is
# an observability signal only — it never blocks an operation (hard caps remain the
# sole enforcement; spec 013 §9 defers rate-of-spend *enforcement* to Phase B).
_CAP_WARNING_FRACTION = 0.8

# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class BudgetError(FactoryError):
    """Base exception for budget errors."""

    pass


class BudgetExhausted(BudgetError):
    """Per-hypothesis or per-day cap breached."""

    def __init__(
        self,
        tier: Literal["hypothesis", "day"],
        surface: Literal["dollars", "tokens", "wall_clock", "iterations"],
        requested: float,
        remaining: float,
    ) -> None:
        super().__init__(
            f"Budget exhausted at tier {tier} for {surface}: "
            f"requested {requested}, remaining {remaining}"
        )
        self.tier = tier
        self.surface = surface
        self.requested = requested
        self.remaining = remaining


class AggregateCapTriggered(BudgetError):
    """Program-wide hard halt triggered."""

    pass


class BudgetTokenUsageMissing(BudgetError):
    """Raised when an LLM response does not report token counts."""

    def __init__(self, module: str, model_id: str, description: str) -> None:
        super().__init__(f"Token usage missing from {model_id} call in {module}: {description}")
        self.module = module
        self.model_id = model_id
        self.description = description


class BudgetLedgerCorrupted(BudgetError):
    """Raised when ledger integrity checks fail."""

    pass


class BudgetConfigError(BudgetError):
    """Raised when the budget config file cannot be parsed into valid caps.

    The budget is a safety control; a malformed config is an integrity-boundary
    failure and must be loud rather than silently reverting to in-code defaults.
    """

    pass


class BudgetStateError(BudgetError):
    """Raised when the persisted budget state file cannot be parsed.

    A corrupt/partial ``state.json`` could otherwise silently drop accrued spend
    and re-open headroom; this is an integrity boundary and must be loud.
    """

    pass


class ReservationExpired(BudgetError):
    """Raised when a reservation is committed after its TTL has elapsed.

    The reserved headroom is presumed released (the holding operation is
    presumed crashed); committing stale actuals against it is rejected.
    """

    pass


# --------------------------------------------------------------------------
# Clock Helper
# --------------------------------------------------------------------------


class Clock:
    """Standard UTC Clock for lazy day resets."""

    def now(self) -> datetime:
        """Returns current datetime in UTC timezone."""
        return datetime.now(UTC)


@dataclass(frozen=True)
class _HeldEstimates:
    """Reserved (held-but-not-yet-recorded) headroom across the relevant tiers.

    Module-private aggregation of the active reservation pool. ``all_dollars`` is
    the program-wide held estimate (for the aggregate tier); the ``hyp_*`` fields
    are scoped to a single hypothesis (which also covers the day tier, since
    every reservation belongs to a hypothesis within the current day window).
    """

    all_dollars: float
    hyp_dollars: float
    hyp_tokens: int
    hyp_wall_clock: float
    hyp_iterations: int


# --------------------------------------------------------------------------
# BudgetTracker Class
# --------------------------------------------------------------------------


class BudgetTracker:
    """The central governor of budget limits and cost records."""

    def __init__(
        self,
        config_path: Path | None = None,
        state_path: Path = Path("runs/_budget/state.json"),
        ledger_path: Path = Path("runs/_budget/ledger.jsonl"),
        clock: Clock | None = None,
        mock_mode: bool = False,
    ) -> None:
        logger.debug("BudgetTracker.__init__")
        # Resolve the bundled config location lazily (at call time, not import
        # time) so a FACTORY_CONFIG_DIR override and packaged/dev layout apply.
        self._config_path = config_path if config_path is not None else config_file("budget.yaml")
        self._state_path = state_path
        self._ledger_path = ledger_path
        self._clock = clock or Clock()
        self._mock_mode = mock_mode
        self._lock = threading.Lock()

        # Derive control directory relative to state_path to isolate tests
        self._control_dir = self._state_path.parent.parent / "_control"
        self._halt_sentinel = self._control_dir / "HALT_AGGREGATE_CAP"

        # Defaults in memory
        self._aggregate_dollar_cap = 500.0
        self._aggregate_used_dollars = 0.0
        self._program_halted = False

        # Daily caps
        self._day_cap_dollars = 100.0
        self._day_cap_tokens = 10_000_000
        self._day_cap_wall_clock = 86_400.0

        self._day_used_dollars = 0.0
        self._day_used_tokens = 0
        self._day_used_wall_clock = 0.0
        self._day_window_start = self._clock.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        # Spec 013 §5.4: the day window is [window_start, window_start + 24h);
        # _lazy_reset_day rolls forward once now() reaches _day_window_end.
        self._day_window_end = self._day_window_start + _DAY_WINDOW

        # Default hypothesis cap configs
        self._default_hyp_dollars = 100.0
        self._default_hyp_tokens = 2_000_000
        self._default_hyp_wall_clock = 7_200.0
        self._default_hyp_iterations = 10

        # Reservation TTL (seconds). Infrastructure config, externalized to
        # config/budget.yaml (reservation.ttl_seconds); spec 013 §4.1 default.
        self._reservation_ttl_seconds = 300.0

        # In-memory hypothesis tracking
        self._hypotheses_caps: dict[HypothesisId, HypothesisCaps] = {}
        self._hypotheses_used_dollars: dict[HypothesisId, float] = {}
        self._hypotheses_used_tokens: dict[HypothesisId, int] = {}
        self._hypotheses_used_wall_clock: dict[HypothesisId, float] = {}
        self._hypotheses_used_iterations: dict[HypothesisId, int] = {}

        # Active Reservations
        self._reservations: dict[str, Reservation] = {}

        # In-memory ledger: the authoritative running ledger (spec 013 §5.6).
        # Every record() appends here regardless of mock_mode, so breakdown_by_module
        # and close_hypothesis attribute cost from in-memory + flushed entries alike
        # (mock_mode writes nothing to disk). On load, _load_state rebuilds this from
        # the validated on-disk ledger so it stays the single source of truth.
        self._entries: list[dict[str, Any]] = []

        # (hypothesis_id, surface) pairs that already emitted a cap_warning, so the
        # 80% high-water heads-up fires at most once per surface per hypothesis.
        self._cap_warned: set[tuple[HypothesisId, str]] = set()

        self._load_config()
        self._load_state()

    def _load_config(self) -> None:
        """Loads caps from the YAML config.

        A genuinely absent config file leaves the in-code defaults in place
        (greenfield install). A config file that exists but cannot be parsed
        into valid caps is an integrity-boundary failure and raises
        ``BudgetConfigError`` — never a silent fallback to defaults.
        """
        logger.debug("_load_config() called")
        if not self._config_path.exists():
            return
        try:
            with open(self._config_path, encoding="utf-8") as f:
                data = yaml.safe_load(f)

            if not isinstance(data, dict):
                raise BudgetConfigError(
                    f"Budget config {self._config_path} did not parse to a mapping "
                    f"(got {type(data).__name__})."
                )

            p = data.get("program", {})
            self._aggregate_dollar_cap = p.get("aggregate_dollar_cap", 500.0)

            d = data.get("day", {})
            self._day_cap_dollars = d.get("dollars", 100.0)
            self._day_cap_tokens = d.get("tokens", 10_000_000)
            self._day_cap_wall_clock = d.get("wall_clock_seconds", 86_400.0)

            dh = data.get("default_hypothesis", {})
            self._default_hyp_dollars = dh.get("dollars", 100.0)
            self._default_hyp_tokens = dh.get("tokens", 2_000_000)
            self._default_hyp_wall_clock = dh.get("wall_clock_seconds", 7200.0)
            self._default_hyp_iterations = dh.get("iterations", 10)

            r = data.get("reservation", {})
            self._reservation_ttl_seconds = r.get("ttl_seconds", 300.0)
        except BudgetConfigError:
            raise
        except (yaml.YAMLError, OSError, AttributeError, TypeError, ValueError) as e:
            raise BudgetConfigError(
                f"Failed to load budget config {self._config_path}: {type(e).__name__}: {e}"
            ) from e

    def _load_state(self) -> None:
        """Loads tracker state and verifies ledger integrity."""
        logger.debug("_load_state() called")
        if self._mock_mode:
            return

        # Check sentinel
        if self._halt_sentinel.exists():
            self._program_halted = True

        if self._state_path.exists():
            # Load state JSON. A corrupt/partial snapshot could silently drop
            # accrued spend and re-open headroom — an integrity boundary, so
            # parse failures raise BudgetStateError rather than resetting to 0.
            try:
                with open(self._state_path, encoding="utf-8") as f:
                    state = json.load(f)

                if not isinstance(state, dict):
                    raise BudgetStateError(
                        f"Budget state {self._state_path} did not parse to a mapping "
                        f"(got {type(state).__name__})."
                    )

                self._program_halted = state.get("halted", False) or self._program_halted

                agg = state.get("aggregate", {})
                self._aggregate_used_dollars = agg.get("used", {}).get("dollars", 0.0)

                day_data = state.get("day", {})
                self._day_window_start = datetime.fromisoformat(day_data["window_start"])
                self._day_window_end = self._day_window_start + _DAY_WINDOW
                self._day_used_dollars = day_data.get("used", {}).get("dollars", 0.0)
                self._day_used_tokens = day_data.get("used", {}).get("tokens", 0)
                self._day_used_wall_clock = day_data.get("used", {}).get("wall_clock_seconds", 0.0)

                hyps = state.get("hypotheses", {})
                for h_id_str, h_data in hyps.items():
                    h_id = HypothesisId(h_id_str)
                    cap_data = h_data.get("cap", {})
                    self._hypotheses_caps[h_id] = HypothesisCaps(
                        dollars=cap_data.get("dollars", self._default_hyp_dollars),
                        tokens=cap_data.get("tokens", self._default_hyp_tokens),
                        wall_clock_seconds=cap_data.get(
                            "wall_clock_seconds", self._default_hyp_wall_clock
                        ),
                        iterations=cap_data.get("iterations", self._default_hyp_iterations),
                    )
                    used_data = h_data.get("used", {})
                    self._hypotheses_used_dollars[h_id] = used_data.get("dollars", 0.0)
                    self._hypotheses_used_tokens[h_id] = used_data.get("tokens", 0)
                    self._hypotheses_used_wall_clock[h_id] = used_data.get(
                        "wall_clock_seconds", 0.0
                    )
                    self._hypotheses_used_iterations[h_id] = used_data.get("iterations", 0)
            except BudgetStateError:
                raise
            except (
                json.JSONDecodeError,
                OSError,
                KeyError,
                AttributeError,
                TypeError,
                ValueError,
            ) as e:
                raise BudgetStateError(
                    f"Failed to load budget state {self._state_path}: {type(e).__name__}: {e}"
                ) from e

        # Validate ledger and rebuild the in-memory ledger (its SSOT) so a restart
        # keeps breakdown_by_module/close_hypothesis attributing past spend.
        if self._ledger_path.exists():
            try:
                rebuilt: list[dict[str, Any]] = []
                with open(self._ledger_path, encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        entry_dict = json.loads(line)
                        declared = entry_dict.get("checksum")
                        computed = self._compute_checksum(entry_dict)
                        if declared != computed:
                            raise BudgetLedgerCorrupted(
                                f"Checksum mismatch in ledger line: {declared} != {computed}"
                            )
                        rebuilt.append(entry_dict)
                self._entries = rebuilt
            except BudgetLedgerCorrupted:
                raise
            except Exception as e:
                logger.error("Error validating ledger: %s", e)

    def _compute_checksum(self, entry_dict: dict[str, Any]) -> str:
        """Computes SHA-256 checksum of a ledger entry dict."""
        payload = {k: v for k, v in entry_dict.items() if k != "checksum"}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _save_state(self) -> None:
        """Saves current state snapshot to state_path."""
        logger.debug("_save_state() called")
        if self._mock_mode:
            return

        self._state_path.parent.mkdir(parents=True, exist_ok=True)

        hyps_dump = {}
        for h_id in self._hypotheses_caps:
            caps = self._hypotheses_caps[h_id]
            hyps_dump[str(h_id)] = {
                "cap": {
                    "dollars": caps.dollars,
                    "tokens": caps.tokens,
                    "wall_clock_seconds": caps.wall_clock_seconds,
                    "iterations": caps.iterations,
                },
                "used": {
                    "dollars": self._hypotheses_used_dollars.get(h_id, 0.0),
                    "tokens": self._hypotheses_used_tokens.get(h_id, 0),
                    "wall_clock_seconds": self._hypotheses_used_wall_clock.get(h_id, 0.0),
                    "iterations": self._hypotheses_used_iterations.get(h_id, 0),
                },
            }

        payload = {
            "schema_version": 1,
            "ts": self._clock.now().isoformat(),
            "halted": self._program_halted,
            "halt_reason": "aggregate_cap_reached" if self._program_halted else None,
            "aggregate": {
                "cap": {
                    "dollars": self._aggregate_dollar_cap,
                    "tokens": 0,
                    "wall_clock_seconds": 0,
                },
                "used": {
                    "dollars": self._aggregate_used_dollars,
                    "tokens": 0,
                    "wall_clock_seconds": 0,
                },
            },
            "day": {
                "window_start": self._day_window_start.isoformat(),
                "cap": {
                    "dollars": self._day_cap_dollars,
                    "tokens": self._day_cap_tokens,
                    "wall_clock_seconds": self._day_cap_wall_clock,
                },
                "used": {
                    "dollars": self._day_used_dollars,
                    "tokens": self._day_used_tokens,
                    "wall_clock_seconds": self._day_used_wall_clock,
                },
            },
            "hypotheses": hyps_dump,
        }

        # Atomic temp-rename write
        temp_path = self._state_path.with_suffix(".tmp")
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(temp_path, self._state_path)

    def _lazy_reset_day(self) -> None:
        """Roll the daily window forward when ``now()`` has left it (spec 013 §5.4).

        The window is ``[_day_window_start, _day_window_end)`` with a fixed 24h
        width anchored at a UTC midnight. When ``now() >= _day_window_end`` the day
        totals are zeroed, ``_day_window_start`` advances to the latest UTC midnight
        ``<= now()``, ``_day_window_end`` is recomputed, and a ``day_reset`` audit
        event is emitted. Lazy by design — no background thread. MUST be called
        while holding ``self._lock``.
        """
        now = self._clock.now()
        if now < self._day_window_end:
            return
        previous_window_start = self._day_window_start
        # Latest UTC midnight <= now() becomes the new window anchor.
        self._day_window_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self._day_window_end = self._day_window_start + _DAY_WINDOW
        self._day_used_dollars = 0.0
        self._day_used_tokens = 0
        self._day_used_wall_clock = 0.0
        logger.info(
            "Daily caps reset: window advanced from %s to [%s, %s).",
            previous_window_start.isoformat(),
            self._day_window_start.isoformat(),
            self._day_window_end.isoformat(),
        )
        emit_event(
            EVENT_DAY_RESET,
            {
                "previous_window_start": previous_window_start.isoformat(),
                "window_start": self._day_window_start.isoformat(),
                "window_end": self._day_window_end.isoformat(),
            },
        )

    def _raise_exhausted(
        self,
        tier: Literal["hypothesis", "day"],
        surface: Literal["dollars", "tokens", "wall_clock", "iterations"],
        requested: float,
        remaining: float,
    ) -> Never:
        """Emit the ``cap_exhausted`` audit event, then raise ``BudgetExhausted``.

        Single chokepoint for every per-hypothesis/per-day breach so the telemetry
        emit is DRY and cannot be forgotten at a raise site (spec 013 §LOCAL DEBUG:
        every cap breach emits ``factory.budget.cap_exhausted``).
        """
        emit_event(
            EVENT_CAP_EXHAUSTED,
            {
                "tier": tier,
                "surface": surface,
                "requested": requested,
                "remaining": remaining,
            },
            level="warn",
        )
        raise BudgetExhausted(tier, surface, requested, remaining)

    def _maybe_emit_cap_warning(self, hypothesis_id: HypothesisId) -> None:
        """Emit a one-shot ``cap_warning`` per per-hypothesis surface at 80% use.

        A non-fatal early-warning signal: it never blocks (hard caps are the sole
        enforcement). Fires at most once per (hypothesis, surface) via
        ``self._cap_warned``. MUST be called while holding ``self._lock``.
        """
        h_caps = self._hypotheses_caps.get(hypothesis_id)
        if h_caps is None:
            return
        surfaces: tuple[tuple[str, float, float], ...] = (
            ("dollars", self._hypotheses_used_dollars.get(hypothesis_id, 0.0), h_caps.dollars),
            ("tokens", self._hypotheses_used_tokens.get(hypothesis_id, 0), h_caps.tokens),
            (
                "wall_clock",
                self._hypotheses_used_wall_clock.get(hypothesis_id, 0.0),
                h_caps.wall_clock_seconds,
            ),
        )
        for surface, used, cap in surfaces:
            key = (hypothesis_id, surface)
            if cap <= 0 or key in self._cap_warned:
                continue
            if used >= cap * _CAP_WARNING_FRACTION:
                self._cap_warned.add(key)
                emit_event(
                    EVENT_CAP_WARNING,
                    {
                        "tier": "hypothesis",
                        "surface": surface,
                        "used": used,
                        "cap": cap,
                        "fraction": _CAP_WARNING_FRACTION,
                    },
                    level="warn",
                )

    def _prune_expired_reservations(self) -> None:
        """Drops reservations whose TTL has elapsed so they stop holding headroom.

        A reservation that expires without commit/cancel is presumed crashed
        (spec 013 §6); its held estimate is released here. MUST be called while
        holding ``self._lock``.
        """
        now = self._clock.now()
        expired = [r_id for r_id, res in self._reservations.items() if now >= res.expires_at]
        for r_id in expired:
            logger.info("Reservation %s expired (TTL elapsed); releasing held estimate.", r_id)
            del self._reservations[r_id]

    def _held_estimates(self, hypothesis_id: HypothesisId) -> _HeldEstimates:
        """Sums the estimates of all active reservations (the reserved pool).

        Returns program-wide held dollars (every active reservation) and the
        held dollars/tokens/wall-clock/iterations scoped to ``hypothesis_id``.
        The ``_reservations`` table is the single source of truth for held
        headroom, so this is computed on demand rather than via a parallel
        accumulator that could drift. MUST be called while holding ``self._lock``.
        """
        all_dollars = 0.0
        hyp_dollars = 0.0
        hyp_tokens = 0
        hyp_wall_clock = 0.0
        hyp_iterations = 0
        for res in self._reservations.values():
            all_dollars += res.estimated_cost_usd
            if res.hypothesis_id == hypothesis_id:
                hyp_dollars += res.estimated_cost_usd
                hyp_tokens += res.estimated_tokens
                hyp_wall_clock += res.estimated_wall_clock_seconds
                hyp_iterations += res.estimated_iterations
        return _HeldEstimates(
            all_dollars=all_dollars,
            hyp_dollars=hyp_dollars,
            hyp_tokens=hyp_tokens,
            hyp_wall_clock=hyp_wall_clock,
            hyp_iterations=hyp_iterations,
        )

    def open_hypothesis(
        self,
        hypothesis_id: HypothesisId,
        caps: HypothesisCaps | None = None,
    ) -> Budget:
        """Allocates budget caps for a new hypothesis."""
        logger.debug("open_hypothesis(id=%s)", hypothesis_id)
        with self._lock:
            resolved_caps = caps or HypothesisCaps(
                dollars=self._default_hyp_dollars,
                tokens=self._default_hyp_tokens,
                wall_clock_seconds=self._default_hyp_wall_clock,
                iterations=self._default_hyp_iterations,
            )
            self._hypotheses_caps[hypothesis_id] = resolved_caps
            self._hypotheses_used_dollars[hypothesis_id] = 0.0
            self._hypotheses_used_tokens[hypothesis_id] = 0
            self._hypotheses_used_wall_clock[hypothesis_id] = 0.0
            self._hypotheses_used_iterations[hypothesis_id] = 0
            self._save_state()

            # Create core Budget Pydantic artifact

            # Compute a dummy provenance hash to satisfy model validation
            temp_b = Budget(
                artifact_type="Budget",
                created_at=self._clock.now(),
                provenance_hash="0" * 64,
                parent_hashes=(),
                hypothesis_id=hypothesis_id,
                dollar_cap=resolved_caps.dollars,
                wall_clock_cap_seconds=resolved_caps.wall_clock_seconds,
                token_cap=resolved_caps.tokens,
                iteration_cap=resolved_caps.iterations,
                running_ledger=(),
            )
            return temp_b.model_copy(update={"provenance_hash": temp_b.compute_hash()})

    def check_and_deduct(
        self,
        hypothesis_id: HypothesisId,
        module: str,
        estimated_cost_usd: float,
        estimated_tokens: int = 0,
        estimated_wall_clock_seconds: float = 0.0,
        estimated_iterations: int = 0,
        description: str = "",
    ) -> Reservation:
        """Atomically check all three tiers and hold the estimate as a reservation.

        Available headroom is cap minus recorded spend minus the estimates of all
        active reservations. If this estimate fits on every tier, a Reservation is
        registered (holding the estimate against subsequent checks until commit,
        cancel, or TTL expiry) and returned; otherwise the first breaching tier
        raises ``BudgetExhausted`` (per-hypothesis/day) or ``AggregateCapTriggered``
        (program aggregate). The caller MUST ``commit`` or ``cancel`` the result.
        """
        logger.debug(
            "check_and_deduct(hypothesis_id=%s, estimated_cost_usd=%f, description=%s)",
            hypothesis_id,
            estimated_cost_usd,
            description,
        )
        with self._lock:
            self._lazy_reset_day()
            self._prune_expired_reservations()

            # Headroom is consumed by both recorded spend AND outstanding
            # reservations (the held pool). Including the held pool in every
            # comparison is what prevents two concurrent callers from each
            # passing the check against the same headroom and jointly breaching
            # the cap (spec 013 §5.2). Computed under the lock from the
            # reservation table (its single source of truth).
            held = self._held_estimates(hypothesis_id)

            # 1. Check aggregate halt
            if self._program_halted or self._halt_sentinel.exists():
                raise AggregateCapTriggered("Program halted: aggregate cap sentinel active.")

            # 2. Check aggregate dollar cap (recorded + held + this estimate)
            agg_committed = self._aggregate_used_dollars + held.all_dollars + estimated_cost_usd
            if agg_committed > self._aggregate_dollar_cap:
                self.halt_program("aggregate_cap_reached")
                raise AggregateCapTriggered("Breached aggregate dollar cap.")

            # 3. Check daily caps (recorded + held + this estimate)
            day_committed_dollars = (
                self._day_used_dollars + held.hyp_dollars + estimated_cost_usd
            )
            if day_committed_dollars > self._day_cap_dollars:
                self._raise_exhausted(
                    "day",
                    "dollars",
                    estimated_cost_usd,
                    self._day_cap_dollars - self._day_used_dollars - held.hyp_dollars,
                )
            if self._day_used_tokens + held.hyp_tokens + estimated_tokens > self._day_cap_tokens:
                self._raise_exhausted(
                    "day",
                    "tokens",
                    estimated_tokens,
                    self._day_cap_tokens - self._day_used_tokens - held.hyp_tokens,
                )
            day_committed_wall_clock = (
                self._day_used_wall_clock + held.hyp_wall_clock + estimated_wall_clock_seconds
            )
            if day_committed_wall_clock > self._day_cap_wall_clock:
                self._raise_exhausted(
                    "day",
                    "wall_clock",
                    estimated_wall_clock_seconds,
                    self._day_cap_wall_clock - self._day_used_wall_clock - held.hyp_wall_clock,
                )

            # 4. Check hypothesis caps (recorded + held + this estimate)
            h_caps = self._hypotheses_caps.get(hypothesis_id)
            if h_caps:
                h_used_dollars = self._hypotheses_used_dollars.get(hypothesis_id, 0.0)
                h_used_tokens = self._hypotheses_used_tokens.get(hypothesis_id, 0)
                h_used_wall_clock = self._hypotheses_used_wall_clock.get(hypothesis_id, 0.0)
                h_used_iterations = self._hypotheses_used_iterations.get(hypothesis_id, 0)

                if h_used_dollars + held.hyp_dollars + estimated_cost_usd > h_caps.dollars:
                    self._raise_exhausted(
                        "hypothesis",
                        "dollars",
                        estimated_cost_usd,
                        h_caps.dollars - h_used_dollars - held.hyp_dollars,
                    )
                if h_used_tokens + held.hyp_tokens + estimated_tokens > h_caps.tokens:
                    self._raise_exhausted(
                        "hypothesis",
                        "tokens",
                        estimated_tokens,
                        h_caps.tokens - h_used_tokens - held.hyp_tokens,
                    )
                if (
                    h_used_wall_clock + held.hyp_wall_clock + estimated_wall_clock_seconds
                    > h_caps.wall_clock_seconds
                ):
                    self._raise_exhausted(
                        "hypothesis",
                        "wall_clock",
                        estimated_wall_clock_seconds,
                        h_caps.wall_clock_seconds - h_used_wall_clock - held.hyp_wall_clock,
                    )
                if (
                    h_used_iterations + held.hyp_iterations + estimated_iterations
                    > h_caps.iterations
                ):
                    self._raise_exhausted(
                        "hypothesis",
                        "iterations",
                        estimated_iterations,
                        h_caps.iterations - h_used_iterations - held.hyp_iterations,
                    )

            # All tiers have headroom: hold the estimate by registering the
            # reservation. It now counts against subsequent checks until it is
            # committed, cancelled, or expires after its TTL.
            res_id = str(uuid.uuid4())
            res = Reservation(
                reservation_id=res_id,
                hypothesis_id=hypothesis_id,
                module=module,
                estimated_cost_usd=estimated_cost_usd,
                estimated_tokens=estimated_tokens,
                estimated_wall_clock_seconds=estimated_wall_clock_seconds,
                estimated_iterations=estimated_iterations,
                expires_at=self._clock.now() + timedelta(seconds=self._reservation_ttl_seconds),
                tracker=self,
            )
            self._reservations[res_id] = res
            return res

    def _release_reservation(self, reservation_id: str) -> None:
        """Releases/cancels a reservation."""
        with self._lock:
            self._reservations.pop(reservation_id, None)

    def record(
        self,
        hypothesis_id: HypothesisId,
        module: str,
        cost_usd: float,
        tokens: int,
        wall_clock_seconds: float,
        description: str,
        reservation: Reservation | None = None,
    ) -> BudgetLedgerEntry:
        """Records actual spend and flushes to disk.

        When a ``reservation`` is supplied (the commit path), the held estimate
        is released and the actual numbers replace it in the running totals. A
        reservation whose TTL has elapsed (or that was already released) is
        rejected with ``ReservationExpired`` — its headroom is presumed freed,
        so committing stale actuals against it is not allowed.
        """
        logger.debug("record(hypothesis_id=%s, cost_usd=%f)", hypothesis_id, cost_usd)
        with self._lock:
            self._lazy_reset_day()

            # Release the held estimate on commit; reject stale reservations.
            if reservation is not None:
                self._prune_expired_reservations()
                if self._reservations.pop(reservation.reservation_id, None) is None:
                    raise ReservationExpired(
                        f"Reservation {reservation.reservation_id} is no longer active "
                        f"(expired or already released); cannot commit actual spend."
                    )

            # Update running totals
            self._aggregate_used_dollars += cost_usd
            self._day_used_dollars += cost_usd
            self._day_used_tokens += tokens
            self._day_used_wall_clock += wall_clock_seconds

            if hypothesis_id in self._hypotheses_caps:
                self._hypotheses_used_dollars[hypothesis_id] = (
                    self._hypotheses_used_dollars.get(hypothesis_id, 0.0) + cost_usd
                )
                self._hypotheses_used_tokens[hypothesis_id] = (
                    self._hypotheses_used_tokens.get(hypothesis_id, 0) + tokens
                )
                self._hypotheses_used_wall_clock[hypothesis_id] = (
                    self._hypotheses_used_wall_clock.get(hypothesis_id, 0.0) + wall_clock_seconds
                )

            # Trigger aggregate halt if exceeded
            if self._aggregate_used_dollars > self._aggregate_dollar_cap:
                self.halt_program("aggregate_cap_reached")

            # Persist ledger entry
            entry_dict = {
                "ledger_entry_id": str(uuid.uuid4()),
                "ts": self._clock.now().isoformat(),
                "hypothesis_id": str(hypothesis_id),
                "module": module,
                "cost_usd": cost_usd,
                "tokens": tokens,
                "wall_clock_seconds": wall_clock_seconds,
                "description": description,
            }
            entry_dict["checksum"] = self._compute_checksum(entry_dict)

            # Append to the in-memory ledger (SSOT for attribution) unconditionally;
            # mock_mode keeps full in-memory accounting while writing nothing to disk.
            self._entries.append(entry_dict)

            if not self._mock_mode:
                self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._ledger_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry_dict) + "\n")
                    f.flush()

                self._save_state()

            # Non-fatal early heads-up once a per-hypothesis surface crosses 80%.
            self._maybe_emit_cap_warning(hypothesis_id)

            # Return a pydantic budget ledger entry
            temp_ble = BudgetLedgerEntry(
                ts=self._clock.now(),
                module=module,
                cost_usd=cost_usd,
                tokens=tokens,
                description=description,
            )
            return temp_ble

    def record_iteration(
        self,
        hypothesis_id: HypothesisId,
        module: str = "genver",
    ) -> None:
        """Increments the iteration counter for a hypothesis."""
        logger.debug("record_iteration(hypothesis_id=%s, module=%s)", hypothesis_id, module)
        with self._lock:
            h_caps = self._hypotheses_caps.get(hypothesis_id)
            if h_caps:
                used = self._hypotheses_used_iterations.get(hypothesis_id, 0)
                if used + 1 > h_caps.iterations:
                    self._raise_exhausted("hypothesis", "iterations", 1, h_caps.iterations - used)
                self._hypotheses_used_iterations[hypothesis_id] = used + 1
                self._save_state()

    def remaining(self, hypothesis_id: HypothesisId) -> RemainingBudget:
        """Returns the remaining budget space."""
        logger.debug("remaining(hypothesis_id=%s)", hypothesis_id)
        with self._lock:
            self._lazy_reset_day()

            # Hypothesis remaining
            h_caps = self._hypotheses_caps.get(
                hypothesis_id,
                HypothesisCaps(
                    self._default_hyp_dollars,
                    self._default_hyp_tokens,
                    self._default_hyp_wall_clock,
                    self._default_hyp_iterations,
                ),
            )
            h_used_dollars = self._hypotheses_used_dollars.get(hypothesis_id, 0.0)
            h_used_tokens = self._hypotheses_used_tokens.get(hypothesis_id, 0)
            h_used_wall_clock = self._hypotheses_used_wall_clock.get(hypothesis_id, 0.0)
            h_used_iterations = self._hypotheses_used_iterations.get(hypothesis_id, 0)

            hyp_rem = HypothesisCaps(
                dollars=max(0.0, h_caps.dollars - h_used_dollars),
                tokens=max(0, h_caps.tokens - h_used_tokens),
                wall_clock_seconds=max(0.0, h_caps.wall_clock_seconds - h_used_wall_clock),
                iterations=max(0, h_caps.iterations - h_used_iterations),
            )

            # Day remaining
            day_rem = TimeWindowCaps(
                dollars=max(0.0, self._day_cap_dollars - self._day_used_dollars),
                tokens=max(0, self._day_cap_tokens - self._day_used_tokens),
                wall_clock_seconds=max(0.0, self._day_cap_wall_clock - self._day_used_wall_clock),
            )

            # Aggregate remaining
            agg_rem = TimeWindowCaps(
                dollars=max(0.0, self._aggregate_dollar_cap - self._aggregate_used_dollars),
                tokens=999999999,  # no aggregate tokens cap by default
                wall_clock_seconds=999999999,
            )

            return RemainingBudget(hypothesis=hyp_rem, day=day_rem, aggregate=agg_rem)

    def set_cap(
        self,
        *,
        aggregate_usd: float | None = None,
        daily_usd: float | None = None,
        per_hypothesis_usd: float | None = None,
        hypothesis_id: HypothesisId | None = None,
        clear_halt: bool = False,
    ) -> None:
        """Modifies caps and handles program resumption.

        Integrity guard (spec 013 §4.1): an operator "may not silently raise"
        the per-hypothesis dollar cap above the aggregate dollar cap. A per-hyp
        cap above the aggregate is meaningless — the aggregate tier always trips
        first — so it almost always signals a mistake (e.g. raising per-hyp to
        ``$1500`` while the aggregate is still ``$500``). It is rejected LOUDLY
        with ``BudgetConfigError`` naming both values. The comparison is made
        against the *effective post-call* aggregate: an ``aggregate_usd`` set in
        this same call is applied first, so ``set_cap(aggregate_usd=2000,
        per_hypothesis_usd=1500)`` is accepted in a single call. This is the
        guard that makes a ">$1k per-hypothesis" run coherent: to raise per-hyp
        to ``$1000+`` an operator must first raise the aggregate to at least that.
        """
        logger.info("set_cap")
        with self._lock:
            # Apply the aggregate first so the per-hyp guard below validates
            # against the post-call aggregate, then reject an out-of-bounds
            # per-hyp cap BEFORE mutating any per-hyp state (fail-closed: no
            # partial application on the integrity boundary).
            if aggregate_usd is not None:
                self._aggregate_dollar_cap = aggregate_usd
            if per_hypothesis_usd is not None and per_hypothesis_usd > self._aggregate_dollar_cap:
                raise BudgetConfigError(
                    "Refusing to set per-hypothesis dollar cap "
                    f"${per_hypothesis_usd:g} above the aggregate dollar cap "
                    f"${self._aggregate_dollar_cap:g}: the aggregate tier would "
                    "trip first, making the per-hypothesis cap silently "
                    "meaningless. Raise the aggregate cap to at least "
                    f"${per_hypothesis_usd:g} first (set both in one set_cap call "
                    "via aggregate_usd= if intentional)."
                )
            if daily_usd is not None:
                self._day_cap_dollars = daily_usd
            if per_hypothesis_usd is not None:
                self._default_hyp_dollars = per_hypothesis_usd
                if hypothesis_id and hypothesis_id in self._hypotheses_caps:
                    c = self._hypotheses_caps[hypothesis_id]
                    self._hypotheses_caps[hypothesis_id] = HypothesisCaps(
                        dollars=per_hypothesis_usd,
                        tokens=c.tokens,
                        wall_clock_seconds=c.wall_clock_seconds,
                        iterations=c.iterations,
                    )

            if clear_halt:
                self._program_halted = False
                if self._halt_sentinel.exists():
                    try:
                        self._halt_sentinel.unlink()
                    except Exception as e:
                        logger.error("Failed to delete halt sentinel file: %s", e)
            self._save_state()

    def breakdown_by_module(
        self,
        window: tuple[datetime, datetime] | None = None,
    ) -> CostBreakdown:
        """Attribute cost by module over a window (spec 013 §5.6).

        Reads the in-memory ledger (``self._entries``), which is the single source
        of truth: it holds every recorded entry — those already flushed to disk AND
        in-flight unflushed ones — and is the only ledger in ``mock_mode`` (nothing
        is written to disk there). Earlier this scanned only the on-disk file, so a
        ``mock_mode`` tracker always reported an empty breakdown. Snapshotted under
        the lock so a concurrent ``record()`` append cannot mutate the list mid-scan.
        """
        logger.debug("breakdown_by_module")
        with self._lock:
            entries = list(self._entries)

        by_module: dict[str, float] = {}
        total = 0.0
        for entry in entries:
            ts = datetime.fromisoformat(entry["ts"])
            if window and not (window[0] <= ts <= window[1]):
                continue
            mod = entry["module"]
            cost = entry["cost_usd"]
            by_module[mod] = by_module.get(mod, 0.0) + cost
            total += cost

        return CostBreakdown(
            window=window or (datetime.min, datetime.max),
            by_module=by_module,
            total_usd=total,
        )

    def close_hypothesis(
        self,
        hypothesis_id: HypothesisId,
        terminal_status: Literal["passed", "falsified", "intractable", "inconclusive"],
    ) -> Budget:
        """Closes a hypothesis and outputs the immutable Budget artifact."""
        logger.info("close_hypothesis(id=%s, terminal_status=%s)", hypothesis_id, terminal_status)
        with self._lock:
            self._save_state()
            h_caps = self._hypotheses_caps.get(
                hypothesis_id,
                HypothesisCaps(
                    self._default_hyp_dollars,
                    self._default_hyp_tokens,
                    self._default_hyp_wall_clock,
                    self._default_hyp_iterations,
                ),
            )

            # Build the running ledger from the in-memory ledger (SSOT): it holds
            # every recorded entry whether or not it has been flushed, and is the
            # only ledger in mock_mode. (Already under self._lock here.)
            ledger_entries = [
                BudgetLedgerEntry(
                    ts=datetime.fromisoformat(e["ts"]),
                    module=e["module"],
                    cost_usd=e["cost_usd"],
                    tokens=e["tokens"],
                    description=e["description"],
                )
                for e in self._entries
                if e.get("hypothesis_id") == str(hypothesis_id)
            ]

            temp_b = Budget(
                artifact_type="Budget",
                created_at=self._clock.now(),
                provenance_hash="0" * 64,
                parent_hashes=(),
                hypothesis_id=hypothesis_id,
                dollar_cap=h_caps.dollars,
                wall_clock_cap_seconds=h_caps.wall_clock_seconds,
                token_cap=h_caps.tokens,
                iteration_cap=h_caps.iterations,
                running_ledger=tuple(ledger_entries),
            )
            return temp_b.model_copy(update={"provenance_hash": temp_b.compute_hash()})

    def halt_program(self, reason: str) -> None:
        """Trip the aggregate kill switch (spec 013 §5.5).

        Flips the in-process flag, writes the sentinel file, and emits the
        ``aggregate_halt`` audit event. Idempotent: the sentinel write and event
        emit only happen on the transition into the halted state, so a re-check
        that calls ``halt_program`` again does not re-page the operator.
        """
        logger.info("halt_program(reason=%s)", reason)
        if self._program_halted:
            return
        self._program_halted = True
        if not self._mock_mode:
            self._control_dir.mkdir(parents=True, exist_ok=True)
            with open(self._halt_sentinel, "w", encoding="utf-8") as f:
                f.write(f"HALTED: {reason} at {self._clock.now().isoformat()}\n")
        emit_event(
            EVENT_AGGREGATE_HALT,
            {
                "reason": reason,
                "aggregate_used_dollars": self._aggregate_used_dollars,
                "aggregate_dollar_cap": self._aggregate_dollar_cap,
            },
            level="error",
        )
