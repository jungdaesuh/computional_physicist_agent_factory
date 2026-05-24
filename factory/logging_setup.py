# logging_setup.py — single entry point for application logging configuration.
#
# Modules across the factory create loggers with ``logging.getLogger(__name__)``
# and emit through them, but nothing ever installed a root handler, set a level,
# or chose a format on the runtime path. As a result application logs inherited
# uvicorn's default handler at a hardcoded level and could not be shipped to a
# JSON aggregator or have their verbosity tuned per environment.
#
# ``configure_logging`` is the one place that wires the root logger: it is called
# once at process entry (server startup, CLI ``main``). It is idempotent so a
# re-entrant CLI or a test harness can call it repeatedly without stacking
# handlers. Every record routed through the installed handler passes a
# secret-redacting filter, so a stray token in a log argument never lands in the
# log stream — internal observability included.

from __future__ import annotations

import json
import logging
import logging.config
import os
import re

__all__ = [
    "LOG_FORMAT_ENV_VAR",
    "LOG_LEVEL_ENV_VAR",
    "SecretRedactingFilter",
    "configure_logging",
]

# Environment variable naming the root log level (e.g. ``DEBUG``/``INFO``).
# Infrastructure config: verbosity is an operations decision, not a code one.
LOG_LEVEL_ENV_VAR = "FACTORY_LOG_LEVEL"
# Environment variable selecting structured output: ``json`` for line-delimited
# JSON (log aggregators), anything else for human-readable text.
LOG_FORMAT_ENV_VAR = "FACTORY_LOG_FORMAT"

_DEFAULT_LEVEL = "INFO"
_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_REDACTED = "***REDACTED***"

# Patterns for credential material this system actually handles. Ordered most- to
# least-specific; each replaces the secret value while preserving surrounding
# structure so a log line stays readable after redaction.
#   - ``sk-or-...`` / ``sk-...``: OpenRouter and OpenAI-style API keys.
#   - ``Bearer <token>``: HTTP Authorization header values.
#   - ``<key>=<value>``: any identifier ending in ``key``/``token``/``secret``/
#     ``password`` (e.g. ``api_key``, ``access_token``, ``OPENROUTER_API_KEY``),
#     plus ``mailto``, in a free-form message or captured URL/query string.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-or-[A-Za-z0-9._\-]+"), _REDACTED),
    (re.compile(r"sk-[A-Za-z0-9._\-]{8,}"), _REDACTED),
    (re.compile(r"(?i)(bearer)\s+[A-Za-z0-9._\-]+"), rf"\1 {_REDACTED}"),
    (
        re.compile(
            r"(?i)([\w-]*(?:key|token|secret|password)|mailto)"
            r"(\"?\s*[=:]\s*\"?)([^\s\"',&]+)"
        ),
        rf"\1\2{_REDACTED}",
    ),
)


def _redact(text: str) -> str:
    """Return ``text`` with any recognized credential material masked."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks credential material in the rendered message.

    Installed on the root handler so it covers application *and* third-party log
    records routed through it. It rewrites ``record.msg`` to the fully rendered,
    redacted string and clears ``record.args`` so downstream formatting cannot
    re-expose an un-redacted positional argument. Mutating the record in place is
    the standard ``logging.Filter`` contract for transforming records.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        rendered = record.getMessage()
        redacted = _redact(rendered)
        record.msg = redacted
        record.args = None
        return True


class _JsonFormatter(logging.Formatter):
    """Render each record as one line of JSON for log aggregators.

    Emits the stable operational fields (timestamp, level, logger, message) and
    appends a redacted ``exc_info`` when present so tracebacks ship in-band
    without leaking secrets the exception text may carry.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info is not None:
            payload["exc_info"] = _redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def _resolve_level(level: str | None) -> str:
    """Resolve the effective level: explicit arg > env var > INFO default."""
    chosen = level or os.environ.get(LOG_LEVEL_ENV_VAR) or _DEFAULT_LEVEL
    return chosen.upper()


def _resolve_json_format(json_format: bool | None) -> bool:
    """Resolve structured output: explicit arg > ``FACTORY_LOG_FORMAT`` > text."""
    if json_format is not None:
        return json_format
    return os.environ.get(LOG_FORMAT_ENV_VAR, "").strip().lower() == "json"


def configure_logging(level: str | None = None, *, json_format: bool | None = None) -> None:
    """Configure the root logger for the process. Idempotent.

    Args:
        level: Root log level name (``"DEBUG"``/``"INFO"``/...). When ``None``,
            falls back to ``$FACTORY_LOG_LEVEL`` then ``"INFO"``.
        json_format: ``True`` for line-delimited JSON, ``False`` for text.
            When ``None``, falls back to ``$FACTORY_LOG_FORMAT == "json"`` then
            text.

    Installs exactly one stderr handler carrying a :class:`SecretRedactingFilter`
    via ``dictConfig`` (``disable_existing_loggers`` off, so module loggers
    created at import time keep working). Re-invocation replaces the handler set
    rather than appending, so repeated calls never duplicate log lines.
    """
    resolved_level = _resolve_level(level)
    use_json = _resolve_json_format(json_format)
    formatter: dict[str, object] = (
        {"()": f"{_JsonFormatter.__module__}.{_JsonFormatter.__qualname__}"}
        if use_json
        else {"format": _TEXT_FORMAT}
    )
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "redact_secrets": {
                    "()": f"{SecretRedactingFilter.__module__}.{SecretRedactingFilter.__qualname__}"
                }
            },
            "formatters": {"factory": formatter},
            "handlers": {
                "stderr": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stderr",
                    "formatter": "factory",
                    "filters": ["redact_secrets"],
                }
            },
            "root": {"level": resolved_level, "handlers": ["stderr"]},
        }
    )
