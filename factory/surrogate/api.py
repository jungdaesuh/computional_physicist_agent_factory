# api.py — SurrogateRegistry: the public G3 cheap-probe surface (spec 010 §3).
#
# This module is the SOLE producer of SurrogateProbeResult. It owns the surrogate
# lifecycle: train a real backend from EvidenceLedger rows, persist it with a
# metadata card, and at inference time predict a value + calibrated uncertainty,
# run the MANDATORY OOD check, and gate pass/fail against a baseline with the
# observable's directionality and margin. OOD or low-confidence candidates NEVER
# earn a pass — they escalate to the G4 oracle (the §10.6 defense).
#
# What changed vs. the prior toy:
#   - Real pluggable model family (factory.surrogate.models), >=1 sklearn RF wired
#     end-to-end via real fit/predict (was a hand-rolled pure-Python kNN).
#   - The SSOT feature extractor (factory.surrogate.features.extract_features) turns
#     the candidate ExperimentSpec into a FEATURE_SCHEMA dim-4 vector; ledger
#     training rows carry vectors built by the SAME extractor (W4) -> the 3-vs-4
#     mismatch is permanently gone (one schema, one extractor, validated at the
#     boundary).
#   - Baseline comparison gates pass/fail (spec G3 "must beat the baseline"): a
#     candidate predicted worse-than-baseline in the observable's direction CANNOT
#     pass.
#   - OOD is the spec's PCA + leave-one-out kNN with the cutoff cached at train time
#     (factory.surrogate.ood), honouring the §10.6 FPR=1-p guarantee.

from __future__ import annotations

import hashlib
import io
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import joblib
import numpy as np

from factory.artifacts import (
    FEATURE_SCHEMA,
    ArtifactHash,
    ExperimentSpec,
    HypothesisId,
    SurrogateProbeResult,
    UncertaintyBlock,
)
from factory.ledger import LedgerTrainingRow
from factory.ledger import TrainingDataQuery as LedgerTrainingDataQuery
from factory.module_contracts import ModuleContract
from factory.surrogate.checkpoint import atomic_write_bytes, atomic_write_text
from factory.surrogate.errors import (
    ModelLoadFailed,
    NoTrainedSurrogate,
    TrainingSetTooSmall,
)
from factory.surrogate.events import (
    EVENT_ESCALATION,
    EVENT_PREDICT,
    EVENT_TRAINED,
    emit_event,
)
from factory.surrogate.features import extract_features
from factory.surrogate.metrics import held_out_metrics
from factory.surrogate.models import FloatArray, build_backend
from factory.surrogate.ood import OODDetector, fit_ood_detector
from factory.surrogate.types import (
    Directionality,
    OODReport,
    SurrogateCard,
    SurrogateKind,
    TrainingDataQuery,
)

logger = logging.getLogger("factory.surrogate.api")

_ZERO_HASH = "0" * 64


class LedgerReader(Protocol):
    """The narrow read view this module consumes (spec 010 §3 import contract).

    Structural type: the spec-012 ``EvidenceLedgerReader`` satisfies it, and tests can
    inject a stand-in without subclassing the concrete ledger. This module is a pure
    consumer — it only calls ``query_observable`` (dependency inversion: surrogate
    depends on the read contract, not the SQLite-backed implementation).
    """

    def query_observable(
        self, q: LedgerTrainingDataQuery
    ) -> Sequence[LedgerTrainingRow]: ...

# File names inside surrogates/<observable>/<model_id>/ (spec 010 §4 layout).
_MODEL_FILE = "model.bin"
_DETECTOR_FILE = "ood_detector.bin"
_CARD_FILE = "card.json"
_TRAINING_HASH_FILE = "training_set_hash.txt"
_FEATURE_SCHEMA_FILE = "feature_schema.json"

# Default per-observable knobs used when train() is not told otherwise (spec 010
# §5.3/§5.4/§5.6). All are recorded on the card so they are auditable + tunable.
_DEFAULT_CONFIDENCE_FLOOR = 1.0
_DEFAULT_OOD_PERCENTILE = 0.95
_DEFAULT_KNN_K = 5
_DEFAULT_MARGIN_K = 2.0
_DEFAULT_DIRECTIONALITY: Directionality = "higher_is_better"
# Retrain proposal trigger: >= this many new ledger rows since trained_at (§5.5).
_RETRAIN_ROW_THRESHOLD = 25

