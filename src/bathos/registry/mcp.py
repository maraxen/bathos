"""Thin MCP tool bodies for ``registry_drift`` and ``registry_show`` (WP10a).

``bathos.mcp`` registers the tools and delegates here. Errors come back as the
standard MCP envelope ``{"error", "error_code"}``.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
)
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors.python_ast import CheckoutError, PythonAstConfig
from bathos.registry.store import (
    RegistryIntegrityError,
    list_drift_records,
    load_registry,
)

_MCP_ERRORS = (
    CheckoutError,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    RegistryIntegrityError,
    FileNotFoundError,
    FileExistsError,
    LookupError,
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    tomllib.TOMLDecodeError,
    ValueError,
)


def _error_envelope(exc: Exception) -> dict[str, Any]:
    code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
    return {"ok": False, "error": str(exc), "error_code": code.value}


def registry_show_envelope(
    registry_id: str,
    *,
    parity_store: str = "",
) -> dict[str, Any]:
    """Read a stored registry snapshot and its drift records from the parity store."""
    try:
        store, _res = require_parity_store(explicit=parity_store or None)
        snapshot = load_registry(store, registry_id)
        drifts = list_drift_records(store, registry_id=snapshot.registry_id)
    except _MCP_ERRORS as exc:
        return _error_envelope(exc)
    return {
        "ok": True,
        "registry_id": snapshot.registry_id,
        "family": snapshot.family,
        "registry": snapshot.to_dict(),
        "drifts": [d.to_dict() for d in drifts],
    }


def registry_drift_envelope(
    registry_id: str,
    *,
    checkout: str = "",
    checkout_env: str = "",
    upstream_checkout: str = "",
    check_upstream_head: bool = False,
    config_path: str = "",
    surface_path: str = "",
    extractor: str = "python_ast",
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
) -> dict[str, Any]:
    """Execute ``run_registry_drift`` and return an MCP-safe envelope."""
    try:
        cfg_obj: PythonAstConfig | None = None
        if config_path:
            p = Path(config_path)
            raw_text = p.read_text(encoding="utf-8")
            raw = tomllib.loads(raw_text) if p.suffix.lower() == ".toml" else json.loads(raw_text)
            if not isinstance(raw, dict):
                raise ValueError(f"Extractor config {config_path} must be a mapping")
            cfg_obj = PythonAstConfig.from_dict(raw.get("python_ast", raw))
        res = run_registry_drift(
            registry_id,
            checkout=checkout or None,
            checkout_env_var=checkout_env or None,
            upstream_checkout=upstream_checkout or None,
            check_upstream_head=check_upstream_head,
            extractor_config=cfg_obj,
            surface_path=surface_path or None,
            extractor_name=extractor,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            project_slug=project_slug,
        )
    except _MCP_ERRORS as exc:
        return _error_envelope(exc)
    return {"ok": res.exit_code == 0, **res.to_dict()}
