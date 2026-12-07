"""Registry drift checking with tracked ``bth`` runs and immutable drift records (spec §4.4, WP10a).

Never calls ``pytest.skip``: absent checkouts, dirty trees, and wrong-commit checkouts
record an explicit ``not_run(...)`` drift record and a tracked ``bth`` run with
non-zero exit code.
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.catalog import write_run
from bathos.config import default_catalog_dir
from bathos.git import capture_git_state
from bathos.parity.store import require_parity_store, resolve_start_dir
from bathos.registry.extractors import load_extractor
from bathos.registry.extractors.python_ast import (
    CheckoutError,
    PythonAstConfig,
    extract_surface_from_config,
    resolve_explicit_checkout,
    verify_checkout,
)
from bathos.registry.models import DriftRecord, KnobEntry, ReferenceSurface
from bathos.registry.store import (
    load_extraction_config,
    load_registry,
    save_drift_record,
)
from bathos.schema import Run


@dataclass(frozen=True)
class DriftResult:
    """Result returned by :func:`run_registry_drift`."""

    record: DriftRecord
    record_path: Path
    bth_run_id: str
    exit_code: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize result for CLI/MCP JSON output."""
        return {
            "drift_run_id": self.record.drift_run_id,
            "registry_id": self.record.registry_id,
            "status": self.record.status,
            "status_detail": self.record.status_detail,
            "n_added": self.record.n_added,
            "n_removed": self.record.n_removed,
            "n_changed": self.record.n_changed,
            "reason": self.record.reason,
            "added_refs": list(self.record.added_refs),
            "removed_refs": list(self.record.removed_refs),
            "changed_refs": list(self.record.changed_refs),
            "bth_run_id": self.bth_run_id,
            "record_path": str(self.record_path),
            "exit_code": self.exit_code,
            "host": self.record.host,
            "timestamp": self.record.timestamp,
        }


def _knob_signature(knob: KnobEntry) -> tuple[Any, ...]:
    return (
        knob.type,
        knob.default_repr,
        knob.resolved,
        knob.unresolved_reason,
        knob.source,
        knob.line,
    )


