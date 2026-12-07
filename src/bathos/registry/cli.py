"""``bth registry`` CLI commands (spec 261123 §4, WP10a)."""

from __future__ import annotations

import json
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import cyclopts

from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
    resolve_start_dir,
)
from bathos.registry.aminx_adapter import load_aminx_fixtures
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors.python_ast import (
    CheckoutError,
    PythonAstConfig,
    extract_knobs_run,
)
from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    ReferenceSurface,
    RegistrySnapshot,
)
from bathos.registry.store import (
    RegistryIntegrityError,
    list_drift_records,
    load_registry,
    save_registry,
)

registry_app = cyclopts.App(
    name="registry",
    help="Knob and axis registry commands: extract, build, show, drift, import-aminx (spec §4).",
)

_CLI_ERRORS = (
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


def _fail(exc: Exception, *, json_out: bool) -> None:
    if json_out:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
    else:
        print(f"Error: {exc}", file=sys.stderr)
    raise SystemExit(1) from None


def _load_structured_file(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".toml":
        return tomllib.loads(text)
    return json.loads(text)


def _load_python_ast_config(
    config_path: str,
    *,
    repo: str = "",
    extract_argparse: bool = False,
) -> PythonAstConfig:
    if config_path:
        raw = _load_structured_file(Path(config_path))
        if not isinstance(raw, dict):
            raise ValueError(f"Extractor config in {config_path} must be a mapping/table")
        cfg_data = dict(raw.get("python_ast", raw))
        if repo and not cfg_data.get("repo"):
            cfg_data["repo"] = repo
        return PythonAstConfig.from_dict(cfg_data)
    if not repo:
        raise ValueError("--repo is required when --config is not provided")
    return PythonAstConfig(repo=repo, extract_argparse=extract_argparse)


def _load_alias_entries(path_str: str) -> tuple[AliasEntry, ...]:
    if not path_str:
        return ()
    raw = _load_structured_file(Path(path_str))
    rows = raw.get("row", raw.get("alias_map", [])) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"Alias map file {path_str} must contain a list or [[row]] table")
    return tuple(AliasEntry.from_dict(item) for item in rows)


def _load_axis_entries(path_str: str) -> tuple[AxisEntry, ...]:
    if not path_str:
        return ()
    raw = _load_structured_file(Path(path_str))
    rows = raw.get("axis", raw.get("axes", [])) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"Axes file {path_str} must contain a list or [[axis]] table")
    return tuple(AxisEntry.from_dict(item) for item in rows)


@registry_app.command(name="extract")
def registry_extract_cmd(
    checkout: str = "",
    *,
    commit: str,
    repo: str = "",
    config: str = "",
    extract_argparse: bool = True,
    checkout_env: str = "",
    out: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Run pure-AST knob extraction from an explicit clean checkout at pinned *commit*."""
    try:
        ast_cfg = _load_python_ast_config(
            config,
            repo=repo,
            extract_argparse=extract_argparse,
        )
        surface, run_id = extract_knobs_run(
            checkout or None,
            commit,
            ast_cfg,
            checkout_env_var=checkout_env or None,
            catalog_dir=catalog_dir or None,
            out_path=out or None,
            project_slug=project_slug,
        )
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "run_id": run_id,
        "commits": surface.commits,
        "extractor": surface.extractor,
        "extractor_sha256": surface.extractor_sha256,
        "knob_count": len(surface.knobs),
        "unresolved_count": len(surface.unresolved),
        "out": str(Path(out).resolve()) if out else None,
        "surface": surface.to_dict(),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"extracted {len(surface.knobs)} knob(s) "
            f"(unresolved={len(surface.unresolved)}, run_id={run_id})"
        )


@registry_app.command(name="build")
def registry_build_cmd(
    *,
    surface: str,
    alias_map: str = "",
    axes: str = "",
    config: str = "",
    family: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Build and store a content-addressed registry snapshot from surface/alias/axes artifacts."""
    try:
        surface_raw = _load_structured_file(Path(surface))
        if not isinstance(surface_raw, dict):
            raise ValueError(f"Surface file {surface} must be a JSON/TOML object")
        ref_surface = ReferenceSurface.from_dict(surface_raw)
        alias_entries = _load_alias_entries(alias_map)
        axis_entries = _load_axis_entries(axes)
        cfg_dict: dict[str, Any] | None = None
        if config:
            cfg_obj = _load_structured_file(Path(config))
            if not isinstance(cfg_obj, dict):
                raise ValueError(f"Config file {config} must be an object")
            cfg_dict = dict(cfg_obj.get("python_ast", cfg_obj))

        snapshot = RegistrySnapshot.build(
            surface=ref_surface,
            alias_map=alias_entries,
            axes=axis_entries,
            family=family,
            created_at=datetime.now(UTC).isoformat(),
        )
        store, _res = require_parity_store(
            explicit=parity_store or None,
            start_dir=resolve_start_dir(surface),
        )
        manifest_path = save_registry(store, snapshot, extraction_config=cfg_dict)
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "registry_id": snapshot.registry_id,
        "family": snapshot.family,
        "manifest_path": str(manifest_path),
        "knob_count": len(snapshot.surface.knobs),
        "alias_count": len(snapshot.alias_map),
        "axis_count": len(snapshot.axes),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"built registry {snapshot.registry_id} ({manifest_path})")


