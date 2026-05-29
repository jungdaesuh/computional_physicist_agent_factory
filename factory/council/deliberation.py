# deliberation.py — Decision Council Deliberation Engine
#
# This file implements the three-stage deliberation protocol:
# 1. First Opinions (Stage 1): Parallel solicitation of structured opinions
#    from heterogeneous models, each operating under a distinct persona.
# 2. Anonymized Cross-Review (Stage 2): Anonymized cross-critique and ranking of
#    Stage 1 opinions by each council member to prevent sycophancy/bandwagoning.
# 3. Chairman Synthesis (Stage 3): Selection of a chairman model to synthesize
#    the majority view and preserve all material dissenting opinions.
#
# Use cases:
# - Run three-stage deliberation for decision gates (C1-C5).
# - Run calibration probes to audit lineup disagreement rate.
# - Enforce multi-vendor/persona diversity and detect sycophancy.

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import random
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from factory.artifacts import (
    ArtifactHash,
    CouncilId,
    CouncilVerdict,
    DissentEntry,
    PersonaName,
)
from factory.budget import (
    BudgetError,
    BudgetTracker,
    Reservation,
)
from factory.council.chairman import (
    NLIDissentValidator,
    PricingTable,
    load_pricing_table_wrapper,
    reprompt_chairman,
    select_chairman,
)
from factory.council.errors import (
    BudgetTokenUsageMissing,
    ChairmanDissentOmission,
    CouncilError,
    CouncilSycophancyDetected,
    ModelTimeout,
    OpenRouterError,
    PersonaRefusal,
)
from factory.council.types import (
    CalibrationReport,
    CouncilContext,
    CouncilContextValue,
    CouncilLineup,
    CouncilThresholds,
    FirstOpinion,
    ModelSpec,
    ProbeResult,
)
from factory.llm_client import (
    DecisionClient,
    LLMClientError,
    OpenRouterAuthError,
    OpenRouterClient,
    OpenRouterConnectError,
    OpenRouterMessage,
    OpenRouterRateLimitError,
    OpenRouterResponse,
    OpenRouterResponseFormat,
    RateLimitedDecisionClient,
)
from factory.llm_client import (
    OpenRouterModelUnavailable as LLMOpenRouterModelUnavailable,
)
from factory.paths import config_file
from factory.telemetry import emit as emit_telemetry

logger = logging.getLogger("factory.council.deliberation")

# Telemetry event names (dotted, validated against factory/council/events.py).
# Emission is best-effort: factory.telemetry.emit is a no-op until an emitter is
# bound by the state machine (W4b), so these never break the deliberation path.
_EVENT_DELIBERATION_COMPLETE = "factory.council.deliberation_complete"
_EVENT_SYCOPHANCY_DETECTED = "factory.council.sycophancy_detected"


def _looks_like_json(text: str) -> bool:
    """True iff ``text`` is shaped like a JSON object/array (structural, no keywords).

    Used to discriminate a transient parse glitch (a malformed body that still
    *tries* to be JSON — leading ``{`` or ``[``) from a persona refusal (the model
    answered in natural-language prose, ignoring the required JSON-mode contract).
    This is a robust replacement for the prior brittle refusal keyword list.
    """
    stripped = text.strip()
    if not stripped:
        return False
    return stripped[0] in "{["


def _structured_refusal_reason(parsed_response: object) -> str | None:
    """Classify a *parsed* Stage-1 response as a persona refusal, structurally.

    Robust replacement for the prior brittle keyword list: a refusal is detected
    from the structure of the model's own JSON, not by string-matching prose.
    Returns a human-readable reason when the response is a refusal, else ``None``.

    A refusal is recognised when, for a well-formed JSON object, either:
      - the model set an explicit refusal flag (``refused: true`` or a non-empty
        ``refusal`` string) — the standard self-reported RLHF decline, or
      - the required ``view`` is absent or blank — the model returned valid JSON
        but produced no opinion, which is a refusal of the persona task.

    A non-object payload (e.g. a bare string/list) is left to JSON-shape handling
    upstream and is not classified here.
    """
    if not isinstance(parsed_response, dict):
        return None

    refused_flag = parsed_response.get("refused")
    if refused_flag is True:
        return "model reported refused=true"

    refusal_text = parsed_response.get("refusal")
    if isinstance(refusal_text, str) and refusal_text.strip():
        return f"model reported refusal: {refusal_text.strip()}"

    raw_view = parsed_response.get("view")
    view_text = raw_view.strip() if isinstance(raw_view, str) else ""
    if not view_text:
        return "model returned no view (empty persona opinion)"

    return None

# Process-wide OpenRouter request rate (requests/second) for the live council
# call path. Sourced from COUNCIL_OPENROUTER_RPS when set so deployment can
# match its provider tier; otherwise the limiter's Paid-tier default applies.
_RATE_LIMIT_ENV_VAR = "COUNCIL_OPENROUTER_RPS"


def _resolve_rate_limited_client(client: DecisionClient) -> DecisionClient:
    """Wrap a live client in the process-wide token-bucket rate limiter.

    The council fans out 4 vendor calls per stage across a thread pool; the
    shared bucket throttles the aggregate outbound request rate to OpenRouter.
    Returns ``client`` unchanged when no positive rate is configured.

    Args:
        client: The live DecisionClient that issues OpenRouter requests.

    Returns:
        A RateLimitedDecisionClient sharing the process bucket, or the input
        client when COUNCIL_OPENROUTER_RPS is unset/non-positive.
    """
    raw_rps = os.environ.get(_RATE_LIMIT_ENV_VAR)
    if raw_rps is None:
        return RateLimitedDecisionClient(client)
    rps = float(raw_rps)
    if rps <= 0.0:
        return client
    return RateLimitedDecisionClient(client, rps=rps)


