"""Static AST safety gate (validate_python_safety) — the security control.

This is the fail-closed layer that runs BEFORE any untrusted code is written or
executed. Syntax-only validation is NOT a security gate; these tests assert the
denylist behavior the sandbox depends on.
"""

from __future__ import annotations

import pytest

from factory.genver.config import load_import_allowlist
from factory.genver.tools import validate_python_safety


@pytest.fixture(scope="module")
def allowed() -> frozenset[str]:
    return load_import_allowlist()


def test_benign_scientific_harness_passes(allowed: frozenset[str]) -> None:
    src = (
        "import math\n"
        "import numpy as np\n"
        "x = np.linspace(0, 1, 10)\n"
        "open('result.json', 'w').write(str(float(x.sum())))\n"
    )
    assert validate_python_safety(src, allowed).valid


@pytest.mark.parametrize(
    "src",
    [
        "import socket\n",
        "import subprocess\n",
        "import ctypes\n",
        "import mmap\n",
        "from urllib import request\n",
        "import threading\n",
        "import pickle\n",
    ],
)
def test_denied_imports_are_rejected(src: str, allowed: frozenset[str]) -> None:
    """Raw-syscall / network / native-code modules are denied regardless of allowlist."""
    result = validate_python_safety(src, allowed)
    assert not result.valid
    assert "denied" in result.diagnostic or "allowlist" in result.diagnostic


def test_unlisted_import_default_denied(allowed: frozenset[str]) -> None:
    """An import not on the allowlist is rejected (default-deny), e.g. PyYAML."""
    result = validate_python_safety("import yaml\n", allowed)
    assert not result.valid
    assert "allowlist" in result.diagnostic


@pytest.mark.parametrize(
    "src",
    [
        "eval('1+1')\n",
        "exec('x=1')\n",
        "compile('x', 'f', 'exec')\n",
        "__import__('os')\n",
    ],
)
def test_dynamic_execution_builtins_rejected(src: str, allowed: frozenset[str]) -> None:
    assert not validate_python_safety(src, allowed).valid


@pytest.mark.parametrize(
    "src",
    [
        "import os\nos.system('ls')\n",
        "import os\nos.popen('ls')\n",
        "import os\nos.fork()\n",
    ],
)
def test_dangerous_os_attrs_rejected(src: str, allowed: frozenset[str]) -> None:
    """os is importable (for os.path) but os.system / os.fork / os.popen are denied."""
    assert not validate_python_safety(src, allowed).valid


@pytest.mark.parametrize(
    "src",
    [
        "open('/etc/passwd', 'w').write('x')\n",
        "open('../escape.txt', 'w').write('x')\n",
        "open('a/../../b.txt', 'w').write('x')\n",
    ],
)
def test_write_escape_open_rejected(src: str, allowed: frozenset[str]) -> None:
    assert not validate_python_safety(src, allowed).valid


def test_write_inside_sandbox_allowed(allowed: frozenset[str]) -> None:
    assert validate_python_safety("open('result.txt', 'w').write('x')\n", allowed).valid


def test_syntax_error_is_a_violation(allowed: frozenset[str]) -> None:
    """A non-parseable harness is never safe to run."""
    result = validate_python_safety("def (:\n", allowed)
    assert not result.valid
    assert "syntax" in result.diagnostic


def test_empty_allowlist_loader_fails_closed(tmp_path: object) -> None:
    """An absent allowlist file is a loud GenVerConfigError, not a silent allow-all."""
    from pathlib import Path

    from factory.genver.errors import GenVerConfigError

    missing = Path(str(tmp_path)) / "nope.yaml"
    with pytest.raises(GenVerConfigError):
        load_import_allowlist(missing)