@registry_app.command(name="show")
def registry_show_cmd(
    registry_id: str,
    *,
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Show a stored registry snapshot and its recorded drift history."""
    try:
        store, _res = require_parity_store(explicit=parity_store or None)
        snapshot = load_registry(store, registry_id)
        drifts = list_drift_records(store, registry_id=snapshot.registry_id)
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    if json_out:
        payload = {
            "ok": True,
            "registry": snapshot.to_dict(),
            "drifts": [d.to_dict() for d in drifts],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return

    print(f"registry_id: {snapshot.registry_id}")
    if snapshot.family:
        print(f"family: {snapshot.family}")
    print(f"commits: {json.dumps(snapshot.surface.commits, sort_keys=True)}")
    print(
        f"counts: knobs={len(snapshot.surface.knobs)}, "
        f"aliases={len(snapshot.alias_map)}, axes={len(snapshot.axes)}, drifts={len(drifts)}"
    )
    if drifts:
        latest = drifts[-1]
        print(f"latest_drift: {latest.status_detail} ({latest.drift_run_id})")


@registry_app.command(name="drift")
def registry_drift_cmd(
    registry_id: str,
    *,
    checkout: str = "",
    checkout_env: str = "",
    upstream_checkout: str = "",
    check_upstream_head: bool = False,
    config: str = "",
    surface: str = "",
    extractor: str = "python_ast",
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Run drift verification for *registry_id*, writing a tracked run and immutable drift record."""
    try:
        cfg_obj: PythonAstConfig | None = None
        if config:
            cfg_obj = _load_python_ast_config(config)
        res = run_registry_drift(
            registry_id,
            checkout=checkout or None,
            checkout_env_var=checkout_env or None,
            upstream_checkout=upstream_checkout or None,
            check_upstream_head=check_upstream_head,
            extractor_config=cfg_obj,
            surface_path=surface or None,
            extractor_name=extractor,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            project_slug=project_slug,
        )
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps({"ok": res.exit_code == 0, **res.to_dict()}, indent=2, sort_keys=True))
    else:
        print(
            f"{res.record.status_detail} | registry={res.record.registry_id[:12]} | "
            f"run={res.bth_run_id} | record={res.record_path}"
        )
    if res.exit_code != 0:
        raise SystemExit(res.exit_code)


@registry_app.command(name="import-aminx")
def registry_import_aminx_cmd(
    surfaces_path: str,
    alias_map_path: str,
    *,
    family: str = "",
    axes: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Import ``aminx`` ``reference_surfaces.py`` and ``alias_map.toml`` read-only into the store."""
    try:
        axis_entries = _load_axis_entries(axes)
        snapshot = load_aminx_fixtures(
            surfaces_path,
            alias_map_path,
            family=family or None,
            axes=axis_entries,
            created_at=datetime.now(UTC).isoformat(),
        )
        store, _res = require_parity_store(
            explicit=parity_store or None,
            start_dir=resolve_start_dir(surfaces_path),
        )
        manifest_path = save_registry(store, snapshot)
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    payload = {
        "ok": True,
        "registry_id": snapshot.registry_id,
        "family": snapshot.family,
        "manifest_path": str(manifest_path),
        "knob_count": len(snapshot.surface.knobs),
        "alias_count": len(snapshot.alias_map),
        "axis_count": len(snapshot.axes),
    }
    if json_out:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"imported aminx ({snapshot.family}) -> {snapshot.registry_id} "
            f"(knobs={len(snapshot.surface.knobs)}, aliases={len(snapshot.alias_map)})"
        )