MODULE_CONTRACT = ModuleContract(
    module_name="surrogate",
    spec_id="010",
    responsibility=(
        "Evaluate cheap surrogate probes before escalating candidates to oracle simulation."
    ),
    required_inputs=("ExperimentSpec", "CandidateFeatures"),
    produced_outputs=("SurrogateProbeResult",),
)


def describe_contract() -> ModuleContract:
    """Return the stable public contract for this module."""
    return MODULE_CONTRACT


def _training_set_hash(rows: Sequence[LedgerTrainingRow]) -> ArtifactHash:
    """sha256 over the sorted provenance hashes (order-independent; spec 010 §5.2)."""
    joined = "\n".join(sorted(str(row.provenance_hash) for row in rows))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _feature_hash(values: tuple[float, ...]) -> str:
    """Stable content hash of a feature vector (provenance for the probe result)."""
    return hashlib.sha256(",".join(repr(v) for v in values).encode("utf-8")).hexdigest()


def _beats_baseline(
    *,
    predicted: float,
    sigma: float,
    baseline: float,
    directionality: Directionality,
    margin_k: float,
) -> bool:
    """Whether the predicted value with a ``margin_k``-sigma margin strictly beats baseline.

    Spec 010 §5.6: the surrogate's job is to cheaply RULE OUT losers, so the margin
    is applied PESSIMISTICALLY — the candidate must beat the baseline even in its
    worst-case direction. higher_is_better -> (pred - k*sigma) > baseline;
    lower_is_better -> (pred + k*sigma) < baseline. Tight margins therefore fail
    (and the caller escalates) rather than pass.
    """
    if directionality == "higher_is_better":
        return predicted - margin_k * sigma > baseline
    return predicted + margin_k * sigma < baseline


