# checkpoint.py — Atomic, crash-safe persistence primitives for the registry.
#
# The surrogate store layout (surrogates/<observable>/<model_id>/{model.bin,
# card.json, ood_detector.bin, training_set_hash.txt, feature_schema.json}) must be
# written durably: a torn write (crash mid-save) must never leave a half-written
# card.json that then reads as corrupt and halts the registry at startup. These
# helpers write via a temp file + fsync + atomic os.replace so a reader either sees
# the old bytes or the complete new bytes, never a partial file.
#
# Model rollback (runbook §4 "new model worse") is handled at the metadata layer by
# SurrogateRegistry.activate flipping the single active card; the previous card and
# its model.bin stay on disk for audit. There is therefore no file-content rollback
# primitive here — activation is the rollback mechanism.

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger("factory.surrogate.checkpoint")


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Atomically write ``payload`` to ``path`` (temp file + fsync + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp_file:
            temp_file.write(payload)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_path = Path(temp_file.name)
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write ``text`` (UTF-8) to ``path``."""
    atomic_write_bytes(path, text.encode("utf-8"))


__all__ = ["atomic_write_bytes", "atomic_write_text"]
