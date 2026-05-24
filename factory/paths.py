# paths.py — single source of truth for locating the bundled ``config/`` tree.
#
# Every gate loads infrastructure config (council lineup, budget caps, pricing
# table, selector weights, gate definitions, genver sandbox limits) from the
# repository's ``config/`` directory. That directory lives at the repo root,
# OUTSIDE the importable ``factory`` package, so the historical CWD-relative
# ``Path("config/...")`` loads only resolved when the process happened to start
# in the source checkout. An installed wheel, or a service manager that sets a
# different working directory, found nothing and crashed deep inside a gate.
#
# This module centralizes resolution so callers never hardcode a layout. The
# directory is resolved once (deployment-chosen override > data shipped inside
# the wheel > the dev checkout) and the answer is reused for the process
# lifetime; callers ask only for the logical file they need.

from __future__ import annotations

import os
from functools import lru_cache
from importlib import resources
from pathlib import Path

__all__ = ["CONFIG_DIR_ENV_VAR", "ConfigDirNotFound", "config_dir", "config_file"]

# Environment variable that overrides config discovery. Set it to an absolute
# directory to point the factory at an out-of-tree config tree (e.g. a mounted
# ConfigMap or a per-environment overlay). Infrastructure config: the deployment
# environment, not the code, owns this location.
CONFIG_DIR_ENV_VAR = "FACTORY_CONFIG_DIR"

# Inside an installed wheel the repo-root ``config/`` tree is force-included
# under this package as ``factory/config`` (see
# ``[tool.hatch.build.targets.wheel.force-include]`` in pyproject.toml). We
# anchor on the ``factory`` package itself (always importable) and navigate to
# the ``config`` child, so resolution does not depend on ``factory.config``
# being its own importable (namespace) package.
_PACKAGE_ANCHOR = "factory"
_PACKAGED_CONFIG_CHILD = "config"

# Dev fallback: ``factory/paths.py`` -> ``parents[1]`` is the repo root, whose
# ``config/`` is the editable-install / source-checkout copy.
_REPO_ROOT_CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


class ConfigDirNotFound(RuntimeError):
    """Raised when no ``config/`` directory can be located.

    This is an infrastructure integrity boundary: a missing config tree means
    every downstream gate would load nothing and silently run on in-code
    defaults (re-opening budget headroom, dropping the council lineup, etc.).
    Resolution failure is therefore loud, with the locations that were tried.
    """


def _env_override_dir() -> Path | None:
    """Return the validated ``FACTORY_CONFIG_DIR`` override, or ``None`` if unset.

    A set-but-invalid override is a misconfiguration the operator must see, not
    something to silently skip past to a fallback — so a value pointing at a
    non-directory raises rather than degrading to the packaged/dev copy.
    """
    raw = os.environ.get(CONFIG_DIR_ENV_VAR)
    if raw is None or raw == "":
        return None
    candidate = Path(raw)
    if not candidate.is_dir():
        raise ConfigDirNotFound(
            f"{CONFIG_DIR_ENV_VAR}={raw!r} does not point to an existing directory"
        )
    return candidate


def _packaged_config_dir() -> Path | None:
    """Return the wheel-bundled ``config/`` directory, or ``None`` if not packaged.

    Uses ``importlib.resources`` (the standard packaged-data API) rather than a
    filesystem guess so it works whether the package is an editable checkout or
    an installed wheel. Returns ``None`` (rather than raising) when the data was
    not shipped, so resolution can fall through to the dev checkout.
    """
    try:
        traversable = resources.files(_PACKAGE_ANCHOR) / _PACKAGED_CONFIG_CHILD
    except (ModuleNotFoundError, FileNotFoundError):
        return None
    # ``resources.files`` returns a Traversable; for a regular (non-zipped)
    # install it is a real directory path. A zip-imported package would not be,
    # but this project is installed unzipped, so a concrete path is expected.
    candidate = traversable if isinstance(traversable, Path) else Path(str(traversable))
    return candidate if candidate.is_dir() else None


@lru_cache(maxsize=1)
def config_dir() -> Path:
    """Return the directory that holds the factory's bundled ``config/`` tree.

    Resolution order (first match wins):
      1. ``FACTORY_CONFIG_DIR`` env override (deployment-chosen; must exist).
      2. The ``config/`` tree shipped inside the installed wheel.
      3. The repo-root ``config/`` of a source checkout (dev / CI fallback).

    The result is cached for the process lifetime; the chosen location does not
    change while the process runs.

    Raises:
        ConfigDirNotFound: none of the three locations resolved.
    """
    override = _env_override_dir()
    if override is not None:
        return override
    packaged = _packaged_config_dir()
    if packaged is not None:
        return packaged
    if _REPO_ROOT_CONFIG_DIR.is_dir():
        return _REPO_ROOT_CONFIG_DIR
    raise ConfigDirNotFound(
        "Could not locate the factory config directory. Tried "
        f"${CONFIG_DIR_ENV_VAR} (unset/invalid), the packaged "
        f"{_PACKAGE_ANCHOR}/{_PACKAGED_CONFIG_CHILD} data, and {_REPO_ROOT_CONFIG_DIR}."
    )


def config_file(*parts: str) -> Path:
    """Return the path to a config file under the bundled ``config/`` tree.

    ``parts`` are joined under :func:`config_dir`; e.g.
    ``config_file("council", "lineup.yaml")`` or ``config_file("budget.yaml")``.

    The returned path is NOT asserted to exist — loaders that treat an absent
    file as "use in-code defaults" (budget, genver) must keep that behavior,
    while loaders that require the file raise their own integrity error on a
    missing read. This function only resolves the location.
    """
    return config_dir().joinpath(*parts)
