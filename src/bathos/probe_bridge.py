"""Thin delegation bridge to ``cisternal_core.probe`` (WP27).

``bathos`` never vendors ``claims.py`` or ``record.py``. All probe-record and
claim-validity symbols delegate directly to ``cisternal_core.probe`` when
``cisternal-core`` is installed, and fail loudly with an actionable
``ImportError`` otherwise.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTED = (
    "ProbeRecord",
    "ClaimClass",
    "ClaimValidityError",
    "assert_claim_supported",
    "permitted_claims",
    "select_sources",
)

__all__ = list(_EXPORTED)


def _load_probe_module() -> Any:
    """Import and return ``cisternal_core.probe``, or raise a clear ImportError."""
    try:
        return importlib.import_module("cisternal_core.probe")
    except ImportError as exc:
        raise ImportError(
            "bathos.probe_bridge requires cisternal-core>=0.1.0 "
            "(module 'cisternal_core.probe' is not installed). "
            "Install cisternal-core or add it to PYTHONPATH."
        ) from exc


def __getattr__(name: str) -> Any:
    if name not in _EXPORTED:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(_load_probe_module(), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTED))
