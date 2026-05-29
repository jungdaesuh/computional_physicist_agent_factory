"""Subprocess execution backend: runs the solver out-of-process via the genver sandbox.

This backend REUSES the genver sandbox (``factory.genver.sandbox.run_in_sandbox``)
import-only — it never forks genver's LLM code-gen path. It writes a small
stdlib+numpy/scipy driver into ``sandbox_dir`` that loads the (first-party) solver
module by absolute file path, calls it with the tier config + seed, and writes the
solver's JSON-serialisable values to ``sandbox_dir/out/result.json``. The parent
then parses that JSON into a :class:`RawSolverOutput`.

The driver runs under the TRUSTED-solver import allowlist
(``config/adapter_sandbox_imports.yaml``), which is a separate file from the genver
code-gen allowlist (see that file's header for the security-boundary rationale).
``SandboxResult.ok`` + parsed ``/out`` JSON -> ``RawSolverOutput``; any
timeout/oom/policy/harden failure -> ``AdapterRuntimeFailure`` (LOUD).
"""

from __future__ import annotations

import importlib.util
import json
import time
from collections.abc import Mapping
from pathlib import Path

from factory.adapter.errors import AdapterRuntimeFailure
from factory.adapter.execution.backend import (
    ExecutionBackend,
    ExecutionMode,
    RawSolverOutput,
    SolverBlueprint,
)
from factory.adapter.execution.provenance import content_hash
from factory.adapter.execution.resolve import _SOLVER_PACKAGE_PREFIX
from factory.genver.sandbox import detect_isolation_level, run_in_sandbox
from factory.genver.types import SandboxLimits, SandboxResult

# Repo-relative path to the TRUSTED-solver allowlist. Resolved against the repo
# root: subprocess.py -> execution/ -> adapter/ -> factory/ -> repo root.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_ADAPTER_ALLOWLIST_PATH = _REPO_ROOT / "config" / "adapter_sandbox_imports.yaml"

# Conservative defaults for the trusted solver child; a manifest's SubprocessRecipe
# overrides these via the limits passed to ``run``.
_DEFAULT_LIMITS = SandboxLimits(
    cpu_seconds=60,
    address_space_bytes=2 * 1024 * 1024 * 1024,
    file_size_bytes=64 * 1024 * 1024,
    open_files=256,
    max_processes=64,
    wall_clock_seconds=120.0,
    output_byte_cap=1 * 1024 * 1024,
)

_OUT_RELPATH = "out"
_RESULT_FILENAME = "result.json"


def _entrypoint_module_origin(entrypoint: str) -> Path:
    """Resolve a ``module:callable`` entrypoint to the module's file origin.

    Enforces the first-party solver-package prefix in-backend (defense in depth:
    InProcessBackend enforces the same guarantee via ``resolve_solver``), so a
    blueprint pointing outside ``factory.adapter.solvers.`` is rejected LOUD before
    the sandbox child ever loads it by file path.
    """
    module_path = entrypoint.partition(":")[0]
    if not module_path.startswith(_SOLVER_PACKAGE_PREFIX):
        raise AdapterRuntimeFailure(
            f"solver entrypoint {entrypoint!r} is outside {_SOLVER_PACKAGE_PREFIX!r}"
        )
    spec = importlib.util.find_spec(module_path)
    if spec is None or spec.origin is None:
        raise AdapterRuntimeFailure(f"cannot locate solver module for {entrypoint!r}")
    return Path(spec.origin)


