"""Paths as they are stored in compared-call and loaded-files records (WP12c).

A stored path must not carry a username and must compare across machines:

- the home directory collapses to ``~``;
- a file under a ``site-packages`` or ``dist-packages`` directory is stored relative to that root,
  as ``<site-packages>/...``;
- a file under the interpreter's standard library is stored as ``<stdlib>/...``.

The secret scan (the env-capture value patterns) applies to the paths that are NOT under a package
or standard-library root. Those prefixes contain ordinary words that match the short token patterns
(for example ``gh[pousr]_`` matches ``highs_``), so the scan would only produce false hits there. A
hit replaces that one path with ``redacted:secret_pattern``; the rest of the record is kept.

Standard library only.
"""

from __future__ import annotations

import os
import sysconfig
from functools import lru_cache

REDACTED = "redacted:secret_pattern"
_PACKAGE_DIRS = ("site-packages", "dist-packages")


@lru_cache(maxsize=1)
def _stdlib_root() -> str | None:
    try:
        return os.path.realpath(sysconfig.get_paths()["stdlib"])
    except (KeyError, OSError, ValueError):
        return None


def _under_package_root(path: str) -> str | None:
    """The part of *path* after the last package directory, or None."""
    parts = path.replace("\\", "/").split("/")
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] in _PACKAGE_DIRS:
            return "<site-packages>/" + "/".join(parts[index + 1 :])
    return None


def _collapse_prefix(candidate: str, root: str, prefix: str) -> str | None:
    if candidate == root:
        return prefix
    if root != os.sep and candidate.startswith(root + os.sep):
        return prefix + candidate[len(root) :]
    return None


def display_path(raw: str) -> str:
    """The stored form of *raw* (no secret scan). Never raises."""
    try:
        path = os.path.abspath(raw)
        real = os.path.realpath(raw)
    except (TypeError, ValueError, OSError):
        return raw
    for candidate in (path, real):
        site = _under_package_root(candidate)
        if site is not None:
            return site
    stdlib = _stdlib_root()
    if stdlib:
        shown = _collapse_prefix(real, os.path.realpath(stdlib), "<stdlib>")
        if shown is not None:
            return shown
    home = os.path.expanduser("~")
    if home and home != "~":
        for candidate, root in ((path, os.path.abspath(home)), (real, os.path.realpath(home))):
            shown = _collapse_prefix(candidate, root, "~")
            if shown is not None:
                return shown
    return path


def path_for_record(raw: str) -> str:
    """The stored form of *raw*, with the secret scan applied where it applies. Never raises.

    The scan is refused (fail closed, as ``redacted``) when the pattern set cannot be loaded.
    """
    shown = display_path(raw)
    if shown.startswith(("<site-packages>/", "<stdlib>")):
        return shown
    try:
        from bathos.env_capture import _SECRET_VALUE_RE
    except Exception:  # noqa: BLE001 - fail closed
        return REDACTED
    return REDACTED if _SECRET_VALUE_RE.search(shown) else shown
