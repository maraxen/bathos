"""``bth registry`` CLI commands (spec 261123 §4, WP10a + WP10b)."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import cyclopts

from bathos.catalog import write_run
from bathos.config import default_catalog_dir
from bathos.git import capture_git_state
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
from bathos.registry.aminx_adapter import load_aminx_fixtures
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors import load_extractor
from bathos.registry.extractors.python_ast import (
    CheckoutError,
    PythonAstConfig,
    extract_knobs_run,
    resolve_explicit_checkout,
)
from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    ReferenceSurface,
    RegistrySnapshot,
)
from bathos.registry.proving import load_outcomes_jsonl, run_proving_tests
from bathos.registry.store import (
    RegistryIntegrityError,
    list_drift_records,
    load_registry,
    save_registry,
)
from bathos.schema import Run

registry_app = cyclopts.App(
    name="registry",
    help="Knob and axis registry commands: extract, build, show, drift, lint, prove, import-aminx (spec §4).",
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


def _load_generic_extractor_config(config_path: str, *, repo: str = "") -> dict[str, Any] | None:
    if not config_path:
        return {"repo": repo} if repo else None
    raw = _load_structured_file(Path(config_path))
    if not isinstance(raw, dict):
        raise ValueError(f"Extractor config in {config_path} must be a mapping/table")
    cfg = dict(raw)
    if repo and not cfg.get("repo"):
        cfg["repo"] = repo
    return cfg


def _load_alias_entries(path_str: str) -> tuple[AliasEntry, ...]:
    if not path_str:
        return ()
    return load_alias_map(path_str)


def _load_axis_entries(path_str: str) -> tuple[AxisEntry, ...]:
    if not path_str:
        return ()
    raw = _load_structured_file(Path(path_str))
    rows = raw.get("axis", raw.get("axes", [])) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"Axes file {path_str} must contain a list or [[axis]] table")
    return tuple(AxisEntry.from_dict(item) for item in rows)


def _extract_with_plugin(
    extractor_name: str,
    checkout: str,
    *,
    commit: str,
    repo: str,
    config: str,
    checkout_env: str,
    out: str,
    catalog_dir: str,
    project_slug: str,
) -> tuple[ReferenceSurface, str]:
    resolved_checkout = resolve_explicit_checkout(
        checkout or None,
        env_var=checkout_env or None,
    )
    extractor = load_extractor(extractor_name)
    cfg_dict = _load_generic_extractor_config(config, repo=repo)
    surface = extractor.extract(resolved_checkout, commit, config=cfg_dict)

    written_outputs: list[str] = []
    if out:
        out_path = Path(out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(surface.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written_outputs.append(str(out_path))

    cat_dir = (
        Path(catalog_dir).resolve()
        if catalog_dir
        else (
            Path(os.environ["BTH_CATALOG_DIR"]).resolve()
            if os.environ.get("BTH_CATALOG_DIR")
            else default_catalog_dir()
        )
    )
    inferred_repo = repo or (next(iter(surface.commits), "") if surface.commits else "registry")
    slug = project_slug or inferred_repo
    git_state = capture_git_state(resolved_checkout)
    run = Run(
        project_slug=slug,
        command=f"bth registry extract --extractor {extractor_name} --commit {commit}",
        argv=[
            "bth",
            "registry",
            "extract",
            str(resolved_checkout),
            "--extractor",
            extractor_name,
            "--commit",
            commit,
        ],
        git_hash=str(getattr(git_state, "git_hash", commit)),
        git_branch=str(getattr(git_state, "git_branch", "unknown")),
        git_dirty=bool(getattr(git_state, "git_dirty", False)),
        exit_code=0,
        status="completed",
        output_paths=written_outputs,
        metadata=json.dumps(
            {
                "repo": inferred_repo,
                "pinned_commit": commit,
                "extractor": extractor.name,
                "extractor_sha256": surface.extractor_sha256,
                "knob_count": len(surface.knobs),
                "unresolved_count": len(surface.unresolved),
            },
            sort_keys=True,
        ),
        tags=[
            "registry_extract",
            f"repo:{inferred_repo}",
            f"extractor:{extractor.name}",
        ],
    )
    write_run(run, cat_dir)
    return surface, run.id


@registry_app.command(name="extract")
def registry_extract_cmd(
    checkout: str = "",
    *,
    commit: str,
    repo: str = "",
    config: str = "",
    extractor: str = "python_ast",
    extract_argparse: bool = True,
    checkout_env: str = "",
    out: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Run knob extraction (``python_ast`` or ``manual``) from an explicit checkout at *commit*."""
    try:
        if extractor == "python_ast":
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
        else:
            surface, run_id = _extract_with_plugin(
                extractor,
                checkout,
                commit=commit,
                repo=repo,
                config=config,
                checkout_env=checkout_env,
                out=out,
                catalog_dir=catalog_dir,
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
        cfg_obj: PythonAstConfig | dict[str, Any] | None = None
        if config:
            cfg_obj = (
                _load_python_ast_config(config)
                if extractor == "python_ast"
                else _load_generic_extractor_config(config)
            )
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


@registry_app.command(name="lint")
def registry_lint_cmd(
    alias_map: str = "",
    *,
    registry_id: str = "",
    surface: str = "",
    not_plumbed: str = "",
    deferred_ids: str = "",
    proving_outcomes: str = "",
    family: str = "",
    extension_prefix: str = "",
    allow_empty_notes: bool = False,
    allow_missing_tests: bool = False,
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Lint an alias map (bijection, evidence notes, inert safeguard, refused waivers)."""
    try:
        ref_surface: ReferenceSurface | None = None
        if surface:
            surface_raw = _load_structured_file(Path(surface))
            if not isinstance(surface_raw, dict):
                raise ValueError(f"Surface file {surface} must be a JSON/TOML object")
            ref_surface = ReferenceSurface.from_dict(surface_raw)

        entries: tuple[AliasEntry, ...]
        if registry_id and not alias_map:
            store, _res = require_parity_store(explicit=parity_store or None)
            snap = load_registry(store, registry_id)
            entries = snap.alias_map
            if ref_surface is None:
                ref_surface = snap.surface
        elif alias_map:
            upstream_refs = {k.ref for k in ref_surface.knobs} if ref_surface is not None else None
            entries = load_alias_map(
                alias_map,
                family=family or None,
                upstream_refs=upstream_refs if family else None,
            )
            if registry_id and ref_surface is None:
                store, _res = require_parity_store(
                    explicit=parity_store or None,
                    start_dir=resolve_start_dir(alias_map),
                )
                ref_surface = load_registry(store, registry_id).surface
        else:
            raise ValueError("Provide an alias_map path or --registry-id")

        not_plumbed_set = load_not_plumbed_allowlist(not_plumbed) if not_plumbed else None
        deferred_set = load_deferred_ids(deferred_ids) if deferred_ids else None
        outcomes_map: dict[str, bool] | None = None
        if proving_outcomes:
            states = load_outcomes_jsonl(proving_outcomes)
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
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    else:
        status = "PASS" if res.ok else "FAIL"
        print(
            f"alias_map lint {status}: total={res.counts['total']}, "
            f"errors={res.counts['errors']}, waivers={len(res.waivers)}, "
            f"not_covered={len(res.not_covered)}"
        )
        for issue in res.issues[:20]:
            print(f"  [{issue.code}] {issue.ref}: {issue.message}")
    if not res.ok:
        raise SystemExit(1)


@registry_app.command(name="prove")
def registry_prove_cmd(
    alias_map: str = "",
    *,
    registry_id: str = "",
    repo_root: str = "",
    outcomes: str = "",
    not_plumbed: str = "",
    family: str = "",
    fail_on_not_covered: bool = False,
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Run proving tests for ``inert`` and ``refused`` knobs and persist a tracked run."""
    try:
        entries_arg: tuple[AliasEntry, ...] | str | None = alias_map or None
        if alias_map and family:
            entries_arg = load_alias_map(alias_map, family=family)
        res = run_proving_tests(
            entries_arg,
            registry_id=registry_id or None,
            repo_root=repo_root or None,
            outcomes_path=outcomes or None,
            allowlist_path=not_plumbed or None,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            project_slug=project_slug,
            fail_on_not_covered=fail_on_not_covered,
        )
    except _CLI_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return

    if json_out:
        print(json.dumps({"ok": res.exit_code == 0, **res.to_dict()}, indent=2, sort_keys=True))
    else:
        print(
            f"proving {res.record.status}: waivers={len(res.record.waivers)}, "
            f"not_covered={len(res.record.not_covered)}, run={res.bth_run_id}"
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
