# process_registry.py — lifecycle owner for spawned live-run subprocesses.
#
# POST /api/start launches the live state machine OUT OF PROCESS (a detached
# `python -m factory.operator start ...`). Before this module the Popen handle was
# discarded: no PID was tracked, the "already running" check was a TOCTOU glob
# scan (two near-simultaneous POSTs could both pass and double-launch into the
# same workspace), finished children were never reaped, and a server restart /
# `docker stop` orphaned an in-flight, budget-spending run.
#
# This module is the single source of truth for that lifecycle:
#   * Single-flight launch — an OS-level O_EXCL lockfile makes "is a run already
#     active?" atomic (acquire-or-fail), so concurrent launches cannot race.
#   * Registry — each launched run (PID + cycle_id + start time) is recorded both
#     in-process (for this server to reap/terminate) and on disk in the lockfile
#     (so a *restarted* server reconciles a still-running prior child instead of
#     orphaning it).
#   * Reaping — finished children are polled non-blockingly; a dead recorded PID
#     releases the lock so the next launch can proceed.
#   * Shutdown — terminate_all() SIGTERMs the run's process group (the session
#     leader created by start_new_session=True), waits, then SIGKILLs — wired to
#     the FastAPI lifespan so `docker stop` drains rather than orphans the run.
#
# The spawn itself is injected (`Spawner`) so tests exercise single-flight and
# reaping without launching a real budget-spending process.

from __future__ import annotations

import errno
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("factory.operator.process_registry")

# Subtree under runs/ holding operator process-lifecycle state. The "_" prefix
# keeps it out of the cycle scanners (_iter_cycle_dirs ignores "_"-prefixed dirs),
# so the lockfile is never mistaken for a research cycle.
_OPERATOR_DIRNAME = "_operator"
# Exclusive single-flight lock + run record. Holding this file (created O_EXCL)
# IS the "a run is active" assertion; its JSON body records the running PID so a
# fresh server can tell a live prior child from a stale leftover.
_LOCKFILE_NAME = "run.lock"

# Graceful-drain budget on shutdown: SIGTERM the process group, give the run this
# long to exit, then SIGKILL the stragglers. Bounded so `docker stop` (default 10s
# grace) is not exceeded by the operator's own drain.
_TERMINATE_GRACE_SECONDS = 5.0
_TERMINATE_POLL_SECONDS = 0.1


class RunAlreadyActive(RuntimeError):
    """Raised when a launch is attempted while a run already holds the lock.

    Single-flight integrity boundary: the OS rejected the exclusive lock create
    (or a live recorded PID still owns it), so launching would double-spend into
    one workspace. The caller maps this to an ``already_running`` response.
    """

    def __init__(self, active_cycle_id: str) -> None:
        super().__init__(f"A run is already active ({active_cycle_id}).")
        self.active_cycle_id = active_cycle_id


@dataclass(frozen=True, slots=True)
class LaunchedRun:
    """An out-of-process run this operator launched (or adopted from disk)."""

    cycle_id: str
    pid: int
    started_at: datetime


# A spawner returns the OS pid of a detached run launched from ``cmd`` with its
# stdout/stderr pointed at ``log_path``. Injectable so tests stub the real Popen.
Spawner = Callable[[Sequence[str], Path], int]