class SycophancyDetector:
    """Detects sycophancy by computing semantic similarity across first opinions.

    Uses sentence-transformers/all-mpnet-base-v2 (local and vendor-agnostic)
    to calculate pairwise cosine similarities. If any pair exceeds the 0.85
    threshold, the lineup is flagged for groupthink.
    """

    def __init__(self, mock_mode: bool = False) -> None:
        """Initializes the Sycophancy Detector.

        Args:
            mock_mode: If True, uses word overlap similarity instead of sentence-transformers.
        """
        logger.info("SycophancyDetector.__init__ called with mock_mode=%s", mock_mode)
        self.mock_mode = mock_mode
        self._model = None

        if not mock_mode:
            try:
                from sentence_transformers import SentenceTransformer

                logger.info("Loading sentence-transformers/all-mpnet-base-v2")
                self._model = SentenceTransformer("sentence-transformers/all-mpnet-base-v2")
                logger.info("SentenceTransformer loaded successfully.")
            except Exception as e:
                raise CouncilError(
                    "Could not load sentence-transformers/all-mpnet-base-v2 for live "
                    "sycophancy detection."
                ) from e

    def detect_sycophancy(
        self,
        opinions: Sequence[FirstOpinion],
    ) -> float:
        """Computes the maximum pairwise cosine similarity among first opinions.

        Args:
            opinions: The list of first opinions from Stage 1.

        Returns:
            The maximum pairwise cosine similarity value.
        """
        n = len(opinions)
        if n < 2:
            return 0.0

        if self.mock_mode:
            sims = []
            for i in range(n):
                for j in range(i + 1, n):
                    sims.append(self.mock_cosine_similarity(opinions[i].view, opinions[j].view))
            return max(sims)
        if self._model is None:
            raise CouncilError("Sycophancy detector model is not initialized.")

        import numpy as np

        embeddings = self._model.encode([o.view for o in opinions])
        sims = []
        for i in range(n):
            for j in range(i + 1, n):
                emb1 = embeddings[i]
                emb2 = embeddings[j]
                dot = np.dot(emb1, emb2)
                norm1 = np.linalg.norm(emb1)
                norm2 = np.linalg.norm(emb2)
                cos = 0.0 if norm1 == 0.0 or norm2 == 0.0 else float(dot / (norm1 * norm2))
                sims.append(cos)
        return max(sims)

    def mock_cosine_similarity(self, text1: str, text2: str) -> float:
        """Jaccard-like word overlap cosine similarity for mock mode.

        Args:
            text1: First opinion text.
            text2: Second opinion text.

        Returns:
            The overlap score between 0.0 and 1.0.
        """
        import re

        words1 = re.findall(r"\w+", text1.lower())
        words2 = re.findall(r"\w+", text2.lower())
        if not words1 or not words2:
            return 0.0
        from collections import Counter

        c1 = Counter(words1)
        c2 = Counter(words2)
        intersection = sum((c1 & c2).values())
        norm1 = sum(v**2 for v in c1.values()) ** 0.5
        norm2 = sum(v**2 for v in c2.values()) ** 0.5
        if norm1 == 0.0 or norm2 == 0.0:
            return 0.0
        return float(intersection / (norm1 * norm2))


