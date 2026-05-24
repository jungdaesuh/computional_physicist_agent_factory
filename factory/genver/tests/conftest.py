# conftest.py — shared fixtures for genver tests.
#
# All fixtures are offline: a fixture ExperimentSpec, a scripted DecisionClient
# (no network), a tmp sandbox dir, and an isolated mock-mode BudgetTracker.

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest

from factory.artifacts import (
    ControlDefinition,
    ExperimentSpec,
    FidelityTier,
    HypothesisId,
    SimulatorId,
)
from factory.llm_client import OpenRouterMessage, OpenRouterResponse

_ALLOWLIST_SRC = Path("config/sandbox_imports.yaml")


@pytest.fixture
def experiment_spec() -> ExperimentSpec:
    """A minimal, content-addressed ExperimentSpec for harness generation."""
    spec = ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime.now(),
        provenance_hash="0" * 64,
        hypothesis_id=HypothesisId("hyp-test-001"),
        simulator_id=SimulatorId("sim-test"),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId("sim-test"),
            baseline_config={"alpha": 1.0},
        ),
        fidelity_ladder=(
            FidelityTier(
                name="dry",
                kind="dry_run",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=None,
            ),
        ),
        seed_set=(1, 2),
        success_metric="residual < 1e-3",
        kill_criteria=("solution diverges",),
    )
    return spec.model_copy(update={"provenance_hash": spec.compute_hash()})


@pytest.fixture
def sandbox_dir(tmp_path: Path) -> Path:
    """An ephemeral runs/<cycle>/sandbox/000 directory."""
    return tmp_path / "runs" / "cyc-test" / "sandbox" / "000"


class ScriptedClient:
    """A DecisionClient that replays canned responses. Never touches the network."""

    def __init__(self, responses: Sequence[str], *, cost_per_call: float = 0.001) -> None:
        self._responses = list(responses)
        self._cost = cost_per_call
        self.calls = 0

    def invoke(
        self,
        messages: Sequence[OpenRouterMessage],
        *,
        model: str,
        max_tokens: int = 4096,
        response_format: object | None = None,
    ) -> OpenRouterResponse:
        del messages, max_tokens, response_format
        text = self._responses[min(self.calls, len(self._responses) - 1)]
        self.calls += 1
        return OpenRouterResponse(
            text=text,
            model_id_actual=model,
            input_tokens=10,
            output_tokens=20,
            cost_usd=self._cost,
        )


def fenced(name: str, args: dict[str, object], *, thought: str = "thinking") -> str:
    """Render a single fenced ```tool_call``` block as the model would emit it."""
    return f"{thought}\n```tool_call\n{json.dumps({'name': name, 'args': args})}\n```"


# A benign harness using only allowlisted imports; prints non-trivial output.
BENIGN_HARNESS = (
    "import math\n"
    "import numpy as np\n"
    "value = np.array([1, 2, 3]).sum()\n"
    "print('feasible', math.sqrt(2.0), int(value))\n"
)
