"""In-process adapter registry keyed by simulator_id."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import overload

from factory.adapter.abstract import Adapter
from factory.adapter.errors import AdapterContractViolation, AdapterNotRegistered
from factory.adapter.types import RunArtifacts, assert_output_schema_satisfied

# Canonical tensor filename spec 008's local-gate parser expects (§5.1 item 3 /
# gap A9 item 3). An adapter declaring a different filename drifts from the gate
# and is rejected at load time, not at first-iteration runtime.
_EXPECTED_CANONICAL_TENSOR_FILENAME = "canonical.npz"
_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"

_ADAPTERS: dict[str, type[Adapter]] = {}
_MOCK_ADAPTERS: dict[str, type[Adapter]] = {}


def register(adapter_cls: type[Adapter]) -> type[Adapter]:
    """Register one concrete adapter class by its simulator_id."""
    simulator_id = adapter_cls.simulator_id
    if simulator_id in _ADAPTERS:
        raise AdapterContractViolation(f"duplicate adapter registration for {simulator_id}")
    _ADAPTERS[simulator_id] = adapter_cls
    return adapter_cls


@overload
def register_mock(simulator_id: str) -> Callable[[type[Adapter]], type[Adapter]]: ...


@overload
def register_mock(simulator_id: str, adapter_cls: type[Adapter]) -> type[Adapter]: ...


def register_mock(
    simulator_id: str,
    adapter_cls: type[Adapter] | None = None,
) -> Callable[[type[Adapter]], type[Adapter]] | type[Adapter]:
    """Register the mock adapter paired with one simulator_id."""

    def _register(candidate_cls: type[Adapter]) -> type[Adapter]:
        if simulator_id in _MOCK_ADAPTERS:
            raise AdapterContractViolation(
                f"duplicate mock adapter registration for {simulator_id}"
            )
        _MOCK_ADAPTERS[simulator_id] = candidate_cls
        return candidate_cls

    if adapter_cls is None:
        return _register
    return _register(adapter_cls)


def load(simulator_id: str, *, mock_mode: bool = False) -> Adapter:
    """Return a fresh registered adapter instance."""
    registry = _MOCK_ADAPTERS if mock_mode else _ADAPTERS
    adapter_cls = registry.get(simulator_id)
    if adapter_cls is None:
        raise AdapterNotRegistered(f"no adapter registered for simulator_id={simulator_id!r}")
    adapter = adapter_cls()
    _validate_adapter_schema(adapter)
    return adapter


def registered_ids(*, mock_mode: bool = False) -> tuple[str, ...]:
    """Return registered simulator ids in deterministic order."""
    registry = _MOCK_ADAPTERS if mock_mode else _ADAPTERS
    return tuple(sorted(registry))


def load_all(*, mock_mode: bool = False) -> tuple[Adapter, ...]:
    """Return every registered adapter in deterministic order."""
    return tuple(
        load(simulator_id, mock_mode=mock_mode)
        for simulator_id in registered_ids(mock_mode=mock_mode)
    )


def validate_catalog_parity(catalog_simulator_ids: Iterable[str]) -> None:
    """Verify registered adapters and catalog ids match exactly."""
    catalog_ids = set(catalog_simulator_ids)
    adapter_ids = set(_ADAPTERS)
    if catalog_ids != adapter_ids:
        missing = sorted(catalog_ids - adapter_ids)
        extra = sorted(adapter_ids - catalog_ids)
        raise AdapterContractViolation(
            f"adapter/catalog mismatch: missing_adapters={missing}, extra_adapters={extra}"
        )


def _validate_adapter_schema(adapter: Adapter) -> None:
    """Run the three §5.1 startup contract checks for one adapter (LOUD).

    1. schema.simulator_id matches the adapter (checked first so an id mismatch is
       reported before the filename/fixture checks);
    2. the canonical_tensor_filename matches spec 008's local-gate expectation
       (``canonical.npz``);
    3. every fixture under ``fixtures/<simulator_id>/`` parses into a RunArtifacts
       that satisfies the declared schema.
    """
    schema = adapter.output_schema()
    if schema.simulator_id != adapter.simulator_id:
        raise AdapterContractViolation(
            f"schema simulator_id {schema.simulator_id!r} does not match adapter "
            f"{adapter.simulator_id!r}"
        )
    if schema.canonical_tensor_filename != _EXPECTED_CANONICAL_TENSOR_FILENAME:
        raise AdapterContractViolation(
            f"adapter {adapter.simulator_id!r} declares canonical_tensor_filename "
            f"{schema.canonical_tensor_filename!r}; spec 008 expects "
            f"{_EXPECTED_CANONICAL_TENSOR_FILENAME!r}"
        )
    _validate_adapter_fixtures(adapter, schema)


def _validate_adapter_fixtures(adapter: Adapter, schema: object) -> None:
    """Parse every fixture for this adapter and assert it satisfies the schema.

    An adapter with no fixture directory (the built-in reference fixtures sim_a /
    sim_b, whose mock is a deterministic echo rather than a fixture reader) is
    skipped — the check fires only where fixtures are declared.
    """
    from factory.adapter.types import AdapterOutputSchema

    fixture_dir = _FIXTURE_ROOT / adapter.simulator_id
    if not fixture_dir.is_dir():
        return
    assert isinstance(schema, AdapterOutputSchema)
    for fixture_path in sorted(fixture_dir.glob("*.json")):
        try:
            artifacts = RunArtifacts.model_validate(
                json.loads(fixture_path.read_text(encoding="utf-8"))
            )
        except (ValueError, OSError) as error:
            raise AdapterContractViolation(
                f"fixture {fixture_path} for {adapter.simulator_id!r} does not parse "
                f"into RunArtifacts: {error}"
            ) from error
        assert_output_schema_satisfied(schema, artifacts)


__all__ = [
    "load",
    "load_all",
    "register",
    "register_mock",
    "registered_ids",
    "validate_catalog_parity",
]