class SurrogateRegistry:
    """Lookup + lifecycle for trained surrogates (spec 010 §3)."""

    def __init__(
        self,
        store_root: Path = Path("surrogates"),
        evidence_ledger_handle: LedgerReader | None = None,
        mock_mode: bool = False,
    ) -> None:
        logger.info(
            "SurrogateRegistry.__init__(store_root=%s, mock_mode=%s)", store_root, mock_mode
        )
        self._store_root = store_root
        self._ledger = evidence_ledger_handle
        self._mock_mode = mock_mode

    # -- store-layout helpers ------------------------------------------------

    def _observable_dir(self, observable: str) -> Path:
        return self._store_root / observable

    def _model_dir(self, observable: str, model_id: str) -> Path:
        return self._observable_dir(observable) / model_id

    def _load_card(self, card_path: Path) -> SurrogateCard:
        try:
            return SurrogateCard.model_validate_json(card_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ModelLoadFailed(
                f"corrupt or incompatible surrogate card: {exc}", path=str(card_path)
            ) from exc

    def _all_cards(self, observable: str) -> list[SurrogateCard]:
        observable_dir = self._observable_dir(observable)
        if not observable_dir.is_dir():
            return []
        cards: list[SurrogateCard] = []
        for card_path in sorted(observable_dir.glob(f"*/{_CARD_FILE}")):
            cards.append(self._load_card(card_path))
        return cards

    def _active_card(self, observable: str) -> SurrogateCard:
        actives = [card for card in self._all_cards(observable) if card.active]
        if not actives:
            raise NoTrainedSurrogate(f"no active surrogate for observable {observable!r}")
        if len(actives) > 1:
            # Exactly one active card per observable is an invariant; a second
            # active card is a corrupt store, not a recoverable state.
            raise ModelLoadFailed(
                f"{len(actives)} active cards for observable {observable!r} (expected 1)",
                path=str(self._observable_dir(observable)),
            )
        return actives[0]

    def _load_backend(self, observable: str, model_id: str) -> object:
        model_path = self._model_dir(observable, model_id) / _MODEL_FILE
        try:
            return joblib.load(model_path)
        except (OSError, ValueError, KeyError) as exc:
            raise ModelLoadFailed(
                f"corrupt or incompatible model.bin: {exc}", path=str(model_path)
            ) from exc

    def _load_detector(self, observable: str, model_id: str) -> OODDetector:
        detector_path = self._model_dir(observable, model_id) / _DETECTOR_FILE
        try:
            return OODDetector.model_validate_json(detector_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ModelLoadFailed(
                f"corrupt or incompatible ood_detector.bin: {exc}", path=str(detector_path)
            ) from exc

    # -- training ------------------------------------------------------------

    def train(
        self,
        observable: str,
        kind: SurrogateKind,
        query: TrainingDataQuery,
        operator_approval_token: str,
        *,
        directionality: Directionality = _DEFAULT_DIRECTIONALITY,
        confidence_floor: float = _DEFAULT_CONFIDENCE_FLOOR,
        ood_threshold_percentile: float = _DEFAULT_OOD_PERCENTILE,
        ood_knn_k: int = _DEFAULT_KNN_K,
        baseline_margin_k: float = _DEFAULT_MARGIN_K,
        notes: str = "",
    ) -> SurrogateCard:
        """Train a new surrogate from EvidenceLedger rows; persist under ``store_root``.

        Phase A guard: a non-empty ``operator_approval_token`` is REQUIRED — no silent
        retrain (spec 010 §5.5). Raises ``TrainingSetTooSmall`` when fewer than
        ``query.min_rows`` rows match. The new card is persisted ``active=false``;
        call ``activate`` after the held-out metrics and OOD calibration pass.
        """
        if not operator_approval_token.strip():
            raise PermissionError(
                "train() requires a non-empty operator_approval_token (Phase A guard)"
            )
        if self._ledger is None:
            raise RuntimeError("SurrogateRegistry.train requires an evidence_ledger_handle")

        rows = self._ledger.query_observable(_to_ledger_query(query))
        if len(rows) < query.min_rows:
            raise TrainingSetTooSmall(
                f"observable {observable!r}: {len(rows)} rows < min_rows {query.min_rows}"
            )

        x, y = _stack_rows(rows)
        backend = build_backend(kind)
        backend.fit(x, y)
        detector = fit_ood_detector(
            x, knn_k=ood_knn_k, percentile=ood_threshold_percentile
        )
        metrics = held_out_metrics(x, y, kind)
        training_hash = _training_set_hash(rows)
        trained_at = datetime.now(UTC).isoformat()
        model_id = f"{kind}-{training_hash[:12]}"

        card = SurrogateCard(
            model_id=model_id,
            observable=observable,
            surrogate_kind=kind,
            training_set_hash=training_hash,
            n_training_examples=len(rows),
            feature_schema_version=FEATURE_SCHEMA.version,
            trained_at=trained_at,
            metrics=metrics,
            ood_detector_kind=detector.detector_kind,  # type: ignore[arg-type]
            ood_threshold_percentile=ood_threshold_percentile,
            ood_pca_components=detector.pca_components,
            ood_knn_k=detector.knn_k,
            confidence_floor=confidence_floor,
            directionality=directionality,
            baseline_margin_k=baseline_margin_k,
            active=False,
            notes=notes,
        )
        self._persist(observable, model_id, backend, detector, card, training_hash)
        emit_event(
            EVENT_TRAINED,
            {
                "observable": observable,
                "model_id": model_id,
                "n_training_examples": len(rows),
                "training_set_hash": training_hash,
                **metrics,
            },
        )
        return card

    def _persist(
        self,
        observable: str,
        model_id: str,
        backend: object,
        detector: OODDetector,
        card: SurrogateCard,
        training_hash: ArtifactHash,
    ) -> None:
        model_dir = self._model_dir(observable, model_id)
        model_dir.mkdir(parents=True, exist_ok=True)
        # sklearn estimators serialize to bytes via joblib; persist them atomically
        # alongside the (JSON) detector/card so a crash never leaves a torn store.
        buffer = io.BytesIO()
        joblib.dump(backend, buffer)
        atomic_write_bytes(model_dir / _MODEL_FILE, buffer.getvalue())
        atomic_write_text(model_dir / _DETECTOR_FILE, detector.model_dump_json(indent=2))
        atomic_write_text(model_dir / _CARD_FILE, card.model_dump_json(indent=2))
        atomic_write_text(model_dir / _TRAINING_HASH_FILE, training_hash)
        atomic_write_text(
            model_dir / _FEATURE_SCHEMA_FILE, FEATURE_SCHEMA.model_dump_json(indent=2)
        )

    def activate(self, observable: str, model_id: str) -> SurrogateCard:
        """Make ``model_id`` the sole active card for ``observable`` (spec 010 §4).

        Every other card for the observable is rewritten ``active=false`` so the
        one-active-card invariant holds. Returns the now-active card.
        """
        cards = self._all_cards(observable)
        target = next((c for c in cards if c.model_id == model_id), None)
        if target is None:
            raise NoTrainedSurrogate(
                f"no surrogate {model_id!r} for observable {observable!r} to activate"
            )
        activated: SurrogateCard | None = None
        for card in cards:
            desired = card.model_id == model_id
            if card.active == desired:
                if desired:
                    activated = card
                continue
            updated = card.model_copy(update={"active": desired})
            atomic_write_text(
                self._model_dir(observable, card.model_id) / _CARD_FILE,
                updated.model_dump_json(indent=2),
            )
            if desired:
                activated = updated
        assert activated is not None  # target exists -> it was activated above
        return activated

    # -- inference -----------------------------------------------------------

    def predict(
        self,
        observable: str,
        candidate: ExperimentSpec,
        baseline_value: float | None = None,
    ) -> SurrogateProbeResult:
        """Predict value + uncertainty + ood_flag + pass/fail vs baseline (spec 010 §5.3).

        Raises ``NoTrainedSurrogate`` if no active surrogate exists for ``observable``.
        Never raises ``OODDetected``/``SurrogateConfidenceTooLow`` — carries them as
        ``ood_flag`` / ``confidence_too_low`` and routes to ``pass_vs_baseline``.
        """
        card = self._active_card(observable)
        backend = self._load_backend(observable, card.model_id)
        detector = self._load_detector(observable, card.model_id)

        feature_vector = extract_features(candidate)
        x = np.array([feature_vector.values], dtype=np.float64)
        feature_hash = _feature_hash(feature_vector.values)

        distance, _nearest = detector.score(feature_vector.values)
        ood_flag = detector.is_ood(distance)
        ood_percentile = card.ood_threshold_percentile * 100.0

        y_pred, sigma = backend.predict_with_uncertainty(x)  # type: ignore[attr-defined]
        confidence_too_low = sigma > card.confidence_floor

        decision = self._decide(
            ood_flag=ood_flag,
            confidence_too_low=confidence_too_low,
            predicted=y_pred,
            sigma=sigma,
            baseline_value=baseline_value,
            card=card,
        )
        if decision == "escalate":
            emit_event(
                EVENT_ESCALATION,
                {
                    "observable": observable,
                    "model_id": card.model_id,
                    "ood_flag": ood_flag,
                    "confidence_too_low": confidence_too_low,
                },
            )
        emit_event(
            EVENT_PREDICT,
            {
                "observable": observable,
                "model_id": card.model_id,
                "ood_flag": ood_flag,
                "predicted_value": y_pred,
                "uncertainty": sigma,
                "training_set_hash": str(card.training_set_hash),
            },
        )

        return _build_probe_result(
            hypothesis_id=candidate.hypothesis_id,
            experiment_spec_hash=candidate.provenance_hash,
            observable=observable,
            predicted_value=y_pred,
            sigma=sigma,
            ood_flag=ood_flag,
            ood_percentile=ood_percentile,
            decision=decision,
            confidence_too_low=confidence_too_low,
            baseline_value=baseline_value,
            model_id=card.model_id,
            feature_hash=feature_hash,
            training_set_hash=card.training_set_hash,
        )

    def _decide(
        self,
        *,
        ood_flag: bool,
        confidence_too_low: bool,
        predicted: float,
        sigma: float,
        baseline_value: float | None,
        card: SurrogateCard,
    ) -> str:
        """Resolve pass_vs_baseline (spec 010 §5.3 step 7 + §5.6 directionality)."""
        # OOD or low-confidence candidates NEVER earn a pass (spec 010 §5.4 §10.6).
        if ood_flag or confidence_too_low:
            return "escalate"
        # No baseline -> the surrogate cannot certify "beats baseline" -> escalate
        # (defensive; spec 010 §5.3 step 7).
        if baseline_value is None:
            return "escalate"
        if _beats_baseline(
            predicted=predicted,
            sigma=sigma,
            baseline=baseline_value,
            directionality=card.directionality,
            margin_k=card.baseline_margin_k,
        ):
            return "pass"
        return "fail"

    def ood_check(self, observable: str, candidate: ExperimentSpec) -> OODReport:
        """Run only the OOD check; no value prediction (spec 010 §3; used by spec 003)."""
        card = self._active_card(observable)
        detector = self._load_detector(observable, card.model_id)
        feature_vector = extract_features(candidate)
        distance, nearest = detector.score(feature_vector.values)
        return OODReport(
            observable=observable,
            model_id=card.model_id,
            ood_flag=detector.is_ood(distance),
            distance_metric=detector.distance_metric,
            distance_value=distance,
            threshold_distance=detector.threshold_distance,
            nearest_training_indices=nearest,
        )

    def list_models(self, observable: str | None = None) -> Sequence[SurrogateCard]:
        """Return cards for every registered surrogate (optionally one observable)."""
        if observable is not None:
            return tuple(self._all_cards(observable))
        if not self._store_root.is_dir():
            return ()
        cards: list[SurrogateCard] = []
        for observable_dir in sorted(self._store_root.iterdir()):
            if observable_dir.is_dir():
                cards.extend(self._all_cards(observable_dir.name))
        return tuple(cards)

    def retrain_proposed(self, observable: str, new_row_count: int) -> bool:
        """Whether a retrain should be PROPOSED (spec 010 §5.5; operator still gates).

        Phase A: a trigger only proposes — the operator must still call ``train``
        with a token. Fires when >= ``_RETRAIN_ROW_THRESHOLD`` new rows have
        accumulated for the observable since the active card was trained, or when no
        surrogate exists yet.
        """
        try:
            self._active_card(observable)
        except NoTrainedSurrogate:
            return True
        return new_row_count >= _RETRAIN_ROW_THRESHOLD

    @classmethod
    def mock_registry(cls) -> SurrogateRegistry:
        """Deterministic fixture registry for tests (spec 010 §3; offline dev)."""
        return cls(store_root=Path("surrogates"), evidence_ledger_handle=None, mock_mode=True)


def _to_ledger_query(query: TrainingDataQuery) -> LedgerTrainingDataQuery:
    """Map the spec-010 query object onto the ledger's narrow read-view query.

    The ledger owns its own TrainingDataQuery shape; the surrogate's richer query
    (min_rows/simulator_family/max_rows) is enforced here, with the observable +
    simulator family + row cap pushed down to the ledger filter.
    """
    return LedgerTrainingDataQuery(
        observable=query.observable,
        simulator_id=query.simulator_family,
        limit=query.max_rows if query.max_rows is not None else 10_000,
    )


def _stack_rows(rows: Sequence[LedgerTrainingRow]) -> tuple[FloatArray, FloatArray]:
    """Stack ledger training rows into validated (X, y) matrices.

    Every row's feature vector is checked against FEATURE_SCHEMA arity at this
    boundary, so a ledger row built with the wrong dimension fails loudly here.
    """
    feature_rows: list[tuple[float, ...]] = []
    targets: list[float] = []
    for row in rows:
        values = tuple(float(v) for v in row.feature_vector)
        FEATURE_SCHEMA.validate_vector(values)
        feature_rows.append(values)
        targets.append(float(row.true_value))
    x = np.array(feature_rows, dtype=np.float64)
    y = np.array(targets, dtype=np.float64)
    return x, y


def _build_probe_result(
    *,
    hypothesis_id: HypothesisId,
    experiment_spec_hash: ArtifactHash,
    observable: str,
    predicted_value: float,
    sigma: float,
    ood_flag: bool,
    ood_percentile: float,
    decision: str,
    confidence_too_low: bool,
    baseline_value: float | None,
    model_id: str,
    feature_hash: str,
    training_set_hash: ArtifactHash,
) -> SurrogateProbeResult:
    """Assemble a self-consistent SurrogateProbeResult (spec 010 §3.1)."""
    uncertainty = UncertaintyBlock(
        metric_name=observable,
        point_estimate=predicted_value,
        ci_lower=predicted_value - 1.96 * sigma,
        ci_upper=predicted_value + 1.96 * sigma,
        ci_method="t_interval",
        n_seeds=1,
    )
    result = SurrogateProbeResult(
        artifact_type="SurrogateProbeResult",
        created_at=datetime.now(UTC),
        provenance_hash=_ZERO_HASH,
        parent_hashes=(experiment_spec_hash,),
        hypothesis_id=hypothesis_id,
        experiment_spec_hash=experiment_spec_hash,
        predicted_value=predicted_value,
        uncertainty=uncertainty,
        ood_flag=ood_flag,
        ood_distance_percentile=ood_percentile,
        pass_vs_baseline=decision,  # type: ignore[arg-type]
        surrogate_model_id=model_id,
        feature_vector_hash=feature_hash,
        baseline_value=baseline_value,
        confidence_too_low=confidence_too_low,
        training_set_hash=training_set_hash,
    )
    return result.model_copy(update={"provenance_hash": result.compute_hash()})


__all__ = [
    "MODULE_CONTRACT",
    "OODReport",
    "SurrogateCard",
    "SurrogateRegistry",
    "TrainingDataQuery",
    "describe_contract",
]