def diff_surfaces(
    committed: ReferenceSurface,
    fresh: ReferenceSurface,
    *,
    repo: str | None = None,
    ignore_manual: bool = True,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return ``(added_refs, removed_refs, changed_refs)`` from *committed* to *fresh*."""
    expected_map = {
        k.ref: k
        for k in committed.knobs
        if (repo is None or k.repo == repo) and (not ignore_manual or not k.is_manual)
    }
    fresh_map = {
        k.ref: k
        for k in fresh.knobs
        if (repo is None or k.repo == repo) and (not ignore_manual or not k.is_manual)
    }

    expected_refs = set(expected_map)
    fresh_refs = set(fresh_map)

    added = tuple(sorted(fresh_refs - expected_refs))
    removed = tuple(sorted(expected_refs - fresh_refs))
    changed = tuple(
        sorted(
            ref
            for ref in (expected_refs & fresh_refs)
            if _knob_signature(expected_map[ref]) != _knob_signature(fresh_map[ref])
        )
    )
    return added, removed, changed


def _infer_repo_and_pin(
    surface: ReferenceSurface,
    config: Mapping[str, Any] | None,
    family: str,
) -> tuple[str, str]:
    if config and config.get("repo"):
        repo = str(config["repo"])
    elif family and family in surface.commits:
        repo = family
    elif len(surface.commits) == 1:
        repo = next(iter(surface.commits))
    elif surface.knobs:
        repo = surface.knobs[0].repo
    else:
        raise ValueError("Cannot infer target repo/commit from registry snapshot or config")

    pin = surface.commits.get(repo, "")
    if not pin:
        raise ValueError(f"Registry snapshot has no pinned commit for repo {repo!r}")
    return repo, pin


def _record_tracked_drift_run(
    *,
    run_id: str,
    record: DriftRecord,
    record_path: Path,
    exit_code: int,
    catalog_dir: Path,
    project_slug: str,
    checkout_path: Path | None,
) -> None:
    if checkout_path is not None and checkout_path.is_dir():
        git_state = capture_git_state(checkout_path)
        git_hash = str(getattr(git_state, "git_hash", "unknown"))
        git_branch = str(getattr(git_state, "git_branch", "unknown"))
        git_dirty = bool(getattr(git_state, "git_dirty", False))
    else:
        git_hash = "failed:checkout_absent"
        git_branch = "unknown"
        git_dirty = False

    outcome = "pass" if exit_code == 0 else "fail"
    run = Run(
        id=run_id,
        project_slug=project_slug,
        command=f"bth registry drift {record.registry_id}",
        argv=["bth", "registry", "drift", record.registry_id],
        git_hash=git_hash,
        git_branch=git_branch,
        git_dirty=git_dirty,
        exit_code=exit_code,
        status="completed",
        outcome=outcome,
        output_paths=[str(record_path)],
        hostname=record.host,
        metadata=json.dumps(
            {
                "registry_id": record.registry_id,
                "drift_run_id": record.drift_run_id,
                "drift_status": record.status,
                "drift_status_detail": record.status_detail,
                "reason": record.reason,
                "n_added": record.n_added,
                "n_removed": record.n_removed,
                "n_changed": record.n_changed,
                "pinned_commits": record.pinned_commits,
                "checked_commits": record.checked_commits,
                "host": record.host,
            },
            sort_keys=True,
        ),
        tags=[
            "registry_drift",
            f"registry:{record.registry_id}",
            f"drift_status:{record.status}",
        ],
    )
    write_run(run, catalog_dir)


def run_registry_drift(
    registry_id: str,
    *,
    checkout: Path | str | None = None,
    checkout_env_var: str | None = None,
    upstream_checkout: Path | str | None = None,
    check_upstream_head: bool = False,
    extractor_config: PythonAstConfig | Mapping[str, Any] | None = None,
    surface_path: Path | str | None = None,
    extractor_name: str = "python_ast",
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    project_slug: str = "",
    environ: Mapping[str, str] | None = None,
) -> DriftResult:
    """Re-extract from pinned commit (and optionally upstream HEAD) and emit an immutable drift record.

    Status outcomes (§4.4):
    - ``pass`` (exit 0)
    - ``upstream_moved(n_added, n_removed, n_changed)`` (exit 0)
    - ``drift(pinned)`` (exit 1)
    - ``not_run(<reason>)`` (exit 1; e.g. ``not_run(checkout_absent)``)
    """
    start_dir = resolve_start_dir(surface_path) if surface_path else None
    store, _res = require_parity_store(
        explicit=parity_store,
        start_dir=start_dir,
        env=environ,
    )
    snapshot = load_registry(store, registry_id)

    committed_surface = snapshot.surface
    if surface_path is not None:
        raw_surface = json.loads(Path(surface_path).read_text(encoding="utf-8"))
        committed_surface = ReferenceSurface.from_dict(raw_surface)

    stored_cfg = load_extraction_config(store, snapshot.registry_id)
    effective_cfg: Mapping[str, Any] | None
    if isinstance(extractor_config, PythonAstConfig):
        effective_cfg = extractor_config.to_dict()
    elif extractor_config is not None:
        effective_cfg = dict(extractor_config)
    else:
        effective_cfg = stored_cfg

    repo, pinned_commit = _infer_repo_and_pin(committed_surface, effective_cfg, snapshot.family)
    ast_cfg: PythonAstConfig | None = None
    cfg_payload: dict[str, Any] | None
    if extractor_name == "python_ast":
        if effective_cfg is None:
            raise ValueError(
                "run_registry_drift requires extractor_config (either passed explicitly or saved in the registry manifest)"
            )
        ast_cfg = (
            extractor_config
            if isinstance(extractor_config, PythonAstConfig)
            else PythonAstConfig.from_dict(effective_cfg)
        )
        cfg_payload = ast_cfg.to_dict()
    else:
        cfg_payload = dict(effective_cfg) if effective_cfg is not None else None

    ignore_manual_flag = extractor_name != "manual"
    verify_git_flag = True if cfg_payload is None else bool(cfg_payload.get("verify_git", True))

    cat_dir = (
        Path(catalog_dir).resolve()
        if catalog_dir is not None
        else (
            Path(os.environ["BTH_CATALOG_DIR"]).resolve()
            if os.environ.get("BTH_CATALOG_DIR")
            else default_catalog_dir()
        )
    )
    slug = project_slug or snapshot.family or repo
    host = socket.gethostname()
    now_iso = datetime.now(UTC).isoformat()
    run_id = str(uuid.uuid4())
    drift_run_id = run_id

    extractor = load_extractor(extractor_name)
    extractor_sha = extractor.extractor_sha256()

    resolved_checkout: Path | None = None
    status = "not_run"
    status_detail = "not_run(unknown)"
    reason = ""
    added_refs: tuple[str, ...] = ()
    removed_refs: tuple[str, ...] = ()
    changed_refs: tuple[str, ...] = ()
    checked_commits: dict[str, str] = {}
    exit_code = 1

    try:
        resolved_checkout = resolve_explicit_checkout(
            checkout,
            env_var=checkout_env_var,
            environ=environ,
        )
        if verify_git_flag:
            head_commit = verify_checkout(
                resolved_checkout,
                pinned_commit,
                require_clean=True,
                allow_head_mismatch=check_upstream_head and upstream_checkout is None,
            )
        else:
            head_commit = pinned_commit.strip().lower()
        checked_commits[repo] = head_commit

        if head_commit == pinned_commit.strip().lower():
            fresh_pinned = extractor.extract(
                resolved_checkout,
                pinned_commit,
                config=cfg_payload,
            )
            added_refs, removed_refs, changed_refs = diff_surfaces(
                committed_surface,
                fresh_pinned,
                repo=repo,
                ignore_manual=ignore_manual_flag,
            )
            if added_refs or removed_refs or changed_refs:
                status = "drift(pinned)"
                status_detail = "drift(pinned)"
                reason = "pinned_surface_mismatch"
                exit_code = 1
            elif upstream_checkout is not None:
                up_path = resolve_explicit_checkout(upstream_checkout, environ=environ)
                up_head = (
                    verify_checkout(
                        up_path,
                        None,
                        require_clean=True,
                        allow_head_mismatch=True,
                    )
                    if verify_git_flag
                    else pinned_commit.strip().lower()
                )
                checked_commits[f"{repo}_upstream_head"] = up_head
                if up_head != pinned_commit.strip().lower():
                    if ast_cfg is not None:
                        fresh_head = extract_surface_from_config(
                            up_path,
                            up_head,
                            ast_cfg,
                            extractor_sha256=extractor_sha,
                            verify_git=False,
                        )
                    else:
                        fresh_head = extractor.extract(
                            up_path,
                            up_head,
                            config=cfg_payload,
                        )
                    added_refs, removed_refs, changed_refs = diff_surfaces(
                        committed_surface,
                        fresh_head,
                        repo=repo,
                        ignore_manual=ignore_manual_flag,
                    )
                    if added_refs or removed_refs or changed_refs:
                        status = "upstream_moved"
                        status_detail = (
                            f"upstream_moved(n_added={len(added_refs)}, "
                            f"n_removed={len(removed_refs)}, "
                            f"n_changed={len(changed_refs)})"
                        )
                        reason = f"upstream_at_{up_head[:12]}"
                        exit_code = 0
                    else:
                        status = "pass"
                        status_detail = "pass"
                        exit_code = 0
                else:
                    status = "pass"
                    status_detail = "pass"
                    exit_code = 0
            else:
                status = "pass"
                status_detail = "pass"
                exit_code = 0
        else:
            # check_upstream_head=True on a clean checkout pointing at newer upstream HEAD.
            if ast_cfg is not None:
                fresh_head = extract_surface_from_config(
                    resolved_checkout,
                    head_commit,
                    ast_cfg,
                    extractor_sha256=extractor_sha,
                    verify_git=False,
                )
            else:
                fresh_head = extractor.extract(
                    resolved_checkout,
                    head_commit,
                    config=cfg_payload,
                )
            added_refs, removed_refs, changed_refs = diff_surfaces(
                committed_surface,
                fresh_head,
                repo=repo,
                ignore_manual=ignore_manual_flag,
            )
            if added_refs or removed_refs or changed_refs:
                status = "upstream_moved"
                status_detail = (
                    f"upstream_moved(n_added={len(added_refs)}, "
                    f"n_removed={len(removed_refs)}, "
                    f"n_changed={len(changed_refs)})"
                )
                reason = f"upstream_at_{head_commit[:12]}"
            else:
                status = "pass"
                status_detail = "pass"
            exit_code = 0

    except CheckoutError as exc:
        status = "not_run"
        reason = exc.reason
        status_detail = f"not_run({exc.reason})"
        exit_code = 1

    record = DriftRecord(
        drift_run_id=drift_run_id,
        registry_id=snapshot.registry_id,
        status=status,
        status_detail=status_detail,
        n_added=len(added_refs),
        n_removed=len(removed_refs),
        n_changed=len(changed_refs),
        reason=reason,
        added_refs=added_refs,
        removed_refs=removed_refs,
        changed_refs=changed_refs,
        pinned_commits=dict(committed_surface.commits),
        checked_commits=checked_commits,
        bth_run_id=run_id,
        host=host,
        timestamp=now_iso,
        extractor_sha256=extractor_sha,
    )
    record_path = save_drift_record(store, record)
    _record_tracked_drift_run(
        run_id=run_id,
        record=record,
        record_path=record_path,
        exit_code=exit_code,
        catalog_dir=cat_dir,
        project_slug=slug,
        checkout_path=resolved_checkout,
    )
    return DriftResult(
        record=record,
        record_path=record_path,
        bth_run_id=run_id,
        exit_code=exit_code,
    )
