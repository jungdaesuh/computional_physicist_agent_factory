# __init__.py — Public exports for the surrogate module (spec 010).
#
# Other modules import from `factory.surrogate`, not from internal files. The G3
# state machine imports `run_surrogate_probe`; the ledger wave (W4) and the G3 gate
# import the SSOT `extract_features`; operators/tests use `SurrogateRegistry`.

import logging

from factory.surrogate.api import (
    MODULE_CONTRACT,
    SurrogateRegistry,
    describe_contract,
)
from factory.surrogate.errors import (
    ModelLoadFailed,
    NoTrainedSurrogate,
    OODDetected,
    SurrogateConfidenceTooLow,
    SurrogateError,
    TrainingSetTooSmall,
)
from factory.surrogate.features import extract_features
from factory.surrogate.probe import run_surrogate_probe
from factory.surrogate.types import (
    Directionality,
    FeatureVector,
    OODReport,
    SurrogateCard,
    SurrogateKind,
    TrainingDataQuery,
)

logger = logging.getLogger("factory.surrogate")

__all__: list[str] = [
    "Directionality",
    "FeatureVector",
    "MODULE_CONTRACT",
    "ModelLoadFailed",
    "NoTrainedSurrogate",
    "OODDetected",
    "OODReport",
    "SurrogateCard",
    "SurrogateConfidenceTooLow",
    "SurrogateError",
    "SurrogateKind",
    "SurrogateRegistry",
    "TrainingDataQuery",
    "TrainingSetTooSmall",
    "describe_contract",
    "extract_features",
    "run_surrogate_probe",
]
