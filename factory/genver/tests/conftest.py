# conftest.py — shared fixtures for genver tests.
#
# All fixtures are offline: an ExperimentSpec targeting a REAL registered
# simulator (quantum1d-schrodinger-fd, scipy eigh_tridiagonal), a scripted
# DecisionClient (no network), and a tmp sandbox dir. Driving the loop with the
# scripted client runs the REAL adapter/simulator on the proposed candidate — no
# live LLM, but a genuine adapter-driven candidate-generation + promotion cycle.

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

# A REAL registered simulator (scipy finite-difference Schrodinger); its mock
# adapter is also registered, so both the live (scripted-client) and mock paths
# run genuine adapter code on the proposed candidate.
REAL_SIMULATOR_ID = "quantum1d-schrodinger-fd"
REAL_SUCCESS_METRIC = "ground_state_energy"


@pytest.fixture
def experiment_spec() -> ExperimentSpec:
    """An ExperimentSpec targeting the real quantum-fd simulator."""
    spec = ExperimentSpec(
        artifact_type="ExperimentSpec",
        created_at=datetime.now(),
        provenance_hash="0" * 64,
        hypothesis_id=HypothesisId("hyp-test-001"),
        simulator_id=SimulatorId(REAL_SIMULATOR_ID),
        control_definition=ControlDefinition(
            baseline_simulator_id=SimulatorId(REAL_SIMULATOR_ID),
            baseline_config={"omega": 1.0},
        ),
        fidelity_ladder=(
            FidelityTier(
                name="dry_run",
                kind="dry_run",
                cost_estimate_usd=0.0,
                expected_runtime_seconds=1.0,
                kill_threshold=None,
            ),
        ),
        seed_set=(1, 2),
        success_metric=REAL_SUCCESS_METRIC,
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


# A run_python body that proposes one valid candidate for the quantum-fd sim.
PROPOSE_ONE = "propose_candidate({'omega': 1.0})"
