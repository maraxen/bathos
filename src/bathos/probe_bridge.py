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
    "PROBE_RECORD_JSON_SCHEMA",
    "CONTRACT_VERSION",
    "paired_configs",
    "_decode_fields",
)

__all__ = list(_EXPORTED)


def _load_probe_module(module_name: str = "cisternal_core.probe") -> Any:
    """Import and return *module_name*, or raise a clear ImportError."""
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise ImportError(
            "bathos.probe_bridge requires cisternal-core>=0.1.0 "
            "(module 'cisternal_core.probe' is not installed). "
            "Install cisternal-core or add it to PYTHONPATH."
        ) from exc


def __getattr__(name: str) -> Any:
    if name not in _EXPORTED:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = _load_probe_module("cisternal_core.probe")
    if hasattr(mod, name):
        return getattr(mod, name)
    if name == "_decode_fields":
        record_mod = _load_probe_module("cisternal_core.probe.record")
        return getattr(record_mod, name)
    return getattr(mod, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTED))
