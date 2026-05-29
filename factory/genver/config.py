# config.py — trusted-side loaders for genver configuration.
#
# These run in the PARENT (trusted) process and may use PyYAML. The sandbox
# CHILD never imports this module — it parses the allowlist itself with a tiny
# hand-rolled reader (PyYAML is deliberately NOT on the sandbox import allowlist).
#
# Integrity boundary: a present-but-malformed config file raises GenVerConfigError
# (loud, never a silent downgrade to defaults). A genuinely absent file falls back
# to documented in-code defaults (greenfield install), matching the budget loader.

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from factory.genver.compaction import AUTO_COMPACT_TOKEN_LIMIT
from factory.genver.errors import GenVerConfigError
from factory.genver.turn_loop import MAX_TURNS
from factory.paths import config_file

# Config file names under the bundled config/ tree; resolved through
# factory.paths.config_file at call time so the FACTORY_CONFIG_DIR override and
# the packaged/dev layout apply (an absent file still falls back to in-code
# defaults; see load_genver_config).
_GENVER_CONFIG_NAME = "genver.yaml"
_SANDBOX_IMPORTS_NAME = "sandbox_imports.yaml"

# In-code defaults used only when the config file is genuinely absent.
_DEFAULT_MAX_TOKENS_PER_CALL = 8192
_DEFAULT_RUN_PYTHON_TIMEOUT_S = 1800
_DEFAULT_CPU_SECONDS = 60
_DEFAULT_ADDRESS_SPACE_MB = 2048
_DEFAULT_FILE_SIZE_MB = 64
_DEFAULT_OPEN_FILES = 256
_DEFAULT_MAX_PROCESSES = 128
_DEFAULT_OUTPUT_BYTE_CAP = 256 * 1024
_DEFAULT_MODEL_ID = "google/gemini-3.5-flash"
_DEFAULT_PRESERVE_TURNS = 5
_DEFAULT_NOTES_BYTES_CAP = 64 * 1024
_DEFAULT_READ_BYTES_CAP = 256 * 1024


@dataclass(frozen=True)
class GenVerConfig:
    """Resolved genver configuration (thresholds + sandbox limits + model)."""

    max_turns: int
    auto_compact_token_limit: int
    max_tokens_per_call: int
    model_id: str
    run_python_timeout_s: int
    cpu_seconds: int
    address_space_bytes: int
    file_size_bytes: int
    open_files: int
    max_processes: int
    output_byte_cap: int
    sandbox_imports_path: Path
    preserve_turns: int
    notes_bytes_cap: int
    read_bytes_cap: int


def _require_mapping(data: object, path: Path) -> dict[str, object]:
    if not isinstance(data, dict):
        raise GenVerConfigError(
            f"genver config {path} did not parse to a mapping (got {type(data).__name__})."
        )
    return data