class Council:
    """The central deliberation engine coordinating the decision council stages."""

    def __init__(
        self,
        lineup: CouncilLineup,
        session_dir: Path,
        cost_cap_usd: float | None = None,
        mock_mode: bool = False,
        budget_tracker: BudgetTracker | None = None,
        pricing_table: PricingTable | None = None,
        http_referer: str | None = None,
        thresholds: CouncilThresholds | None = None,
    ) -> None:
        """Initializes the Council Deliberation engine.

        Args:
            lineup: A validated CouncilLineup instance.
            session_dir: Path to write session logs to.
            cost_cap_usd: Optional cost cap, halting execution if reached.
            mock_mode: If True, uses mock LLM clients and offline evaluation.
            budget_tracker: Optional BudgetTracker context.
            pricing_table: Optional PricingTable mapping model IDs to rates.
            http_referer: Optional ranking header override.
            thresholds: Calibratable decision thresholds (sycophancy / calibration
                floor / NLI contradiction). Defaults to the values loaded once from
                ``config/council/thresholds.yaml`` so re-calibration is a config
                edit, not a code change.
        """
        logger.info(
            "Council.__init__ called with lineup models: %s, session_dir: %s, "
            "cost_cap: %s, mock_mode: %s",
            [m.openrouter_id for m in lineup.models],
            session_dir,
            cost_cap_usd,
            mock_mode,
        )
        self.lineup = lineup
        self.session_dir = session_dir
        self.cost_cap_usd = cost_cap_usd
        self.mock_mode = mock_mode
        self.budget_tracker = budget_tracker
        self.pricing_table = pricing_table or load_pricing_table_wrapper()
        self.http_referer = http_referer
        self.thresholds = thresholds or CouncilThresholds.load()
        self.session_counter = 0

    def log_event(self, session_id: str, event_data: dict[str, Any]) -> None:
        """Logs a session event to the target JSONL file.

        Args:
            session_id: Current session ID.
            event_data: Event properties to log.
        """
        self.session_dir.mkdir(parents=True, exist_ok=True)
        log_file = self.session_dir / f"{session_id}.jsonl"
        payload = {"ts": datetime.now(UTC).isoformat(), **event_data}
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")

    def _raise_mapped_exception(self, model: str, exc: Exception) -> None:
        """Maps a caught LLM-call exception to the council exception hierarchy.

        Dispatch is by exception *type* (the typed taxonomy raised by
        ``factory.llm_client``), never by sniffing the error message string.
        ``BudgetError`` (which includes the cap hard-stops and the
        ``BudgetTokenUsageMissing`` usage-integrity fault) is re-raised unchanged
        so it is never reclassified.

        Args:
            model: The target model ID.
            exc: The caught raw exception.

        Raises:
            BudgetError: Propagated unchanged (cap hard stop or usage-integrity fault).
            ModelTimeout: For connection/timeout failures.
            PersonaRefusal: For a JSON-parse failure whose body is natural-language
                prose rather than malformed JSON — the model answered in prose
                instead of the required structured format, i.e. it declined the
                persona task. Detected structurally (JSON-shape), not by a keyword
                list (see ``_looks_like_json``).
            OpenRouterError: For a malformed-but-JSON-shaped body (a transient parse
                glitch) and all other auth/rate-limit/model/transient failures.
        """
        if isinstance(exc, BudgetError):
            raise exc
        if isinstance(exc, OpenRouterConnectError):
            raise ModelTimeout(f"Model call to {model} timed out: {exc}") from exc
        if isinstance(exc, OpenRouterAuthError):
            raise OpenRouterError(f"Authentication failed for {model}: {exc}") from exc
        if isinstance(exc, OpenRouterRateLimitError):
            raise OpenRouterError(f"Rate limit exceeded for {model}: {exc}") from exc
        if isinstance(exc, LLMOpenRouterModelUnavailable):
            raise OpenRouterError(f"Model unavailable for {model}: {exc}") from exc
        if isinstance(exc, json.JSONDecodeError):
            raw_text = getattr(exc, "doc", "")
            if not _looks_like_json(raw_text):
                raise PersonaRefusal(
                    f"Persona refusal from {model}: model returned prose instead of the "
                    f"requested JSON (declined the persona task)."
                ) from exc
            raise OpenRouterError(f"Failed to parse JSON response from {model}: {exc}") from exc
        if isinstance(exc, LLMClientError):
            raise OpenRouterError(f"OpenRouter error for {model}: {exc}") from exc

        raise OpenRouterError(f"OpenRouter error for {model}: {exc}") from exc

    def deliberate(
        self,
        council_id: CouncilId,
        question: str,
        context: CouncilContext | Mapping[str, CouncilContextValue],
        parent_hashes: Sequence[ArtifactHash] = (),
        *,
        budget_tracker: BudgetTracker | None = None,
        cost_cap_usd: float | None = None,
    ) -> CouncilVerdict:
        """Runs the three-stage decision deliberation protocol.

        Budget enforcement is opt-in and applied per call. When ``budget_tracker``
        is supplied (here or via the constructor), every live LLM call reserves an
        estimate through ``BudgetTracker.check_and_deduct`` *before* invoking the
        model and commits the actual spend after; a breached cap raises
        ``BudgetExhausted``/``AggregateCapTriggered`` as a hard stop that aborts the
        deliberation and is never swallowed. ``cost_cap_usd`` is a soft per-session
        ceiling checked between stages.

        Args:
            council_id: The ID representing the specific gate.
            question: The objective scientific question.
            context: The typed :class:`CouncilContext` envelope (SSOT). A legacy
                scalar ``Mapping`` (the dict the spec-003 state machine still
                passes per the W1-C contract) is accepted and converted via
                :meth:`CouncilContext.from_mapping` at this single boundary; the
                state-machine caller migrates to typed construction in W4b.
            parent_hashes: Optional list of parent artifact hashes. The context's
                own ``parent_artifact_hash`` is merged into the verdict's
                provenance edges in addition to these.
            budget_tracker: Budget governor enforced before/after each LLM call.
                Overrides the constructor value for this call when provided;
                defaults to the constructor-supplied tracker (or None).
            cost_cap_usd: Soft per-session USD ceiling checked between stages.
                Overrides the constructor value for this call when provided;
                defaults to the constructor-supplied cap (or None).

        Returns:
            A finalized CouncilVerdict.

        Raises:
            BudgetExhausted: When a per-hypothesis or per-day cap would be breached.
            AggregateCapTriggered: When the program-wide aggregate cap is hit.
        """
        effective_budget_tracker = (
            budget_tracker if budget_tracker is not None else self.budget_tracker
        )
        effective_cost_cap_usd = cost_cap_usd if cost_cap_usd is not None else self.cost_cap_usd
        logger.info(
            "Council.deliberate called: council_id=%s, question=%r, parent_hashes_count=%d",
            council_id,
            question,
            len(parent_hashes),
        )
        session_start_time = time.perf_counter()
        session_id = f"session_{uuid.uuid4().hex[:12]}"

        # Normalize to the typed envelope at this single boundary: the typed
        # CouncilContext is the SSOT, and a legacy scalar mapping is converted
        # here (backward-compat for the spec-003 caller until W4b).
        ctx = (
            context
            if isinstance(context, CouncilContext)
            else CouncilContext.from_mapping(context)
        )

        # The hypothesis this deliberation belongs to keys per-hypothesis budget.
        hypothesis_id = ctx.hypothesis_id

        # The parent artifact's content hash is a provenance edge of the verdict;
        # merge it with any explicitly-passed parent_hashes (deduped, order kept).
        effective_parent_hashes: tuple[ArtifactHash, ...] = tuple(parent_hashes)
        if ctx.parent_artifact_hash is not None and ctx.parent_artifact_hash not in parent_hashes:
            effective_parent_hashes = (*effective_parent_hashes, ctx.parent_artifact_hash)

        # Standard models list representation
        lineup_models_log = [
            {
                "openrouter_id": m.openrouter_id,
                "vendor": m.vendor,
                "persona": self.lineup.persona_assignment[m.openrouter_id],
            }
            for m in self.lineup.models
        ]

        # Log session start
        self.log_event(
            session_id,
            {
                "event": "session_start",
                "council_id": council_id.value if hasattr(council_id, "value") else str(council_id),
                "lineup_models": lineup_models_log,
                "chairman_policy": self.lineup.chairman_policy,
                "chairman_model_id": "TBD",
            },
        )

        running_cost = 0.0
        total_tokens = 0

        # Resolve the per-model client. Each live model gets an OpenRouterClient
        # whose per-request wall-clock ceiling is the model's own
        # ``ModelSpec.timeout_s`` (spec §3 / §6 ModelTimeout) — the configured
        # per-model timeout is enforced on the wire, not just reserved against the
        # budget. Live clients are wrapped in the process-wide token-bucket limiter
        # so the 4-way fan-out per stage stays within the configured request rate;
        # the mock client is never throttled and ignores timeout.
        mock_client: DecisionClient | None = None
        if self.mock_mode:
            from factory.council.mock import MockOpenRouterClient

            mock_client = MockOpenRouterClient()

        client_by_timeout: dict[float, DecisionClient] = {}

        def client_for(model_spec: ModelSpec) -> DecisionClient:
            """Return the client enforcing this model's per-call timeout ceiling.

            In mock mode a single MockOpenRouterClient serves every model (it has
            no timeout). For live calls one rate-limited OpenRouterClient is built
            per distinct ``timeout_s`` and reused across models sharing it, so the
            wire-level ceiling matches each ``ModelSpec`` exactly.
            """
            if mock_client is not None:
                return mock_client
            cached = client_by_timeout.get(model_spec.timeout_s)
            if cached is not None:
                return cached
            if self.http_referer is None:
                raw_client = OpenRouterClient(timeout_s=model_spec.timeout_s)
            else:
                raw_client = OpenRouterClient(
                    http_referer=self.http_referer, timeout_s=model_spec.timeout_s
                )
            built = _resolve_rate_limited_client(raw_client)
            client_by_timeout[model_spec.timeout_s] = built
            return built

        def cost_of(model_spec: ModelSpec, response: OpenRouterResponse) -> float:
            """USD cost of one completion, priced on the requested model ID."""
            input_price_1m = self.pricing_table.lookup(model_spec.openrouter_id, "input")
            output_price_1m = self.pricing_table.lookup(model_spec.openrouter_id, "output")
            return (response.input_tokens * input_price_1m / 1_000_000.0) + (
                response.output_tokens * output_price_1m / 1_000_000.0
            )

        def reserve_estimate(model_spec: ModelSpec, stage_desc: str) -> Reservation | None:
            """Hold a conservative budget estimate before a call (None if untracked).

            The estimate prices ``max_tokens`` on both the input and output rates,
            an upper bound on the real cost, so the reservation never under-holds.
            A breached cap raises ``BudgetExhausted``/``AggregateCapTriggered`` here,
            before any model is invoked.
            """
            if effective_budget_tracker is None or hypothesis_id is None:
                return None
            input_price_1m = self.pricing_table.lookup(model_spec.openrouter_id, "input")
            output_price_1m = self.pricing_table.lookup(model_spec.openrouter_id, "output")
            estimated_cost = (
                model_spec.max_tokens * (input_price_1m + output_price_1m) / 1_000_000.0
            )
            return effective_budget_tracker.check_and_deduct(
                hypothesis_id=hypothesis_id,
                module="council",
                estimated_cost_usd=estimated_cost,
                estimated_tokens=model_spec.max_tokens,
                estimated_wall_clock_seconds=model_spec.timeout_s,
                description=f"{stage_desc}: {model_spec.openrouter_id}",
            )

        def commit_spend(
            reservation: Reservation | None,
            response: OpenRouterResponse,
            call_cost: float,
            duration: float,
        ) -> None:
            """Commit the real spend of one billed attempt to its held reservation.

            ``reservation`` is None only on the untracked path (no budget_tracker),
            where there is nothing to record. When present, the held estimate is
            reconciled to the actual cost. Called for *every* attempt that returned
            a usage block — including a first attempt that billed tokens before
            failing JSON validation — so retried spend is never undercounted.
            """
            if reservation is None:
                return
            reservation.commit(
                actual_cost_usd=call_cost,
                actual_tokens=response.input_tokens + response.output_tokens,
                wall_clock_seconds=duration,
            )

        # Shared LLM invoker helper
        def call_llm(
            messages: Sequence[OpenRouterMessage],
            model_spec: ModelSpec,
            response_format: OpenRouterResponseFormat | None,
            stage_desc: str,
        ) -> OpenRouterResponse:
            nonlocal running_cost, total_tokens
            logger.info("Calling LLM model=%s for %s", model_spec.openrouter_id, stage_desc)

            response: OpenRouterResponse | None = None
            last_err: Exception | None = None

            for attempt in range(2):
                # Reserve budget BEFORE the call. A breached cap raises a budget
                # hard stop here, which propagates uncaught (never retried).
                reservation = reserve_estimate(model_spec, stage_desc)
                attempt_start = time.perf_counter()
                try:
                    candidate = client_for(model_spec).invoke(
                        messages=messages,
                        model=model_spec.openrouter_id,
                        max_tokens=model_spec.max_tokens,
                        response_format=response_format,
                    )
                except Exception as e:
                    # The call never returned a usage block: release the hold and
                    # retry/raise. No spend is recorded for an attempt that billed
                    # nothing.
                    if reservation is not None:
                        reservation.cancel()
                    last_err = e
                    if attempt == 0:
                        logger.warning(
                            "Call to %s failed: %s. Retrying once.",
                            model_spec.openrouter_id,
                            e,
                        )
                    else:
                        logger.error(
                            "Retry call to %s failed: %s",
                            model_spec.openrouter_id,
                            e,
                        )
                    continue

                duration = time.perf_counter() - attempt_start

                if candidate.input_tokens is None or candidate.output_tokens is None:
                    if reservation is not None:
                        reservation.cancel()
                    raise BudgetTokenUsageMissing(
                        module="council",
                        model_id=model_spec.openrouter_id,
                        description="usage block absent",
                    )

                # This attempt reached the provider and billed tokens: record its
                # real spend now, even if JSON validation below then fails and we
                # retry. This closes the failed-then-retried undercount.
                call_cost = cost_of(model_spec, candidate)
                running_cost += call_cost
                total_tokens += candidate.input_tokens + candidate.output_tokens
                commit_spend(reservation, candidate, call_cost, duration)

                if response_format and response_format.get("type") == "json_object":
                    try:
                        json.loads(candidate.text)
                    except json.JSONDecodeError as e:
                        last_err = e
                        if attempt == 0:
                            logger.warning(
                                "Call to %s returned invalid JSON: %s. Retrying once.",
                                model_spec.openrouter_id,
                                e,
                            )
                        else:
                            logger.error(
                                "Retry call to %s returned invalid JSON: %s",
                                model_spec.openrouter_id,
                                e,
                            )
                        continue

                response = candidate
                break

            if response is None:
                assert last_err is not None
                self._raise_mapped_exception(model_spec.openrouter_id, last_err)
                raise RuntimeError("Unreachable")  # satisfy typechecker

            return response

        # ----------------------------------------------------------------------
        # STAGE 1: First Opinions
        # ----------------------------------------------------------------------
        logger.info("Executing Council Stage 1 (First Opinions)")
        if effective_cost_cap_usd is not None and running_cost > effective_cost_cap_usd:
            return self._build_no_consensus_verdict(
                council_id, question, effective_parent_hashes, session_id, running_cost, 0.0
            )

        first_opinions: list[FirstOpinion] = []

        def run_stage1_model(model_spec: ModelSpec) -> FirstOpinion:
            persona = self.lineup.persona_assignment[model_spec.openrouter_id]
            template_path = config_file("council", "personas", f"{persona.lower()}.md")
            with open(template_path, encoding="utf-8") as f:
                template_content = f.read()

            rendered_instruction = template_content.format(
                council_id=council_id.value if hasattr(council_id, "value") else str(council_id),
                context=ctx.serialized_parent_json,
                question=question,
            )

            self.log_event(
                session_id,
                {
                    "event": "stage1_prompt",
                    "model_id": model_spec.openrouter_id,
                    "vendor": model_spec.vendor,
                    "persona": persona,
                    "system_instruction": rendered_instruction,
                    "user_content": question,
                },
            )

            messages = [
                {"role": "system", "content": rendered_instruction},
                {
                    "role": "user",
                    "content": (
                        "Please analyze the question and context, and output your view "
                        "and self_rank in the specified JSON format."
                    ),
                },
            ]

            response = call_llm(
                messages,
                model_spec,
                response_format={"type": "json_object"},
                stage_desc="stage1",
            )

            # Price calculations for specific call log
            in_rate = self.pricing_table.lookup(model_spec.openrouter_id, "input")
            out_rate = self.pricing_table.lookup(model_spec.openrouter_id, "output")
            op_cost = (response.input_tokens * in_rate / 1e6) + (
                response.output_tokens * out_rate / 1e6
            )

            self.log_event(
                session_id,
                {
                    "event": "stage1_response",
                    "model_id": model_spec.openrouter_id,
                    "model_id_actual": response.model_id_actual,
                    "response": response.text,
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "cost_usd": op_cost,
                },
            )

            res_json = json.loads(response.text)
            refusal_reason = _structured_refusal_reason(res_json)
            if refusal_reason is not None:
                raise PersonaRefusal(
                    f"Persona refusal from {model_spec.openrouter_id} "
                    f"(persona {persona}): {refusal_reason}"
                )
            view = res_json.get("view", "")
            self_rank = int(res_json.get("self_rank", 3))

            return FirstOpinion(
                openrouter_id=model_spec.openrouter_id,
                vendor=model_spec.vendor,
                persona=persona,
                view=view,
                self_rank=self_rank,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self.lineup.models)) as executor:
            futures = [executor.submit(run_stage1_model, m) for m in self.lineup.models]
            for i, fut in enumerate(futures):
                m = self.lineup.models[i]
                try:
                    opinion = fut.result()
                    first_opinions.append(opinion)
                except BudgetError:
                    # Budget hard stops and the usage-integrity fault propagate
                    # unchanged; they must never be reclassified as CouncilError.
                    raise
                except Exception as e:
                    # A single-vendor stage failure aborts the deliberation (no
                    # silent fallback). The typed cause (ModelTimeout / OpenRouterError
                    # / PersonaRefusal) is preserved on __cause__ so the operator can
                    # still route on the taxonomy (W1-C contract §4).
                    logger.error("Stage 1 failed for model %s: %s", m.openrouter_id, e)
                    raise CouncilError(
                        f"Stage 1 failed for model {m.openrouter_id}; "
                        "all council vendors must complete."
                    ) from e

        if len(first_opinions) != len(self.lineup.models):
            raise CouncilError(
                f"Stage 1 aborted: expected {len(self.lineup.models)} first opinions, "
                f"got {len(first_opinions)}."
            )

        # ----------------------------------------------------------------------
        # Sycophancy Check
        # ----------------------------------------------------------------------
        detector = SycophancyDetector(mock_mode=self.mock_mode)
        max_agreement = detector.detect_sycophancy(first_opinions)
        sycophancy_threshold = self.thresholds.sycophancy_threshold
        logger.info(
            "Sycophancy check max agreement = %f (threshold %f)",
            max_agreement,
            sycophancy_threshold,
        )
        if max_agreement > sycophancy_threshold:
            self.log_event(
                session_id,
                {
                    "event": "sycophancy_detected",
                    "max_agreement": max_agreement,
                    "threshold": sycophancy_threshold,
                },
            )
            emit_telemetry(
                _EVENT_SYCOPHANCY_DETECTED,
                {
                    "council_id": council_id.value
                    if hasattr(council_id, "value")
                    else str(council_id),
                    "session_id": session_id,
                    "max_agreement": max_agreement,
                    "threshold": sycophancy_threshold,
                },
                level="warn",
            )
            raise CouncilSycophancyDetected(
                f"Sycophancy detected: max agreement {max_agreement:.3f} > "
                f"threshold {sycophancy_threshold:.3f}"
            )

        # ----------------------------------------------------------------------
        # STAGE 2: Anonymized Cross-Review
        # ----------------------------------------------------------------------
        logger.info("Executing Council Stage 2 (Anonymized Cross-Review)")
        if effective_cost_cap_usd is not None and running_cost > effective_cost_cap_usd:
            return self._build_no_consensus_verdict(
                council_id,
                question,
                effective_parent_hashes,
                session_id,
                running_cost,
                time.perf_counter() - session_start_time,
                first_opinions,
            )

        # Assign letters by random shuffle
        shuffled_opinions = list(first_opinions)
        random.shuffle(shuffled_opinions)
        voices = ["A", "B", "C", "D"][: len(shuffled_opinions)]
        voice_to_opinion = {voices[i]: shuffled_opinions[i] for i in range(len(shuffled_opinions))}
        opinion_to_voice = {shuffled_opinions[i]: voices[i] for i in range(len(shuffled_opinions))}

        reviewer_results: dict[str, dict[str, Any]] = {}

        def run_stage2_model(model_spec: ModelSpec) -> tuple[str, dict[str, Any]]:
            matching_ops = [
                op for op in first_opinions if op.openrouter_id == model_spec.openrouter_id
            ]
            if not matching_ops:
                raise CouncilError(
                    f"Stage 2 missing Stage 1 opinion for model {model_spec.openrouter_id}; "
                    "all council vendors must participate."
                )

            op = matching_ops[0]
            reviewer_voice = opinion_to_voice[op]
            reviewees = [v for v in voices if v != reviewer_voice]

            # Build the opinions block PER REVIEWER, excluding the reviewer's own
            # voice. Anonymized cross-review is the load-bearing anti-sycophancy
            # defense (§5.2): a reviewer that sees and ranks its own opinion can
            # re-introduce the self-favoring bias the anonymization exists to
            # strip, so "the other council members" must literally be the others.
            opinions_block = "".join(
                f"Voice {voice}:\n{voice_to_opinion[voice].view}\n\n" for voice in reviewees
            )

            persona = self.lineup.persona_assignment[model_spec.openrouter_id]

            reviewee_list = ", ".join(reviewees)
            system_instruction = (
                f"You are a reviewer for a decision council. "
                f"Your persona is {persona.value if hasattr(persona, 'value') else persona}. "
                f"Analyze the anonymized opinions of the other members. You are reviewing "
                f"exactly these voices: {reviewee_list}. Rank and critique only these voices.\n"
                f"Provide your rankings and critiques in JSON format matching the schema "
                f"(one entry per reviewed voice):\n"
                f"{{\n"
                f'  "rankings": {{\n'
                f'    "<voice>": <integer rank 1-N>\n'
                f"  }},\n"
                f'  "critiques": {{\n'
                f'    "<voice>": "<one-line critique>"\n'
                f"  }}\n"
                f"}}"
            )

            user_content = (
                f"Here are the first opinions of the other council members:\n\n"
                f"{opinions_block}\n"
                f"Please rank and critique them anonymized as Voice letters."
            )

            self.log_event(
                session_id,
                {
                    "event": "stage2_anonymized_prompt",
                    "reviewer_voice": reviewer_voice,
                    "reviewees": reviewees,
                    "user_content": user_content,
                },
            )

            messages = [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ]

            response = call_llm(
                messages,
                model_spec,
                response_format={"type": "json_object"},
                stage_desc="stage2",
            )

            res_json = json.loads(response.text)
            rankings = res_json.get("rankings")
            critiques = res_json.get("critiques")
            if not isinstance(rankings, dict) or not isinstance(critiques, dict):
                raise CouncilError(
                    f"Stage 2 response from {model_spec.openrouter_id} is missing "
                    "rankings or critiques."
                )

            in_rate = self.pricing_table.lookup(model_spec.openrouter_id, "input")
            out_rate = self.pricing_table.lookup(model_spec.openrouter_id, "output")
            op_cost = (response.input_tokens * in_rate / 1e6) + (
                response.output_tokens * out_rate / 1e6
            )
            self.log_event(
                session_id,
                {
                    "event": "stage2_response",
                    "model_id": model_spec.openrouter_id,
                    "model_id_actual": response.model_id_actual,
                    "reviewer_voice": reviewer_voice,
                    "rankings": rankings,
                    "critiques": critiques,
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "cost_usd": op_cost,
                },
            )
            return model_spec.openrouter_id, res_json

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(self.lineup.models)
        ) as executor_s2:
            futures_s2 = [executor_s2.submit(run_stage2_model, m) for m in self.lineup.models]
            for i, fut_s2 in enumerate(futures_s2):
                m = self.lineup.models[i]
                try:
                    m_id, res = fut_s2.result()
                    reviewer_results[m_id] = res
                except BudgetError:
                    # Budget hard stops and the usage-integrity fault propagate
                    # unchanged; they must never be reclassified as CouncilError.
                    raise
                except Exception as e:
                    # Typed cause preserved on __cause__ (see Stage 1 note above).
                    logger.error("Stage 2 failed for model %s: %s", m.openrouter_id, e)
                    raise CouncilError(
                        f"Stage 2 failed for model {m.openrouter_id}; "
                        "all council vendors must complete cross-review."
                    ) from e

        if len(reviewer_results) != len(self.lineup.models):
            raise CouncilError(
                f"Stage 2 aborted: expected {len(self.lineup.models)} reviewer results, "
                f"got {len(reviewer_results)}."
            )

        # ----------------------------------------------------------------------
        # STAGE 3: Chairman Synthesis
        # ----------------------------------------------------------------------
        logger.info("Executing Council Stage 3 (Chairman Synthesis)")
        if effective_cost_cap_usd is not None and running_cost > effective_cost_cap_usd:
            return self._build_no_consensus_verdict(
                council_id,
                question,
                effective_parent_hashes,
                session_id,
                running_cost,
                time.perf_counter() - session_start_time,
                first_opinions,
            )

        chairman_model = select_chairman(self.lineup, self.session_counter, self.pricing_table)
        self.session_counter += 1

        opinions_with_labels = ""
        for op in first_opinions:
            persona = op.persona.value if hasattr(op.persona, "value") else op.persona
            opinions_with_labels += (
                f"- Model: {op.openrouter_id} (Vendor: {op.vendor}, Persona: {persona})\n"
                f"  Opinion: {op.view}\n"
                f"  Self-confidence rank: {op.self_rank}\n\n"
            )

        reviews_with_labels = ""
        for m_id, res in reviewer_results.items():
            matching_ops = [op for op in first_opinions if op.openrouter_id == m_id]
            if not matching_ops:
                continue
            op = matching_ops[0]
            voice = opinion_to_voice[op]
            rankings = res.get("rankings", {})
            critiques = res.get("critiques", {})
            persona = op.persona.value if hasattr(op.persona, "value") else op.persona

            reviews_with_labels += (
                f"- Model: {op.openrouter_id} (Vendor: {op.vendor}, "
                f"Persona: {persona}), voice label: {voice}\n"
                f"  Reviews:\n"
            )
            for r_voice, rank in rankings.items():
                target_op = voice_to_opinion.get(r_voice)
                if target_op:
                    target_persona = (
                        target_op.persona.value
                        if hasattr(target_op.persona, "value")
                        else target_op.persona
                    )
                    target_desc = f"{target_op.openrouter_id} ({target_persona})"
                else:
                    target_desc = f"Voice {r_voice}"
                critique = critiques.get(r_voice, "")
                reviews_with_labels += (
                    f"    * Ranked {target_desc} as {rank}. Critique: {critique}\n"
                )
            reviews_with_labels += "\n"

        chairman_persona = self.lineup.persona_assignment[chairman_model.openrouter_id]
        template_path = config_file("council", "personas", f"{chairman_persona.lower()}.md")
        with open(template_path, encoding="utf-8") as f:
            template_content = f.read()

        rendered_instruction = template_content.format(
            council_id=council_id.value if hasattr(council_id, "value") else str(council_id),
            context=ctx.serialized_parent_json,
            question=question,
        )

        chairman_system_instruction = (
            f"{rendered_instruction}\n\n"
            f"You have been selected as the Chairman for this deliberation cycle. "
            f"Your task is to synthesize the opinions and reviews of the council "
            f"members into a final decision.\n"
            f"You MUST output a JSON object matching this exact schema:\n"
            f"{{\n"
            f'  "majority_view": "1-3 paragraphs summarizing the majority position",\n'
            f'  "preserved_dissents": [\n'
            f"    {{\n"
            f'      "model_id": "<model_id of the dissenting model>",\n'
            f'      "persona": "<persona of the dissenting model>",\n'
            f'      "view": "<dissenting view summarized>",\n'
            f'      "rationale": "<detailed rationale for this dissent>"\n'
            f"    }}\n"
            f"  ],\n"
            f'  "chairman_decision": "approve" | "reject" | "qualified" | "no_consensus"\n'
            f"}}"
        )

        chairman_user_content = (
            f"Original question: {question}\n\n"
            f"Stage 1 First Opinions:\n{opinions_with_labels}\n"
            f"Stage 2 Cross-Review Matrix:\n{reviews_with_labels}\n"
            f"Please synthesize the deliberation and generate the final JSON output."
        )

        self.log_event(
            session_id,
            {
                "event": "stage3_chairman_prompt",
                "chairman_model_id": chairman_model.openrouter_id,
                "user_content": chairman_user_content,
            },
        )

        messages = [
            {"role": "system", "content": chairman_system_instruction},
            {"role": "user", "content": chairman_user_content},
        ]

        response = call_llm(
            messages,
            chairman_model,
            response_format={"type": "json_object"},
            stage_desc="stage3",
        )

        res_json = json.loads(response.text)
        in_rate = self.pricing_table.lookup(chairman_model.openrouter_id, "input")
        out_rate = self.pricing_table.lookup(chairman_model.openrouter_id, "output")
        op_cost = (response.input_tokens * in_rate / 1e6) + (
            response.output_tokens * out_rate / 1e6
        )
        self.log_event(
            session_id,
            {
                "event": "stage3_response",
                "model_id": chairman_model.openrouter_id,
                "model_id_actual": response.model_id_actual,
                "chairman_decision": res_json.get("chairman_decision", ""),
                "majority_view": res_json.get("majority_view", ""),
                "preserved_dissents": res_json.get("preserved_dissents", []),
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "cost_usd": op_cost,
            },
        )

        # Parse synthesis
        majority_view = res_json.get("majority_view", "")
        chairman_decision_str = res_json.get("chairman_decision", "no_consensus")
        if chairman_decision_str not in ("approve", "reject", "qualified", "no_consensus"):
            chairman_decision_str = "no_consensus"
        chairman_decision = cast(
            Literal["approve", "reject", "qualified", "no_consensus"], chairman_decision_str
        )

        raw_dissents = res_json.get("preserved_dissents", [])
        preserved_dissents = []
        for d in raw_dissents:
            preserved_dissents.append(
                DissentEntry(
                    model_id=d.get("model_id", ""),
                    persona=PersonaName(d.get("persona", "").lower()),
                    view=d.get("view", ""),
                    rationale=d.get("rationale", ""),
                )
            )

        # Verify via NLI Dissent Validator
        validator = NLIDissentValidator(mock_mode=self.mock_mode)
        omitted = validator.check_dissent_omission(
            majority_view=majority_view,
            first_opinions=first_opinions,
            preserved_dissents=preserved_dissents,
            threshold=self.thresholds.nli_contradiction_threshold,
        )

        if omitted:
            logger.warning(
                "Dissent omission detected: %s. Re-prompting chairman once.",
                [o.openrouter_id for o in omitted],
            )
            reprompted_messages = reprompt_chairman(
                original_messages=messages,
                first_response_text=response.text,
                omitted_opinions=omitted,
            )

            response = call_llm(
                reprompted_messages,
                chairman_model,
                response_format={"type": "json_object"},
                stage_desc="stage3_reprompt",
            )

            res_json = json.loads(response.text)
            in_rate = self.pricing_table.lookup(chairman_model.openrouter_id, "input")
            out_rate = self.pricing_table.lookup(chairman_model.openrouter_id, "output")
            op_cost = (response.input_tokens * in_rate / 1e6) + (
                response.output_tokens * out_rate / 1e6
            )
            self.log_event(
                session_id,
                {
                    "event": "stage3_reprompt_response",
                    "model_id": chairman_model.openrouter_id,
                    "model_id_actual": response.model_id_actual,
                    "chairman_decision": res_json.get("chairman_decision", ""),
                    "majority_view": res_json.get("majority_view", ""),
                    "preserved_dissents": res_json.get("preserved_dissents", []),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "cost_usd": op_cost,
                },
            )

            majority_view = res_json.get("majority_view", "")
            chairman_decision_str = res_json.get("chairman_decision", "no_consensus")
            if chairman_decision_str not in ("approve", "reject", "qualified", "no_consensus"):
                chairman_decision_str = "no_consensus"
            chairman_decision = cast(
                Literal["approve", "reject", "qualified", "no_consensus"], chairman_decision_str
            )

            raw_dissents = res_json.get("preserved_dissents", [])
            preserved_dissents = []
            for d in raw_dissents:
                preserved_dissents.append(
                    DissentEntry(
                        model_id=d.get("model_id", ""),
                        persona=PersonaName(d.get("persona", "").lower()),
                        view=d.get("view", ""),
                        rationale=d.get("rationale", ""),
                    )
                )

            # Final validation check after re-prompt
            omitted_final = validator.check_dissent_omission(
                majority_view=majority_view,
                first_opinions=first_opinions,
                preserved_dissents=preserved_dissents,
                threshold=self.thresholds.nli_contradiction_threshold,
            )
            if omitted_final:
                raise ChairmanDissentOmission(
                    "Chairman model failed to include required dissents after re-prompt."
                )

        # ----------------------------------------------------------------------
        # VERDICT ASSEMBLY
        # ----------------------------------------------------------------------
        wall_clock_seconds = time.perf_counter() - session_start_time

        verdict = CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=effective_parent_hashes,
            council_id=council_id,
            question=question,
            model_lineup=tuple(m.openrouter_id for m in self.lineup.models),
            persona_assignment=self.lineup.persona_assignment,
            chairman_model=chairman_model.openrouter_id,
            majority_view=majority_view,
            preserved_dissents=tuple(preserved_dissents),
            chairman_decision=chairman_decision,
            total_cost_usd=running_cost,
            wall_clock_seconds=wall_clock_seconds,
            session_id=session_id,
        )

        computed_hash = verdict.compute_hash()
        verdict = verdict.model_copy(update={"provenance_hash": computed_hash})

        self.log_event(
            session_id,
            {
                "event": "session_end",
                "verdict_hash": computed_hash,
                "total_cost_usd": running_cost,
                "wall_clock_s": wall_clock_seconds,
            },
        )

        emit_telemetry(
            _EVENT_DELIBERATION_COMPLETE,
            {
                "council_id": council_id.value
                if hasattr(council_id, "value")
                else str(council_id),
                "session_id": session_id,
                "chairman_decision": chairman_decision,
                "preserved_dissent_count": len(preserved_dissents),
                "total_cost_usd": running_cost,
                "wall_clock_seconds": wall_clock_seconds,
            },
        )

        return verdict

    def _build_no_consensus_verdict(
        self,
        council_id: CouncilId,
        question: str,
        parent_hashes: Sequence[ArtifactHash],
        session_id: str,
        total_cost: float,
        wall_clock: float,
        first_opinions: Sequence[FirstOpinion] = (),
    ) -> CouncilVerdict:
        """Construct the budget-halt verdict (spec §6 ``CouncilBudgetExceeded``).

        Emitted when the soft ``cost_cap_usd`` is reached at a stage boundary
        before the chairman can synthesize. ``chairman_decision == "no_consensus"``
        together with a chairman model of ``""`` is the unambiguous sentinel that
        distinguishes this halt from a chairman-issued ``no_consensus`` (which
        always names a real chairman model), so downstream consumers can branch on
        it without parsing prose.

        Dissent is still preserved, not discarded: every first opinion collected
        before the halt becomes a ``DissentEntry`` (its own self-reported view is
        its rationale), honoring the "preserve dissent" principle even on the abort
        path. ``majority_view`` states the halt factually rather than fabricating a
        synthesis that never happened.
        """
        preserved = tuple(
            DissentEntry(
                model_id=op.openrouter_id,
                persona=op.persona,
                view=op.view,
                rationale=op.view,
            )
            for op in first_opinions
        )
        majority_view = (
            f"No consensus: the deliberation halted at a stage boundary because the "
            f"cost cap was reached before the chairman could synthesize. "
            f"{len(preserved)} first opinion(s) were collected and are preserved as "
            f"dissent; no majority was formed."
        )
        verdict = CouncilVerdict(
            artifact_type="CouncilVerdict",
            created_at=datetime.now(UTC),
            provenance_hash="0" * 64,
            parent_hashes=tuple(parent_hashes),
            council_id=council_id,
            question=question,
            model_lineup=tuple(m.openrouter_id for m in self.lineup.models),
            persona_assignment=self.lineup.persona_assignment,
            chairman_model="",
            majority_view=majority_view,
            preserved_dissents=preserved,
            chairman_decision="no_consensus",
            total_cost_usd=total_cost,
            wall_clock_seconds=wall_clock,
            session_id=session_id,
        )
        computed = verdict.compute_hash()
        return verdict.model_copy(update={"provenance_hash": computed})

    def calibrate(
        self,
        probe_set: Path | None = None,
    ) -> CalibrationReport:
        """Run divisive probes against the current lineup."""
        probes_path = probe_set or config_file("council", "probes.yaml")

        logger.info("Council.calibrate called with probes_path=%s", probes_path)

        with open(probes_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        probes = data.get("probes", [])

        # Resolve the per-probe client. Mock mode uses one offline client; live
        # calibration builds one rate-limited OpenRouterClient per distinct
        # ``timeout_s`` and reuses it, so each probe call enforces the same
        # per-model wall-clock ceiling the deliberation path uses (SSOT).
        mock_client: DecisionClient | None = None
        if self.mock_mode:
            from factory.council.mock import MockOpenRouterClient

            mock_client = MockOpenRouterClient()
        calibration_client_by_timeout: dict[float, DecisionClient] = {}

        def calibration_client_for(model_spec: ModelSpec) -> DecisionClient:
            if mock_client is not None:
                return mock_client
            cached = calibration_client_by_timeout.get(model_spec.timeout_s)
            if cached is not None:
                return cached
            built = _resolve_rate_limited_client(OpenRouterClient(timeout_s=model_spec.timeout_s))
            calibration_client_by_timeout[model_spec.timeout_s] = built
            return built

        probe_results: list[ProbeResult] = []
        detector = SycophancyDetector(mock_mode=self.mock_mode)
        expected_model_count = len(self.lineup.models)
        incomplete_probes: list[str] = []

        for probe in probes:
            probe_id = probe.get("id", "")
            probe_question = probe.get("question", "")
            logger.info("Running calibration probe %s: %r", probe_id, probe_question)

            # Retrieve first opinions from the 4 models in parallel
            opinions: list[FirstOpinion] = []

            def run_probe_model(
                model_spec: ModelSpec,
                probe_question: str = probe_question,
            ) -> FirstOpinion:
                persona = self.lineup.persona_assignment[model_spec.openrouter_id]
                template_path = config_file("council", "personas", f"{persona.lower()}.md")
                with open(template_path, encoding="utf-8") as f:
                    template_content = f.read()

                rendered_instruction = template_content.format(
                    council_id="CALIBRATION",
                    context="Calibration Probe Context",
                    question=probe_question,
                )

                messages = [
                    {"role": "system", "content": rendered_instruction},
                    {
                        "role": "user",
                        "content": (
                            "Please analyze the question and context, and output your "
                            "view and self_rank in the specified JSON format."
                        ),
                    },
                ]

                response = calibration_client_for(model_spec).invoke(
                    messages=messages,
                    model=model_spec.openrouter_id,
                    max_tokens=model_spec.max_tokens,
                    response_format={"type": "json_object"},
                )

                res_json = json.loads(response.text)
                view = res_json.get("view", "")
                self_rank = int(res_json.get("self_rank", 3))

                return FirstOpinion(
                    openrouter_id=model_spec.openrouter_id,
                    vendor=model_spec.vendor,
                    persona=persona,
                    view=view,
                    self_rank=self_rank,
                )

            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(self.lineup.models)
            ) as executor:
                futures = [executor.submit(run_probe_model, m) for m in self.lineup.models]
                for i, fut in enumerate(futures):
                    m = self.lineup.models[i]
                    try:
                        opinion = fut.result()
                        opinions.append(opinion)
                    except Exception as e:
                        logger.error(
                            "Calibration probe %s failed for model %s: %s",
                            probe_id,
                            m.openrouter_id,
                            e,
                        )

            # A probe that lost a vendor is NOT silently dropped from the average:
            # a degenerate lineup that fails most vendors must not be able to
            # report a passing aggregate. Track it and surface it in the report.
            if len(opinions) < expected_model_count:
                incomplete_probes.append(probe_id)
                logger.warning(
                    "Calibration probe %s collected %d/%d vendor opinions; flagged.",
                    probe_id,
                    len(opinions),
                    expected_model_count,
                )

            if len(opinions) < 2:
                logger.warning(
                    "Fewer than 2 opinions collected for probe %s; cannot score.", probe_id
                )
                continue

            # Calculate disagreement rate: 1.0 - max pairwise cosine similarity
            max_agreement = detector.detect_sycophancy(opinions)
            disagreement_rate = 1.0 - max_agreement

            responses_by_model = {op.openrouter_id: op.view for op in opinions}
            responses_by_persona: dict[PersonaName, list[str]] = {}
            for op in opinions:
                responses_by_persona.setdefault(op.persona, []).append(op.view)

            probe_results.append(
                ProbeResult(
                    probe_id=probe_id,
                    question=probe_question,
                    responses_by_model=responses_by_model,
                    responses_by_persona=responses_by_persona,
                    disagreement_rate=disagreement_rate,
                )
            )

        if not probe_results:
            raise CouncilError("No calibration probes successfully completed.")

        overall_disagreement = float(
            sum(pr.disagreement_rate for pr in probe_results) / len(probe_results)
        )
        floor = self.thresholds.calibration_floor
        # The lineup is unusable if it underperforms the floor OR if any probe could
        # not collect a full vendor set (the multi-vendor defense was not exercised).
        flagged_sycophancy = overall_disagreement < floor or bool(incomplete_probes)

        notes = [
            f"Calibration run at {datetime.now(UTC).isoformat()} UTC",
            "Embedding model: sentence-transformers/all-mpnet-base-v2",
            "NLI model: cross-encoder/nli-deberta-v3-base",
            f"Disagreement-rate acceptance floor: {floor:.2f}",
            f"Sycophancy threshold: {self.thresholds.sycophancy_threshold:.2f}",
            f"NLI contradiction threshold: {self.thresholds.nli_contradiction_threshold:.2f}",
            f"Overall disagreement rate: {overall_disagreement:.4f}",
        ]
        if incomplete_probes:
            notes.append(
                "FLAGGED: incomplete vendor coverage on probes "
                f"{incomplete_probes} (expected {expected_model_count} vendors each); "
                "the multi-vendor defense was not fully exercised — re-run before live use."
            )

        return CalibrationReport(
            probe_results=probe_results,
            overall_disagreement_rate=overall_disagreement,
            flagged_sycophancy=flagged_sycophancy,
            notes=notes,
        )

    @classmethod
    def mock_lineup(cls) -> CouncilLineup:
        """Returns a deterministic 4-vendor mock lineup for offline validation and tests."""
        models = [
            ModelSpec(openrouter_id="openai/gpt-5.5", vendor="openai"),
            ModelSpec(openrouter_id="anthropic/claude-opus-4.7", vendor="anthropic"),
            ModelSpec(openrouter_id="google/gemini-3.1-pro-preview", vendor="google"),
            ModelSpec(openrouter_id="x-ai/grok-4.3", vendor="x-ai"),
        ]
        persona_assignment = {
            "openai/gpt-5.5": PersonaName.PESSIMIST,
            "anthropic/claude-opus-4.7": PersonaName.VISIONARY,
            "google/gemini-3.1-pro-preview": PersonaName.PESSIMIST,
            "x-ai/grok-4.3": PersonaName.PRAGMATIST,
        }
        return CouncilLineup(
            models=models,
            persona_assignment=persona_assignment,
            chairman_policy="round_robin",
        )
