"""Public exports for the RAG Writer module (spec 011).

Other modules import the Writer, its config/report types, and the typed error
hierarchy from ``factory.writer`` — never from internal files.
"""

from factory.writer.api import (
    MODULE_CONTRACT,
    Writer,
    describe_contract,
)
from factory.writer.errors import (
    CitationFabrication,
    ContextOverflow,
    LatexCompileFailed,
    NoCouncilVerdictsToEmbed,
    PaperStoreEmpty,
    WriterError,
)
from factory.writer.mock import MockLLMClient
from factory.writer.types import (
    CitationAuditReport,
    ContextBundle,
    RetrievalConfig,
    WriterConfig,
)

__all__ = [
    "MODULE_CONTRACT",
    "CitationAuditReport",
    "CitationFabrication",
    "ContextBundle",
    "ContextOverflow",
    "LatexCompileFailed",
    "MockLLMClient",
    "NoCouncilVerdictsToEmbed",
    "PaperStoreEmpty",
    "RetrievalConfig",
    "Writer",
    "WriterConfig",
    "WriterError",
    "describe_contract",
]