def load_genver_config(config_path: Path | None = None) -> GenVerConfig:
    """Load config/genver.yaml. Absent => in-code defaults; malformed => loud error."""
    if config_path is None:
        config_path = config_file(_GENVER_CONFIG_NAME)
    cpu_seconds = _DEFAULT_CPU_SECONDS
    address_space_bytes = _DEFAULT_ADDRESS_SPACE_MB * 1024 * 1024
    file_size_bytes = _DEFAULT_FILE_SIZE_MB * 1024 * 1024
    open_files = _DEFAULT_OPEN_FILES
    max_processes = _DEFAULT_MAX_PROCESSES
    output_byte_cap = _DEFAULT_OUTPUT_BYTE_CAP
    max_turns = MAX_TURNS
    auto_compact = AUTO_COMPACT_TOKEN_LIMIT
    max_tokens_per_call = _DEFAULT_MAX_TOKENS_PER_CALL
    model_id = _DEFAULT_MODEL_ID
    run_python_timeout_s = _DEFAULT_RUN_PYTHON_TIMEOUT_S
    sandbox_imports_path = config_file(_SANDBOX_IMPORTS_NAME)
    preserve_turns = _DEFAULT_PRESERVE_TURNS
    notes_bytes_cap = _DEFAULT_NOTES_BYTES_CAP
    read_bytes_cap = _DEFAULT_READ_BYTES_CAP

    if config_path.exists():
        with open(config_path, encoding="utf-8") as f:
            data = _require_mapping(yaml.safe_load(f), config_path)
        max_turns = int(_as_number(data.get("max_turns", max_turns), "max_turns", config_path))
        auto_compact = int(
            _as_number(
                data.get("auto_compact_token_limit", auto_compact),
                "auto_compact_token_limit",
                config_path,
            )
        )
        preserve_turns = int(
            _as_number(data.get("preserve_turns", preserve_turns), "preserve_turns", config_path)
        )
        notes_bytes_cap = int(
            _as_number(data.get("notes_bytes_cap", notes_bytes_cap), "notes_bytes_cap", config_path)
        )
        read_bytes_cap = int(
            _as_number(data.get("read_bytes_cap", read_bytes_cap), "read_bytes_cap", config_path)
        )
        prompt = data.get("prompt", {})
        if isinstance(prompt, dict):
            max_tokens_per_call = int(
                _as_number(
                    prompt.get("max_tokens_per_call", max_tokens_per_call),
                    "prompt.max_tokens_per_call",
                    config_path,
                )
            )
        model = data.get("model", {})
        if isinstance(model, dict):
            model_id = str(model.get("model_id", model_id))
        run_python_timeout_s = int(
            _as_number(
                data.get("run_python_default_timeout_s", run_python_timeout_s),
                "run_python_default_timeout_s",
                config_path,
            )
        )
        sandbox = data.get("sandbox", {})
        if isinstance(sandbox, dict):
            imports_path = sandbox.get("imports_whitelist_path")
            if imports_path is not None:
                sandbox_imports_path = Path(str(imports_path))
            cpu_seconds = int(
                _as_number(
                    sandbox.get("cpu_seconds", cpu_seconds), "sandbox.cpu_seconds", config_path
                )
            )
            address_space_bytes = int(
                _as_number(
                    sandbox.get("address_space_bytes", address_space_bytes),
                    "sandbox.address_space_bytes",
                    config_path,
                )
            )
            file_size_bytes = int(
                _as_number(
                    sandbox.get("file_size_bytes", file_size_bytes),
                    "sandbox.file_size_bytes",
                    config_path,
                )
            )
            open_files = int(
                _as_number(sandbox.get("open_files", open_files), "sandbox.open_files", config_path)
            )
            max_processes = int(
                _as_number(
                    sandbox.get("max_processes", max_processes),
                    "sandbox.max_processes",
                    config_path,
                )
            )
            output_byte_cap = int(
                _as_number(
                    sandbox.get("output_byte_cap", output_byte_cap),
                    "sandbox.output_byte_cap",
                    config_path,
                )
            )

    config = GenVerConfig(
        max_turns=max_turns,
        auto_compact_token_limit=auto_compact,
        max_tokens_per_call=max_tokens_per_call,
        model_id=model_id,
        run_python_timeout_s=run_python_timeout_s,
        cpu_seconds=cpu_seconds,
        address_space_bytes=address_space_bytes,
        file_size_bytes=file_size_bytes,
        open_files=open_files,
        max_processes=max_processes,
        output_byte_cap=output_byte_cap,
        sandbox_imports_path=sandbox_imports_path,
        preserve_turns=preserve_turns,
        notes_bytes_cap=notes_bytes_cap,
        read_bytes_cap=read_bytes_cap,
    )
    _validate_invariants(config, config_path)
    return config


def _validate_invariants(config: GenVerConfig, path: Path) -> None:
    """Reject out-of-range loop bounds (spec 008 TODO line 1178; integrity boundary).

    These are not tunable per cycle: ``max_turns`` and ``auto_compact_token_limit``
    are spec-fixed, ``preserve_turns >= 1`` keeps a non-empty tail, and
    ``notes_bytes_cap <= 65536`` enforces the write_notes ceiling. A config that
    violates them is a misconfiguration, raised LOUDLY rather than silently used.
    """
    if config.max_turns < 1:
        raise GenVerConfigError(f"genver config {path}: max_turns must be >= 1.")
    if config.auto_compact_token_limit < 1:
        raise GenVerConfigError(f"genver config {path}: auto_compact_token_limit must be >= 1.")
    if config.preserve_turns < 1:
        raise GenVerConfigError(f"genver config {path}: preserve_turns must be >= 1.")
    if not 1 <= config.notes_bytes_cap <= 65536:
        raise GenVerConfigError(
            f"genver config {path}: notes_bytes_cap must be in [1, 65536]."
        )


def _as_number(value: object, key: str, path: Path) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GenVerConfigError(f"genver config {path}: {key} must be a number, got {value!r}.")
    return value


def load_import_allowlist(
    allowlist_path: Path | None = None,
) -> frozenset[str]:
    """Load the sandbox import allowlist (top-level package names).

    Used by the static AST safety gate (factory.genver.tools.validate_python_safety)
    in the trusted parent. Absent or malformed => loud GenVerConfigError (an empty
    allowlist would default-allow nothing/everything inconsistently — fail closed).
    """
    if allowlist_path is None:
        allowlist_path = config_file(_SANDBOX_IMPORTS_NAME)
    if not allowlist_path.exists():
        raise GenVerConfigError(
            f"sandbox import allowlist not found at {allowlist_path} (required, fail-closed)."
        )
    with open(allowlist_path, encoding="utf-8") as f:
        data = _require_mapping(yaml.safe_load(f), allowlist_path)
    allowed = data.get("allowed")
    if not isinstance(allowed, list) or not allowed:
        raise GenVerConfigError(
            f"sandbox import allowlist {allowlist_path} must define a non-empty 'allowed' list."
        )
    names = {str(name).strip() for name in allowed if str(name).strip()}
    if not names:
        raise GenVerConfigError(f"sandbox import allowlist {allowlist_path} resolved to no names.")
    return frozenset(names)


__all__ = [
    "GenVerConfig",
    "load_genver_config",
    "load_import_allowlist",
]
