"""Thin MCP tool bodies for ``registry_*`` tools (WP10a + WP10b).

``bathos.mcp`` registers the tools and delegates here. Errors come back as the
standard MCP envelope ``{"ok": False, "error", "error_code", "resolution_hint"}``.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode
from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
    resolve_start_dir,
)
from bathos.registry.alias_map import (
    lint_alias_map,
    load_alias_map,
    load_deferred_ids,
    load_not_plumbed_allowlist,
)
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors.python_ast import CheckoutError, PythonAstConfig
from bathos.registry.models import ReferenceSurface
from bathos.registry.proving import load_outcomes_jsonl, run_proving_tests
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
    return {
        "ok": False,
        "error": str(exc),
        "error_code": code.value,
        "resolution_hint": RESOLUTION_HINTS[code],
    }


def _load_structured(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if path.suffix.lower() == ".toml" else json.loads(text)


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
        cfg_obj: PythonAstConfig | dict[str, Any] | None = None
        if config_path:
            raw = _load_structured(Path(config_path))
            if not isinstance(raw, dict):
                raise ValueError(f"Extractor config {config_path} must be a mapping")
            cfg_obj = (
                PythonAstConfig.from_dict(raw.get("python_ast", raw))
                if extractor == "python_ast"
                else dict(raw)
            )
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


def registry_lint_envelope(
    alias_map_path: str = "",
    *,
    registry_id: str = "",
    surface_path: str = "",
    not_plumbed_path: str = "",
    deferred_ids_path: str = "",
    proving_outcomes_path: str = "",
    family: str = "",
    extension_prefix: str = "",
    allow_empty_notes: bool = False,
    allow_missing_tests: bool = False,
    parity_store: str = "",
) -> dict[str, Any]:
    """Run :func:`lint_alias_map` and return an MCP-safe envelope."""
    try:
        ref_surface: ReferenceSurface | None = None
        if surface_path:
            raw_surf = _load_structured(Path(surface_path))
            if not isinstance(raw_surf, dict):
                raise ValueError(f"Surface file {surface_path} must be an object")
            ref_surface = ReferenceSurface.from_dict(raw_surf)

        if registry_id and not alias_map_path:
            store, _res = require_parity_store(explicit=parity_store or None)
            snap = load_registry(store, registry_id)
            entries = snap.alias_map
            if ref_surface is None:
                ref_surface = snap.surface
        elif alias_map_path:
            upstream_refs = {k.ref for k in ref_surface.knobs} if ref_surface is not None else None
            entries = load_alias_map(
                alias_map_path,
                family=family or None,
                upstream_refs=upstream_refs if family else None,
            )
            if registry_id and ref_surface is None:
                store, _res = require_parity_store(
                    explicit=parity_store or None,
                    start_dir=resolve_start_dir(alias_map_path),
                )
                ref_surface = load_registry(store, registry_id).surface
        else:
            raise ValueError("Provide alias_map_path or registry_id")

        not_plumbed_set = (
            load_not_plumbed_allowlist(not_plumbed_path) if not_plumbed_path else None
        )
        deferred_set = load_deferred_ids(deferred_ids_path) if deferred_ids_path else None
        outcomes_map: dict[str, bool] | None = None
        if proving_outcomes_path:
            states = load_outcomes_jsonl(proving_outcomes_path)
            outcomes_map = {nid: (st == "passed") for nid, st in states.items()}

        res = lint_alias_map(
            entries,
            surface=ref_surface,
            not_plumbed=not_plumbed_set,
            deferred_ids=deferred_set,
            extension_prefix=extension_prefix or None,
            proving_outcomes=outcomes_map,
            require_notes=not allow_empty_notes,
            require_tests=not allow_missing_tests,
        )
    except _MCP_ERRORS as exc:
        return _error_envelope(exc)
    return res.to_dict()


def registry_prove_envelope(
    alias_map_path: str = "",
    *,
    registry_id: str = "",
    repo_root: str = "",
    outcomes_path: str = "",
    not_plumbed_path: str = "",
    family: str = "",
    fail_on_not_covered: bool = False,
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
) -> dict[str, Any]:
    """Run :func:`run_proving_tests` and return an MCP-safe envelope."""
    try:
        entries_arg: Any = alias_map_path or None
        if alias_map_path and family:
            entries_arg = load_alias_map(alias_map_path, family=family)
        res = run_proving_tests(
            entries_arg,
            registry_id=registry_id or None,
            repo_root=repo_root or None,
            outcomes_path=outcomes_path or None,
            allowlist_path=not_plumbed_path or None,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            project_slug=project_slug,
            fail_on_not_covered=fail_on_not_covered,
        )
    except _MCP_ERRORS as exc:
        return _error_envelope(exc)
    return {"ok": res.exit_code == 0, **res.to_dict()}