def _default_spawner(cmd: Sequence[str], log_path: Path) -> int:
    """Spawn a detached run subprocess and return its pid (the real launch path)."""
    with open(log_path, "w", encoding="utf-8") as logf:
        # Detached session so the run survives independently of the HTTP server;
        # start_new_session makes the child a process-group leader we can signal
        # as a group on shutdown.
        proc = subprocess.Popen(  # noqa: S603 — fixed argv, shell=False
            list(cmd),
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return proc.pid


def _pid_is_alive(pid: int) -> bool:
    """Return True if ``pid`` names a live process this user may signal.

    ``os.kill(pid, 0)`` sends no signal but performs the existence/permission
    check. ESRCH -> the process is gone (reapable); EPERM -> it exists but is
    owned by another user (still alive, conservatively True).
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        raise
    return True


class ProcessRegistry:
    """Single-flight launcher + lifecycle registry for live-run subprocesses.

    Thread-safe (a lock guards the in-process record and the lockfile dance) so
    concurrent ``POST /api/start`` requests served on different worker threads
    cannot both win the single-flight. One instance per runs_dir is held as a
    process-global by ``get_registry``.
    """

    def __init__(self, runs_dir: Path, *, spawner: Spawner = _default_spawner) -> None:
        self._runs_dir = runs_dir
        self._spawner = spawner
        self._lock = threading.Lock()
        # The runs this *process* launched, keyed by pid, for reap/terminate.
        self._runs: dict[int, LaunchedRun] = {}

    @property
    def _lockfile(self) -> Path:
        return self._runs_dir / _OPERATOR_DIRNAME / _LOCKFILE_NAME

    def _read_lock_record(self) -> LaunchedRun | None:
        """Parse the on-disk lock record, or None if absent/torn."""
        try:
            raw = self._lockfile.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Unable to read run lockfile %s: %s", self._lockfile, exc)
            return None
        try:
            data = json.loads(raw)
            return LaunchedRun(
                cycle_id=str(data["cycle_id"]),
                pid=int(data["pid"]),
                started_at=datetime.fromisoformat(str(data["started_at"])),
            )
        except (ValueError, KeyError) as exc:
            logger.warning("Ignoring malformed run lockfile %s: %s", self._lockfile, exc)
            return None

    def _clear_lock(self) -> None:
        """Remove the lockfile (best effort); a missing file is already cleared."""
        try:
            self._lockfile.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Unable to clear run lockfile %s: %s", self._lockfile, exc)

    def active_run(self) -> LaunchedRun | None:
        """Return the currently-active run, reaping a finished/dead one first.

        Reconciliation (single source of truth for "is a run active?"):
        the lockfile is authoritative. If its recorded PID is dead the run has
        finished or was orphaned and is reaped (lock cleared, in-process record
        dropped) so the next launch can proceed; if alive, that run is active.
        """
        with self._lock:
            return self._reconcile_locked()

    def _reconcile_locked(self) -> LaunchedRun | None:
        """Lock-held core of ``active_run``; caller must hold ``self._lock``."""
        record = self._read_lock_record()
        if record is None:
            self._runs.clear()
            return None
        # Reap our own finished child if we launched it (release the OS zombie).
        if record.pid in self._runs:
            self._poll_child(record.pid)
        if not _pid_is_alive(record.pid):
            logger.info(
                "Reaping finished run %s (pid=%d); releasing lock",
                record.cycle_id,
                record.pid,
            )
            self._clear_lock()
            self._runs.pop(record.pid, None)
            return None
        return record

    def _poll_child(self, pid: int) -> None:
        """Non-blockingly reap a child we launched, if it has exited.

        Only children spawned by *this* process can be waited on; ``os.waitpid``
        with WNOHANG releases the zombie without blocking. A child that is still
        running, or one we did not launch (ECHILD), is left untouched.
        """
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        except OSError as exc:
            logger.warning("waitpid(%d) failed: %s", pid, exc)
            return
        if reaped == pid:
            self._runs.pop(pid, None)

    def launch(self, *, cycle_id: str, cmd: Sequence[str]) -> LaunchedRun:
        """Atomically single-flight launch a run; record it; return the handle.

        Acquires the exclusive lockfile (O_CREAT|O_EXCL) BEFORE spawning, so two
        concurrent callers cannot both launch — the loser sees ``RunAlreadyActive``.
        A stale lock (recorded PID dead) is reconciled and retried once. On a spawn
        failure the lock is released so the next attempt is not wedged.

        Raises:
            RunAlreadyActive: a live run already holds the single-flight lock.
        """
        with self._lock:
            existing = self._reconcile_locked()
            if existing is not None:
                raise RunAlreadyActive(existing.cycle_id)

            operator_dir = self._runs_dir / _OPERATOR_DIRNAME
            operator_dir.mkdir(parents=True, exist_ok=True)
            started_at = datetime.now(UTC)
            try:
                # O_EXCL is the atomic single-flight gate: it fails if any other
                # caller created the lock between our reconcile and here.
                fd = os.open(self._lockfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError as exc:
                # Lost the race after reconcile said clear; another launch won.
                record = self._read_lock_record()
                active = record.cycle_id if record is not None else cycle_id
                raise RunAlreadyActive(active) from exc

            log_path = operator_dir / (
                "start_" + started_at.strftime("%Y%m%dT%H%M%S_%f") + ".out"
            )
            try:
                pid = self._spawner(cmd, log_path)
            except BaseException:
                # Spawn failed: do not leave a lock with no process behind it.
                os.close(fd)
                self._clear_lock()
                raise

            run = LaunchedRun(cycle_id=cycle_id, pid=pid, started_at=started_at)
            payload = json.dumps(
                {
                    "cycle_id": run.cycle_id,
                    "pid": run.pid,
                    "started_at": run.started_at.isoformat(),
                }
            )
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
            os.close(fd)
            self._runs[pid] = run
            logger.info("Launched run %s (pid=%d, log=%s)", cycle_id, pid, log_path)
            return run

    def terminate_all(self, *, grace_seconds: float = _TERMINATE_GRACE_SECONDS) -> None:
        """Terminate every run this operator launched, draining gracefully.

        Wired to the FastAPI lifespan shutdown so ``docker stop`` signals the run
        instead of orphaning it: SIGTERM the process group (negative pid targets
        the session leader created by start_new_session), wait up to
        ``grace_seconds``, then SIGKILL any straggler. The lock is cleared once no
        tracked run remains alive.
        """
        with self._lock:
            runs = list(self._runs.values())
            if not runs:
                # Nothing this process launched; if the lock points at a dead PID,
                # reconcile clears it (a live foreign run is left for its owner).
                self._reconcile_locked()
                return
            for run in runs:
                self._signal_group(run, signal.SIGTERM)
            deadline = time.monotonic() + grace_seconds
            while time.monotonic() < deadline:
                for run in runs:
                    self._poll_child(run.pid)
                if not any(_pid_is_alive(run.pid) for run in runs):
                    break
                time.sleep(_TERMINATE_POLL_SECONDS)
            for run in runs:
                if _pid_is_alive(run.pid):
                    logger.warning(
                        "Run %s (pid=%d) did not exit on SIGTERM; sending SIGKILL",
                        run.cycle_id,
                        run.pid,
                    )
                    self._signal_group(run, signal.SIGKILL)
                self._poll_child(run.pid)
                self._runs.pop(run.pid, None)
            self._clear_lock()

    def _signal_group(self, run: LaunchedRun, sig: signal.Signals) -> None:
        """Signal the run's process group (session leader); tolerate a gone group."""
        try:
            os.killpg(os.getpgid(run.pid), sig)
        except ProcessLookupError:
            return
        except OSError as exc:
            logger.warning(
                "Failed to signal run %s (pid=%d) with %s: %s",
                run.cycle_id,
                run.pid,
                sig.name,
                exc,
            )


# Process-global registry, one per runs_dir. POST /api/start and the lifespan
# shutdown must share the SAME instance (the in-process record of launched PIDs
# only lives here), so it is memoized by resolved runs_dir.
_REGISTRIES: dict[Path, ProcessRegistry] = {}
_REGISTRIES_LOCK = threading.Lock()


def get_registry(runs_dir: Path) -> ProcessRegistry:
    """Return the process-global ProcessRegistry for ``runs_dir`` (memoized)."""
    key = runs_dir.resolve()
    with _REGISTRIES_LOCK:
        registry = _REGISTRIES.get(key)
        if registry is None:
            registry = ProcessRegistry(key)
            _REGISTRIES[key] = registry
        return registry


def build_run_command(*, seed: str, cycles: int, cycle_id: str) -> list[str]:
    """The argv that launches one detached live run (fixed tokens, shell=False)."""
    return [
        sys.executable,
        "-m",
        "factory.operator",
        "start",
        "--seed",
        seed,
        "--cycles",
        str(cycles),
        "--cycle-id",
        cycle_id,
    ]