def _driver_source(
    solver_path: Path, support_path: Path, attribute: str, config_json: str, seed: int
) -> str:
    """Return the driver the sandbox child executes.

    Pre-warms the scipy subpackages the solvers use (their lazy import closure must
    be cached before the genver deny-finder vetoes a NEW top-level import), then
    pre-injects the shared ``support`` module under its dotted name by file path so
    the solver's ``from factory.adapter.solvers.support import ...`` resolves from
    ``sys.modules`` WITHOUT importing the ``factory`` package. Finally it loads the
    solver by absolute file path, calls ``attribute(config, seed)``, and writes the
    result JSON to ``out/``. Uses only allowlisted imports.
    """
    return (
        "import importlib.util, json, sys\n"
        "from pathlib import Path\n"
        "import scipy.linalg, scipy.integrate, scipy.special  # warm lazy closure\n"
        "_sup_spec = importlib.util.spec_from_file_location("
        f"'factory.adapter.solvers.support', {str(support_path)!r})\n"
        "_sup = importlib.util.module_from_spec(_sup_spec)\n"
        "sys.modules['factory.adapter.solvers.support'] = _sup\n"
        "_sup_spec.loader.exec_module(_sup)\n"
        f"_spec = importlib.util.spec_from_file_location('adapter_solver', {str(solver_path)!r})\n"
        "_mod = importlib.util.module_from_spec(_spec)\n"
        "_spec.loader.exec_module(_mod)\n"
        f"_config = json.loads({config_json!r})\n"
        f"_values = getattr(_mod, {attribute!r})(_config, {seed!r})\n"
        f"_out = Path({_OUT_RELPATH!r})\n"
        "_out.mkdir(parents=True, exist_ok=True)\n"
        f"(_out / {_RESULT_FILENAME!r}).write_text("
        "json.dumps(_values, sort_keys=True, separators=(',', ':')), encoding='utf-8')\n"
    )


class SubprocessBackend(ExecutionBackend):
    """Run the solver in a hardened subprocess via the genver sandbox."""

    mode: ExecutionMode = "subprocess"

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self._limits = limits if limits is not None else _DEFAULT_LIMITS

    def available(self) -> bool:
        """Subprocess execution requires the trusted-solver allowlist to exist."""
        return _ADAPTER_ALLOWLIST_PATH.is_file()

    def run(
        self,
        blueprint: SolverBlueprint,
        env: Mapping[str, str],
        sandbox_dir: Path,
    ) -> RawSolverOutput:
        """Drive the solver out-of-process and parse its JSON result."""
        del env  # the genver sandbox builds its own minimized, secret-free env
        solver_path = _entrypoint_module_origin(blueprint.entrypoint)
        support_path = _entrypoint_module_origin("factory.adapter.solvers.support:_")
        attribute = blueprint.entrypoint.partition(":")[2]
        config_json = json.dumps(dict(blueprint.solver_config), sort_keys=True)

        sandbox_dir.mkdir(parents=True, exist_ok=True)
        code_file = sandbox_dir / "solver_driver.py"
        code_file.write_text(
            _driver_source(solver_path, support_path, attribute, config_json, blueprint.seed),
            encoding="utf-8",
        )

        started = time.perf_counter()
        result: SandboxResult = run_in_sandbox(
            code_file,
            sandbox_dir,
            self._limits,
            allowlist_path=_ADAPTER_ALLOWLIST_PATH,
            isolation_level=detect_isolation_level(),
        )
        wall_clock_seconds = time.perf_counter() - started

        if not result.ok:
            raise AdapterRuntimeFailure(
                f"subprocess solver {blueprint.simulator_id!r} failed: "
                f"exit_code={result.exit_code} timed_out={result.timed_out} "
                f"oom={result.oom} policy_violation={result.policy_violation} "
                f"harden_failed={result.harden_failed}; stderr={result.stderr.strip()!r}"
            )

        values = self._parse_result(sandbox_dir, blueprint.simulator_id)
        return RawSolverOutput(
            values=values,
            wall_clock_seconds=wall_clock_seconds,
            version_hash=content_hash(blueprint.entrypoint, blueprint.solver_config),
            backend_mode=self.mode,
        )

    def _parse_result(self, sandbox_dir: Path, simulator_id: str) -> dict[str, object]:
        result_path = (sandbox_dir / _OUT_RELPATH / _RESULT_FILENAME).resolve()
        if not result_path.is_file():
            raise AdapterRuntimeFailure(
                f"subprocess solver {simulator_id!r} produced no result at {result_path}"
            )
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise AdapterRuntimeFailure(
                f"subprocess solver {simulator_id!r} wrote unparseable result: {error}"
            ) from error
        if not isinstance(parsed, dict):
            raise AdapterRuntimeFailure(
                f"subprocess solver {simulator_id!r} result is not a JSON object"
            )
        return parsed


__all__ = ["SubprocessBackend"]
