"""Scope premise lineage inheritance, sensitivity gating, and campaign rollups (#3711)."""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.breakdown_gate import _git_show_sidecar, _run_started_declaration
from bathos.schema import run_failed_reason
from bathos.sidecar import (
    PremiseSpec,
    Sidecar,
    SidecarError,
    normalize_premise_text,
    parse_premise_source,
    parse_sidecar,
    run_sidecar_snapshot_path,
    sidecar_snapshot_path,
    unbacked_excluded_levels,
)

logger = logging.getLogger(__name__)

OWNER_AUTHORIZED_STATUSES: frozenset[str] = frozenset(
    {"owner_ruling", "inherited_owner_ruling"}
)

_DECIDED_BY_RANK: dict[str, int] = {
    "unverified": 0,
    "agent_default": 1,
    "inherited": 2,
    "owner_ruling": 3,
}


@dataclass(frozen=True)
class UnresolvableSidecar:
    """Frozen/SHA-verified sidecar could not be resolved for a run."""

    reason: str
    error_code: str = "unresolvable_ancestor_sidecar"
    saw_sha_mismatch: bool = False


@dataclass(frozen=True)
class EffectivePremise:
    """Effective scope premise on a run after ancestor lineage propagation."""

    id: str
    exclusion: str
    scope_restriction: str
    normalized_exclusion: str
    normalized_scope_restriction: str
    reason: str
    consequence: str
    decided_by: str
    original_decided_by: str
    effective_decided_by: str
    effective_status: str
    quote: str = ""
    date: str = ""
    source: str = ""
    sensitivity_check: str | None = None
    assumes_premises: tuple[str, ...] = ()
    transitive_non_owner_deps: tuple[str, ...] = ()
    inherited: bool = False
    origin_run_id: str = ""
    origin_run_ids: tuple[str, ...] = ()
    via_parents: tuple[str, ...] = ()
    lineage_history: tuple[dict[str, Any], ...] = ()
    conflict: bool = False
    warnings: tuple[str, ...] = ()
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe dictionary."""
        return {
            "id": self.id,
            "exclusion": self.exclusion,
            "scope_restriction": self.scope_restriction,
            "normalized_exclusion": self.normalized_exclusion,
            "normalized_scope_restriction": self.normalized_scope_restriction,
            "reason": self.reason,
            "consequence": self.consequence,
            "decided_by": self.decided_by,
            "original_decided_by": self.original_decided_by,
            "effective_decided_by": self.effective_decided_by,
            "effective_status": self.effective_status,
            "quote": self.quote,
            "date": self.date,
            "source": self.source,
            "sensitivity_check": self.sensitivity_check,
            "assumes_premises": list(self.assumes_premises),
            "transitive_non_owner_deps": list(self.transitive_non_owner_deps),
            "inherited": self.inherited,
            "origin_run_id": self.origin_run_id,
            "origin_run_ids": list(self.origin_run_ids),
            "via_parents": list(self.via_parents),
            "lineage_history": [dict(item) for item in self.lineage_history],
            "conflict": self.conflict,
            "warnings": list(self.warnings),
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class SensitivityFailure:
    """One failing sensitivity/provenance check for a campaign member run."""

    run_id: str
    premise_id: str
    reason: str
    error_code: str = "premise_sensitivity_unrun"


@dataclass(frozen=True)
class PremiseSensitivityResult:
    """Aggregated sensitivity check outcome across a campaign's member runs."""

    ok: bool
    failures: tuple[SensitivityFailure, ...] = ()
    disqualified_run_ids: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()


@dataclass
class _BranchEntry:
    id: str
    exclusion: str
    scope_restriction: str
    norm_exclusion: str
    norm_scope_restriction: str
    reason: str
    consequence: str
    original_decided_by: str
    effective_decided_by: str
    owner_authorized: bool
    is_conditional: bool
    quote: str
    date: str
    source: str
    sensitivity_check: str | None
    sensitivity_candidates: tuple[str, ...]
    assumes_premises: tuple[str, ...]
    origin_run_ids: tuple[str, ...]
    primary_origin_run_id: str
    via_parents: tuple[str, ...]
    lineage_history: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...] = ()
    error_code: str = ""
    local_override: bool = False


@dataclass
class _RunMeta:
    id: str
    parent_run_id: str = ""
    sidecar_path: str = ""
    sidecar_sha256: str = ""
    project_slug: str = ""
    status: str = ""
    outcome: str = ""
    exit_code: int | None = None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _infer_catalog_dir(
    db: Any, catalog_dir: Path | None, workspace_root: Path | None
) -> Path | None:
    if catalog_dir is not None:
        return Path(catalog_dir)
    if db is not None:
        try:
            for _seq, _name, db_file in db.execute("PRAGMA database_list").fetchall():
                if db_file and db_file != ":memory:":
                    return Path(db_file).parent
        except Exception as exc:
            logger.debug("Could not infer catalog_dir from PRAGMA database_list: %s", exc)
    import os

    env_cat = os.environ.get("BTH_CATALOG_DIR")
    if env_cat:
        return Path(env_cat)
    if workspace_root is not None:
        from bathos.config import find_project_config, load_project_config

        cfg = find_project_config(Path(workspace_root))
        if cfg is not None:
            try:
                return load_project_config(cfg).catalog_dir
            except Exception as exc:
                logger.debug("Could not load project config %s: %s", cfg, exc)
    return None


def _fetch_run_meta(
    run_id: str,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
) -> _RunMeta | None:
    """Fetch minimal run metadata by exact ID or unique prefix."""
    if not run_id:
        return None
    if db is not None:
        try:
            cur = db.execute(
                "SELECT id, parent_run_id, sidecar_path, sidecar_sha256, project_slug, status, outcome, exit_code "
                "FROM runs WHERE id = ?",
                [run_id],
            )
            row = cur.fetchone()
            if row is not None:
                return _RunMeta(
                    id=str(row[0] or ""),
                    parent_run_id=str(row[1] or ""),
                    sidecar_path=str(row[2] or ""),
                    sidecar_sha256=str(row[3] or ""),
                    project_slug=str(row[4] or ""),
                    status=str(row[5] or ""),
                    outcome=str(row[6] or ""),
                    exit_code=row[7],
                )
        except Exception as exc:
            logger.debug("Warm run metadata lookup failed for %s: %s", run_id, exc)

    if catalog_dir is not None:
        from bathos.catalog import read_runs
        from bathos.query import AmbiguousRunId, get_run

        try:
            run_obj = get_run(
                run_id,
                Path(catalog_dir),
                allow_cool_fallback=True,
                include_superseded=True,
            )
            if run_obj is not None:
                return _RunMeta(
                    id=run_obj.id,
                    parent_run_id=getattr(run_obj, "parent_run_id", "") or "",
                    sidecar_path=getattr(run_obj, "sidecar_path", "") or "",
                    sidecar_sha256=getattr(run_obj, "sidecar_sha256", "") or "",
                    project_slug=getattr(run_obj, "project_slug", "") or "",
                    status=getattr(run_obj, "status", "") or "",
                    outcome=getattr(run_obj, "outcome", "") or "",
                    exit_code=getattr(run_obj, "exit_code", None),
                )
        except AmbiguousRunId:
            return None
        except Exception as exc:
            logger.debug("Catalog get_run metadata lookup failed for %s: %s", run_id, exc)

        try:
            for r in read_runs(Path(catalog_dir)):
                if r.id == run_id:
                    return _RunMeta(
                        id=r.id,
                        parent_run_id=getattr(r, "parent_run_id", "") or "",
                        sidecar_path=getattr(r, "sidecar_path", "") or "",
                        sidecar_sha256=getattr(r, "sidecar_sha256", "") or "",
                        project_slug=getattr(r, "project_slug", "") or "",
                        status=getattr(r, "status", "") or "",
                        outcome=getattr(r, "outcome", "") or "",
                        exit_code=getattr(r, "exit_code", None),
                    )
        except Exception as exc:
            logger.debug("Cool read_runs metadata lookup failed for %s: %s", run_id, exc)

    # Prefix match fallback inside standalone `db` (e.g. in-memory test DB)
    if db is not None and len(run_id) >= 4:
        try:
            rows = db.execute(
                "SELECT id, parent_run_id, sidecar_path, sidecar_sha256, project_slug, status, outcome, exit_code "
                "FROM runs WHERE id LIKE ?",
                [f"{run_id}%"],
            ).fetchall()
            if len(rows) == 1:
                row = rows[0]
                return _RunMeta(
                    id=str(row[0] or ""),
                    parent_run_id=str(row[1] or ""),
                    sidecar_path=str(row[2] or ""),
                    sidecar_sha256=str(row[3] or ""),
                    project_slug=str(row[4] or ""),
                    status=str(row[5] or ""),
                    outcome=str(row[6] or ""),
                    exit_code=row[7],
                )
        except Exception as exc:
            logger.debug("Prefix run metadata lookup failed for %s: %s", run_id, exc)
    return None


def resolve_frozen_run_sidecar(
    run: _RunMeta | Any,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> Sidecar | UnresolvableSidecar | None:
    """Resolve a run's frozen Sidecar using SHA-verified precedence (never disk-first unverified).

    Precedence:
      1. `run.started` / `run.imported` declaration in `events` (append-only frozen)
      2. `<catalog>/sidecars/snapshots/<sha256>.bth.toml` (SHA-verified) and
         `<catalog>/sidecars/snapshots/by_run/<run_id>.json` (SHA-verified when `sidecar_sha256` present)
      3. Live `run.sidecar_path` ONLY when its bytes match `run.sidecar_sha256`
      4. Pinned git ref `refs/bathos/runs/<run_id>` matching `run.sidecar_sha256`
    """
    run_id = getattr(run, "id", "") or ""
    sidecar_path = getattr(run, "sidecar_path", "") or ""
    recorded_sha = getattr(run, "sidecar_sha256", "") or ""
    saw_sha_mismatch = False

    if db is not None and run_id:
        decl = _run_started_declaration(db, run_id)
        if decl:
            try:
                return Sidecar.from_declaration(decl)
            except SidecarError as e:
                return UnresolvableSidecar(f"run.started declaration is unreadable: {e}")

    if catalog_dir is not None:
        cat_path = Path(catalog_dir)
        if recorded_sha:
            try:
                snap = sidecar_snapshot_path(cat_path, recorded_sha)
                if snap.is_file():
                    raw_snap = snap.read_bytes()
                    if _sha256(raw_snap) == recorded_sha:
                        return parse_sidecar(snap)
                    saw_sha_mismatch = True
            except (OSError, ValueError, SidecarError):
                pass

        if run_id:
            try:
                run_snap = run_sidecar_snapshot_path(cat_path, run_id)
                if run_snap.is_file():
                    payload = json.loads(run_snap.read_text(encoding="utf-8"))
                    snap_sha = str(payload.get("sidecar_sha256") or "")
                    if recorded_sha and snap_sha and snap_sha != recorded_sha:
                        saw_sha_mismatch = True
                    else:
                        if snap_sha:
                            toml_snap = sidecar_snapshot_path(cat_path, snap_sha)
                            if toml_snap.is_file():
                                raw_toml = toml_snap.read_bytes()
                                if not recorded_sha or _sha256(raw_toml) == recorded_sha:
                                    return parse_sidecar(toml_snap)
                                saw_sha_mismatch = True
                        decl = payload.get("declaration")
                        if isinstance(decl, dict) and decl and (not recorded_sha or snap_sha == recorded_sha):
                            return Sidecar.from_declaration(decl)
            except (OSError, ValueError, json.JSONDecodeError, SidecarError):
                pass

    if not sidecar_path and not recorded_sha:
        return None

    if not recorded_sha:
        return UnresolvableSidecar(
            f"{sidecar_path} has no recorded sidecar_sha256 to verify against"
        )

    if sidecar_path:
        path = Path(sidecar_path)
        if not path.is_absolute() and workspace_root is not None:
            path = Path(workspace_root) / path
        try:
            if path.is_file():
                raw_bytes = path.read_bytes()
                if _sha256(raw_bytes) == recorded_sha:
                    return parse_sidecar(path)
                saw_sha_mismatch = True
        except (OSError, SidecarError):
            pass

        if workspace_root is not None:
            pinned = _git_show_sidecar(run_id, path, Path(workspace_root))
            if pinned is not None:
                if _sha256(pinned) == recorded_sha:
                    with tempfile.TemporaryDirectory() as tmp:
                        recovered = Path(tmp) / path.name
                        recovered.write_bytes(pinned)
                        try:
                            return parse_sidecar(recovered)
                        except SidecarError as e:
                            return UnresolvableSidecar(f"pinned sidecar does not parse: {e}")
                else:
                    saw_sha_mismatch = True

    if saw_sha_mismatch:
        return UnresolvableSidecar(
            f"{sidecar_path or run_id} changed since the run (sidecar_sha_mismatch) and no SHA-verified snapshot matches",
            error_code="unresolvable_ancestor_sidecar",
            saw_sha_mismatch=True,
        )
    return UnresolvableSidecar(
        f"sidecar for run {run_id} could not be resolved against sha256 {recorded_sha[:12]}"
    )


def _get_direct_parents(
    run_id: str,
    run_meta: _RunMeta | None,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
) -> list[str]:
    """Direct parent run IDs from both `Run.parent_run_id` and `run_edges`."""
    parents: set[str] = set()
    if run_meta is not None and run_meta.parent_run_id:
        parents.add(run_meta.parent_run_id)

    try:
        from bathos.campaign_edges import get_run_parents

        if db is not None or catalog_dir is not None:
            for pid in get_run_parents(db, run_id, catalog_dir=catalog_dir):
                if pid:
                    parents.add(pid)
    except Exception:
        # Fallback for uncompacted/cool runs or partial test schemas lacking run_edges
        if db is not None:
            try:
                rows = db.execute(
                    "SELECT parent_run_id FROM run_edges WHERE child_run_id = ?",
                    [run_id],
                ).fetchall()
                for (pid,) in rows:
                    if pid:
                        parents.add(pid)
            except Exception as exc:
                logger.debug("Fallback run_edges parent lookup failed for %s: %s", run_id, exc)
        if catalog_dir is not None:
            try:
                from bathos.campaign_edges import _uningested_edges
                from bathos.runlog.mode import is_log_mode

                if db is not None and is_log_mode(Path(catalog_dir)):
                    extra = _uningested_edges(db, Path(catalog_dir), "run", "runs")
                    parents |= extra.get(run_id, set())
            except Exception as exc:
                logger.debug("Uningested run edge lookup failed for %s: %s", run_id, exc)

    parents.discard(run_id)
    return sorted(parents)


def _weakest_decided_by(values: Sequence[str]) -> str:
    return min(values, key=lambda v: _DECIDED_BY_RANK.get(v, 0))


def _weakest_sensitivity(values: Sequence[str | None]) -> tuple[str | None, tuple[str, ...]]:
    """Conservatively combine `sensitivity_check` across independent sibling branches."""
    if any(v == "not run" for v in values):
        return "not run", ()
    if any(v is None for v in values):
        return None, ()
    non_empty = sorted({v for v in values if v})
    if not non_empty:
        return None, ()
    return non_empty[0], tuple(non_empty)


def _resolve_inherited_provenance_from_source(
    source: str,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
    sidecar_path: Path | None = None,
    _seen_sources: frozenset[str] = frozenset(),
) -> tuple[bool, bool, str]:
    """Inspect an `inherited` premise's `source` target.

    Returns ``(target_found, owner_authorized, detail)``.
    `owner_authorized` is True only if the resolved upstream target itself is an unconditional
    owner ruling (never self-asserted text).
    """
    parsed = parse_premise_source(source)
    if parsed is None:
        return False, False, f"malformed source {source!r}"
    kind, target, sub_id = parsed
    key = f"{kind}:{target}:{sub_id}"
    if key in _seen_sources:
        return False, False, f"cyclic inherited source {source!r}"
    next_seen = _seen_sources | {key}

    if kind == "run":
        if catalog_dir is None and db is None:
            return True, False, "catalog unavailable to verify run source"
        upstream = effective_premises(
            target,
            db=db,
            catalog_dir=catalog_dir,
            workspace_root=workspace_root,
        )
        run_meta = _fetch_run_meta(target, db=db, catalog_dir=catalog_dir)
        if run_meta is None:
            return False, False, f"referenced run {target!r} not found in catalog"
        if sub_id:
            matches = [p for p in upstream if p.id == sub_id]
            if not matches:
                return False, False, f"run {target!r} has no effective premise {sub_id!r}"
            if any(p.conflict for p in matches):
                return True, False, f"premise {sub_id!r} on run {target!r} has lineage conflict"
            authorized = all(p.effective_status in OWNER_AUTHORIZED_STATUSES for p in matches)
            return True, authorized, f"run:{target}:{sub_id} ({matches[0].effective_status})"
        if not upstream:
            return False, False, f"run {target!r} declares no scope premises"
        authorized = all(p.effective_status in OWNER_AUTHORIZED_STATUSES for p in upstream)
        return True, authorized, f"run:{target}"

    if kind == "sidecar":
        candidates: list[Path] = []
        raw_p = Path(target)
        if raw_p.is_absolute():
            candidates.append(raw_p)
        else:
            if workspace_root is not None:
                candidates.append(Path(workspace_root) / raw_p)
            if sidecar_path is not None:
                candidates.append(sidecar_path.parent / raw_p)
        chosen = next((c for c in candidates if c.is_file()), None)
        if chosen is None:
            if workspace_root is None and sidecar_path is None:
                return True, False, "workspace unavailable to verify sidecar source"
            return False, False, f"referenced sidecar {target!r} does not exist"
        try:
            target_sc = parse_sidecar(chosen)
        except SidecarError as e:
            return False, False, f"referenced sidecar {target!r} failed to parse: {e}"
        matching = [p for p in target_sc.premises if p.id == sub_id]
        if not matching:
            return False, False, f"sidecar {target!r} has no premise {sub_id!r}"
        p_spec = matching[0]
        if p_spec.decided_by == "owner_ruling":
            # Check local assumes_premises on the target sidecar
            by_id = {x.id: x for x in target_sc.premises}
            stack = list(p_spec.assumes_premises)
            visited: set[str] = set()
            all_owner = True
            while stack:
                dep_id = stack.pop()
                if dep_id in visited:
                    continue
                visited.add(dep_id)
                dep = by_id.get(dep_id)
                if dep is None:
                    all_owner = False
                    break
                if dep.decided_by == "owner_ruling":
                    stack.extend(dep.assumes_premises)
                elif dep.decided_by == "inherited":
                    _, dep_auth, _ = _resolve_inherited_provenance_from_source(
                        dep.source,
                        db=db,
                        catalog_dir=catalog_dir,
                        workspace_root=workspace_root,
                        sidecar_path=chosen,
                        _seen_sources=next_seen,
                    )
                    if not dep_auth:
                        all_owner = False
                        break
                else:
                    all_owner = False
                    break
            return True, all_owner, f"sidecar:{target}:{sub_id}"
        if p_spec.decided_by == "inherited":
            return _resolve_inherited_provenance_from_source(
                p_spec.source,
                db=db,
                catalog_dir=catalog_dir,
                workspace_root=workspace_root,
                sidecar_path=chosen,
                _seen_sources=next_seen,
            )
        return True, False, f"sidecar:{target}:{sub_id} ({p_spec.decided_by})"

    if kind == "doc":
        ref_path_str = target.split("#", 1)[0].strip()
        if not ref_path_str:
            return False, False, f"empty doc ref in {source!r}"
        if workspace_root is None and sidecar_path is None:
            return True, False, "workspace unavailable to verify doc source"
        ref_p = Path(ref_path_str)
        doc_candidates: list[Path] = []
        if ref_p.is_absolute():
            doc_candidates.append(ref_p)
        else:
            if workspace_root is not None:
                ws = Path(workspace_root)
                doc_candidates.extend(
                    [
                        ws / ref_p,
                        ws / "docs" / ref_p,
                        ws / ".bth" / "docs" / ref_p,
                    ]
                )
            if sidecar_path is not None:
                doc_candidates.append(sidecar_path.parent / ref_p)
        if any(c.is_file() for c in doc_candidates):
            return True, False, f"doc:{target}"
        return False, False, f"referenced doc {ref_path_str!r} not found"

    if kind == "avenue":
        if workspace_root is None:
            return True, False, "workspace unavailable to verify avenue source"
        ws = Path(workspace_root)
        closure_files: list[Path] = []
        for candidate in (
            ws / ".bth" / "closure.toml",
            ws / ".bth" / "closures.toml",
            ws / "closure.bth.toml",
        ):
            if candidate.is_file():
                closure_files.append(candidate)
        for folder in (ws / ".bth" / "avenues", ws / ".bth" / "closures"):
            if folder.is_dir():
                closure_files.extend(sorted(folder.glob("*.toml")))
                closure_files.extend(sorted(folder.glob("*.json")))
        for cf in closure_files:
            try:
                text = cf.read_text(encoding="utf-8")
                if target in text:
                    return True, False, f"avenue:{target}"
            except OSError:
                continue
        return False, False, f"referenced avenue {target!r} not found in closure register"

    return False, False, f"unsupported source {source!r}"


def _build_branch_entry_from_local(
    run_id: str,
    spec: PremiseSpec,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
    sidecar_path: Path | None = None,
) -> _BranchEntry:
    norm_excl = normalize_premise_text(spec.exclusion)
    norm_scope = normalize_premise_text(spec.scope_restriction)

    effective_decided_by = spec.decided_by
    owner_authorized = spec.decided_by == "owner_ruling"
    warnings: list[str] = []

    if spec.decided_by == "inherited":
        found, inh_auth, detail = _resolve_inherited_provenance_from_source(
            spec.source,
            db=db,
            catalog_dir=catalog_dir,
            workspace_root=workspace_root,
            sidecar_path=sidecar_path,
        )
        if found:
            owner_authorized = inh_auth
        else:
            owner_authorized = False
            warnings.append(f"unresolved inherited source ({detail})")

    history_item: dict[str, Any] = {
        "run_id": run_id,
        "decided_by": spec.decided_by,
        "sensitivity_check": spec.sensitivity_check,
        "source": spec.source,
        "date": spec.date,
    }
    sens_cands = (spec.sensitivity_check,) if spec.sensitivity_check and spec.sensitivity_check != "not run" else ()
    return _BranchEntry(
        id=spec.id,
        exclusion=spec.exclusion,
        scope_restriction=spec.scope_restriction,
        norm_exclusion=norm_excl,
        norm_scope_restriction=norm_scope,
        reason=spec.reason,
        consequence=spec.consequence,
        original_decided_by=spec.decided_by,
        effective_decided_by=effective_decided_by,
        owner_authorized=owner_authorized,
        is_conditional=False,
        quote=spec.quote,
        date=spec.date,
        source=spec.source,
        sensitivity_check=spec.sensitivity_check,
        sensitivity_candidates=sens_cands,
        assumes_premises=spec.assumes_premises,
        origin_run_ids=(run_id,),
        primary_origin_run_id=run_id,
        via_parents=(),
        lineage_history=(history_item,),
        warnings=tuple(warnings),
        local_override=False,
    )


def _merge_sibling_branches(
    branches: list[_BranchEntry],
    via_parents: tuple[str, ...],
) -> _BranchEntry:
    """Conservatively merge identical `(id, norm_excl, norm_scope)` entries across parent branches."""
    if len(branches) == 1:
        b = branches[0]
        return _BranchEntry(
            id=b.id,
            exclusion=b.exclusion,
            scope_restriction=b.scope_restriction,
            norm_exclusion=b.norm_exclusion,
            norm_scope_restriction=b.norm_scope_restriction,
            reason=b.reason,
            consequence=b.consequence,
            original_decided_by=b.original_decided_by,
            effective_decided_by=b.effective_decided_by,
            owner_authorized=b.owner_authorized,
            is_conditional=b.is_conditional,
            quote=b.quote,
            date=b.date,
            source=b.source,
            sensitivity_check=b.sensitivity_check,
            sensitivity_candidates=b.sensitivity_candidates,
            assumes_premises=b.assumes_premises,
            origin_run_ids=b.origin_run_ids,
            primary_origin_run_id=b.primary_origin_run_id,
            via_parents=via_parents,
            lineage_history=b.lineage_history,
            warnings=b.warnings,
            error_code=b.error_code,
        )

    weak_decided = _weakest_decided_by([b.effective_decided_by for b in branches])
    owner_auth = all(b.owner_authorized for b in branches)
    sens, sens_cands = _weakest_sensitivity([b.sensitivity_check for b in branches])
    all_cands = tuple(sorted({c for b in branches for c in b.sensitivity_candidates}))
    if sens is not None and sens != "not run" and not sens_cands:
        sens_cands = all_cands

    all_origins = tuple(sorted({oid for b in branches for oid in b.origin_run_ids}))
    primary_origin = all_origins[0] if all_origins else branches[0].primary_origin_run_id

    # Prefer representative with weakest decided_by for display fields (deterministic tie-break)
    rep = sorted(
        branches,
        key=lambda b: (_DECIDED_BY_RANK.get(b.effective_decided_by, 0), b.primary_origin_run_id),
    )[0]

    assumes: list[str] = []
    seen_assumes: set[str] = set()
    for b in sorted(branches, key=lambda x: x.primary_origin_run_id):
        for aid in b.assumes_premises:
            if aid not in seen_assumes:
                seen_assumes.add(aid)
                assumes.append(aid)

    history: list[dict[str, Any]] = []
    seen_hist_keys: set[str] = set()
    for b in branches:
        for h in b.lineage_history:
            hk = json.dumps(h, sort_keys=True)
            if hk not in seen_hist_keys:
                seen_hist_keys.add(hk)
                history.append(h)

    warnings = tuple(sorted({w for b in branches for w in b.warnings}))
    err_code = next((b.error_code for b in branches if b.error_code), "")

    return _BranchEntry(
        id=rep.id,
        exclusion=rep.exclusion,
        scope_restriction=rep.scope_restriction,
        norm_exclusion=rep.norm_exclusion,
        norm_scope_restriction=rep.norm_scope_restriction,
        reason=rep.reason,
        consequence=rep.consequence,
        original_decided_by=rep.original_decided_by,
        effective_decided_by=weak_decided,
        owner_authorized=owner_auth,
        is_conditional=any(b.is_conditional for b in branches),
        quote=rep.quote if owner_auth else "",
        date=rep.date if owner_auth else "",
        source=rep.source,
        sensitivity_check=sens,
        sensitivity_candidates=sens_cands if sens not in (None, "not run") else (),
        assumes_premises=tuple(assumes),
        origin_run_ids=all_origins,
        primary_origin_run_id=primary_origin,
        via_parents=via_parents,
        lineage_history=tuple(history),
        warnings=warnings,
        error_code=err_code,
    )


def _apply_descendant_declaration(
    inherited_entry: _BranchEntry,
    local_entry: _BranchEntry,
) -> _BranchEntry:
    """Merge a strict topological descendant's declaration onto an inherited premise entry."""
    history = list(inherited_entry.lineage_history)
    seen_hist = {json.dumps(h, sort_keys=True) for h in history}
    for h in local_entry.lineage_history:
        hk = json.dumps(h, sort_keys=True)
        if hk not in seen_hist:
            seen_hist.add(hk)
            history.append(h)

    origin_ids = tuple(
        sorted(set(inherited_entry.origin_run_ids) | set(local_entry.origin_run_ids))
    )
    assumes = tuple(
        dict.fromkeys([*inherited_entry.assumes_premises, *local_entry.assumes_premises])
    )
    warnings = tuple(sorted(set(inherited_entry.warnings) | set(local_entry.warnings)))

    # A strict descendant may resolve an earlier non-owner ruling with a fresh owner_ruling
    if local_entry.original_decided_by == "owner_ruling":
        effective_decided_by = "owner_ruling"
        owner_authorized = True
        quote = local_entry.quote
        date = local_entry.date
        if local_entry.sensitivity_check is not None:
            sensitivity_check = local_entry.sensitivity_check
            sens_cands = local_entry.sensitivity_candidates
        elif inherited_entry.sensitivity_check not in (None, "not run"):
            sensitivity_check = inherited_entry.sensitivity_check
            sens_cands = inherited_entry.sensitivity_candidates
        else:
            # Owner ruling resolved the premise; None is valid unless descendant kept "not run"
            sensitivity_check = None
            sens_cands = ()
    else:
        # Inherited/agent_default/unverified cannot upgrade an inherited non-owner ruling
        if inherited_entry.owner_authorized and local_entry.owner_authorized:
            effective_decided_by = local_entry.effective_decided_by
            owner_authorized = True
        else:
            effective_decided_by = _weakest_decided_by(
                [inherited_entry.effective_decided_by, local_entry.effective_decided_by]
            )
            owner_authorized = False
        quote = inherited_entry.quote if owner_authorized else ""
        date = inherited_entry.date if owner_authorized else ""

        # Descendant may supply a valid sensitivity_check run ID to resolve earlier "not run"/None
        if local_entry.sensitivity_check not in (None, "not run"):
            sensitivity_check = local_entry.sensitivity_check
            sens_cands = local_entry.sensitivity_candidates
        elif local_entry.sensitivity_check == "not run":
            sensitivity_check = "not run"
            sens_cands = ()
        else:
            sensitivity_check = inherited_entry.sensitivity_check
            sens_cands = inherited_entry.sensitivity_candidates

    return _BranchEntry(
        id=local_entry.id,
        exclusion=local_entry.exclusion or inherited_entry.exclusion,
        scope_restriction=local_entry.scope_restriction or inherited_entry.scope_restriction,
        norm_exclusion=inherited_entry.norm_exclusion,
        norm_scope_restriction=inherited_entry.norm_scope_restriction,
        reason=local_entry.reason or inherited_entry.reason,
        consequence=local_entry.consequence or inherited_entry.consequence,
        original_decided_by=inherited_entry.original_decided_by,
        effective_decided_by=effective_decided_by,
        owner_authorized=owner_authorized,
        is_conditional=inherited_entry.is_conditional or local_entry.is_conditional,
        quote=quote,
        date=date,
        source=local_entry.source or inherited_entry.source,
        sensitivity_check=sensitivity_check,
        sensitivity_candidates=sens_cands,
        assumes_premises=assumes,
        origin_run_ids=origin_ids,
        primary_origin_run_id=inherited_entry.primary_origin_run_id,
        via_parents=inherited_entry.via_parents,
        lineage_history=tuple(history),
        warnings=warnings,
        error_code=inherited_entry.error_code or local_entry.error_code,
        local_override=True,
    )


def _find_assumes_cycle_nodes(adj: dict[str, set[str]]) -> set[str]:
    """Return every node ID participating in or reaching a cycle in `adj`."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    cyclic: set[str] = set()
    stack: list[str] = []

    def _dfs(node: str) -> bool:
        st = state.get(node, 0)
        if st == 1:
            if node in stack:
                idx = stack.index(node)
                cyclic.update(stack[idx:])
            else:
                cyclic.add(node)
            return True
        if st == 2:
            return node in cyclic

        state[node] = 1
        stack.append(node)
        hits_cycle = False
        for nxt in sorted(adj.get(node, ())):
            if _dfs(nxt):
                hits_cycle = True
                cyclic.add(node)
        stack.pop()
        state[node] = 2
        return hits_cycle

    for n in sorted(adj):
        if state.get(n, 0) == 0:
            _dfs(n)
    return cyclic


def effective_premises(
    run_id: str,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> list[EffectivePremise]:
    """Compute effective scope premises for *run_id* across its ancestor lineage DAG."""
    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    target_meta = _fetch_run_meta(run_id, db=db, catalog_dir=cat_dir)
    if target_meta is None:
        return []
    canonical_id = target_meta.id

    # Collect reachable ancestor graph with DFS cycle detection
    meta_by_id: dict[str, _RunMeta | None] = {canonical_id: target_meta}
    parents_of: dict[str, list[str]] = {}
    dfs_state: dict[str, int] = {}  # 1=visiting, 2=done
    cycle_nodes: set[str] = set()

    def _collect(rid: str) -> None:
        st = dfs_state.get(rid, 0)
        if st == 2:
            return
        if st == 1:
            cycle_nodes.add(rid)
            return
        dfs_state[rid] = 1
        rm = meta_by_id.get(rid)
        if rm is None and rid not in meta_by_id:
            rm = _fetch_run_meta(rid, db=db, catalog_dir=cat_dir)
            meta_by_id[rid] = rm
        raw_parents = _get_direct_parents(rid, rm, db=db, catalog_dir=cat_dir)
        safe_parents: list[str] = []
        for pid in raw_parents:
            if pid not in meta_by_id:
                meta_by_id[pid] = _fetch_run_meta(pid, db=db, catalog_dir=cat_dir)
            if dfs_state.get(pid) == 1:
                cycle_nodes.add(rid)
                cycle_nodes.add(pid)
                continue
            safe_parents.append(pid)
            _collect(pid)
        parents_of[rid] = safe_parents
        dfs_state[rid] = 2

    _collect(canonical_id)

    # Topological sort from ancestors (roots) to canonical_id
    children_of: dict[str, list[str]] = {rid: [] for rid in parents_of}
    in_degree: dict[str, int] = {}
    for rid, plist in parents_of.items():
        in_degree[rid] = len(plist)
        for pid in plist:
            children_of.setdefault(pid, []).append(rid)

    queue: deque[str] = deque(sorted(rid for rid, deg in in_degree.items() if deg == 0))
    topo_order: list[str] = []
    while queue:
        cur = queue.popleft()
        topo_order.append(cur)
        for child in sorted(children_of.get(cur, ())):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    # Propagate premise entries in topological order
    # state_by_run[rid][key] -> _BranchEntry where key = (id, norm_excl, norm_scope)
    state_by_run: dict[str, dict[tuple[str, str, str], _BranchEntry]] = {}
    unresolvable_entries: list[EffectivePremise] = []

    for rid in topo_order:
        rm = meta_by_id.get(rid)
        incoming_by_key: dict[tuple[str, str, str], list[tuple[str, _BranchEntry]]] = {}
        for pid in parents_of.get(rid, ()):
            for key, b_entry in state_by_run.get(pid, {}).items():
                incoming_by_key.setdefault(key, []).append((pid, b_entry))

        merged_state: dict[tuple[str, str, str], _BranchEntry] = {}
        for key, pair_list in incoming_by_key.items():
            via_parents = tuple(sorted({pid for pid, _ in pair_list}))
            merged_state[key] = _merge_sibling_branches(
                [b for _, b in pair_list], via_parents=via_parents
            )

        if rm is None:
            unresolvable_entries.append(
                EffectivePremise(
                    id=f"__missing_ancestor__:{rid[:8]}",
                    exclusion="",
                    scope_restriction=f"Missing ancestor run {rid}",
                    normalized_exclusion="",
                    normalized_scope_restriction=f"missing ancestor run {rid}",
                    reason="Ancestor run record not found in catalog",
                    consequence="Cannot verify inherited scope premises from missing ancestor",
                    decided_by="unverified",
                    original_decided_by="unverified",
                    effective_decided_by="unverified",
                    effective_status="unverified",
                    inherited=(rid != canonical_id),
                    origin_run_id=rid,
                    origin_run_ids=(rid,),
                    warnings=(f"unresolvable_ancestor_sidecar: ancestor run {rid} not found",),
                    error_code="unresolvable_ancestor_sidecar",
                )
            )
            state_by_run[rid] = merged_state
            continue

        resolved = resolve_frozen_run_sidecar(
            rm, db=db, catalog_dir=cat_dir, workspace_root=workspace_root
        )
        if isinstance(resolved, UnresolvableSidecar):
            unresolvable_entries.append(
                EffectivePremise(
                    id=f"__unresolvable_sidecar__:{rid[:8]}",
                    exclusion="",
                    scope_restriction=f"Unresolvable sidecar for run {rid}",
                    normalized_exclusion="",
                    normalized_scope_restriction=f"unresolvable sidecar for run {rid}",
                    reason=resolved.reason,
                    consequence="Cannot verify scope premises or sensitivity checks for this run",
                    decided_by="unverified",
                    original_decided_by="unverified",
                    effective_decided_by="unverified",
                    effective_status="unverified",
                    inherited=(rid != canonical_id),
                    origin_run_id=rid,
                    origin_run_ids=(rid,),
                    warnings=(f"unresolvable_ancestor_sidecar: {resolved.reason}",),
                    error_code=resolved.error_code,
                )
            )
            state_by_run[rid] = merged_state
            continue

        if resolved is not None:
            sc_path = Path(rm.sidecar_path) if rm.sidecar_path else None
            if sc_path is not None and not sc_path.is_absolute() and workspace_root is not None:
                sc_path = Path(workspace_root) / sc_path
            for spec in resolved.premises:
                local_entry = _build_branch_entry_from_local(
                    rid,
                    spec,
                    db=db,
                    catalog_dir=cat_dir,
                    workspace_root=workspace_root,
                    sidecar_path=sc_path,
                )
                key = (spec.id, local_entry.norm_exclusion, local_entry.norm_scope_restriction)
                if key in merged_state:
                    merged_state[key] = _apply_descendant_declaration(
                        merged_state[key], local_entry
                    )
                else:
                    merged_state[key] = local_entry

        state_by_run[rid] = merged_state

    final_entries = list(state_by_run.get(canonical_id, {}).values())

    # Detect conflicting definitions sharing the same id
    counts_by_id: dict[str, int] = {}
    for entry in final_entries:
        counts_by_id[entry.id] = counts_by_id.get(entry.id, 0) + 1
    conflicted_ids = {pid for pid, cnt in counts_by_id.items() if cnt > 1}

    # Cross-run assumes_premises graph & cycle detection
    adj: dict[str, set[str]] = {}
    for entry in final_entries:
        adj.setdefault(entry.id, set()).update(entry.assumes_premises)
        for dep in entry.assumes_premises:
            adj.setdefault(dep, set())
    cyclic_assumes_ids = _find_assumes_cycle_nodes(adj)

    # First-pass base status per entry before transitive assumes_premises closure
    entries_by_id: dict[str, list[_BranchEntry]] = {}
    for entry in final_entries:
        entries_by_id.setdefault(entry.id, []).append(entry)

    def _base_is_owner_authorized(entry: _BranchEntry) -> bool:
        if entry.id in cyclic_assumes_ids or entry.id in conflicted_ids:
            return False
        return entry.owner_authorized

    # Compute transitive closure assumes_premises*(X) for each entry
    out: list[EffectivePremise] = []
    for entry in sorted(
        final_entries,
        key=lambda e: (e.id, e.primary_origin_run_id, e.norm_exclusion, e.norm_scope_restriction),
    ):
        is_conflict = entry.id in conflicted_ids
        is_cyclic = entry.id in cyclic_assumes_ids
        warnings = list(entry.warnings)
        error_code = entry.error_code

        if is_conflict:
            warnings.append(
                f"premise_lineage_conflict: multiple definitions exist for premise {entry.id!r}"
            )
            if not error_code:
                error_code = "premise_lineage_conflict"
        if is_cyclic:
            warnings.append(
                f"premise_assumes_cycle: cross-run assumes_premises cycle involves {entry.id!r}"
            )
            error_code = "premise_assumes_cycle"
        if cycle_nodes:
            warnings.append(
                f"lineage_cycle_detected: run lineage cycle involves {sorted(cycle_nodes)}"
            )
            if not error_code:
                error_code = "lineage_cycle_detected"

        # Transitive closure of assumes_premises
        dep_queue: deque[str] = deque(entry.assumes_premises)
        visited_deps: set[str] = set()
        non_owner_deps: list[str] = []
        unresolved_deps: list[str] = []
        while dep_queue:
            dep_id = dep_queue.popleft()
            if dep_id == entry.id or dep_id in visited_deps:
                continue
            visited_deps.add(dep_id)
            dep_entries = entries_by_id.get(dep_id, [])
            if not dep_entries:
                unresolved_deps.append(dep_id)
                non_owner_deps.append(dep_id)
                continue
            if len(dep_entries) > 1 or not all(_base_is_owner_authorized(d) for d in dep_entries):
                non_owner_deps.append(dep_id)
            for d in dep_entries:
                for next_dep in d.assumes_premises:
                    if next_dep not in visited_deps and next_dep != entry.id:
                        dep_queue.append(next_dep)

        if unresolved_deps:
            warnings.append(
                f"unresolved assumes_premises dependency: {sorted(unresolved_deps)}"
            )

        non_owner_deps_sorted = tuple(sorted(set(non_owner_deps)))

        if is_cyclic:
            effective_status = "unverified"
        elif entry.effective_decided_by == "owner_ruling":
            effective_status = (
                "conditional_owner_ruling" if non_owner_deps_sorted else "owner_ruling"
            )
        elif entry.effective_decided_by == "inherited":
            if entry.owner_authorized:
                effective_status = (
                    "conditional_owner_ruling"
                    if non_owner_deps_sorted
                    else "inherited_owner_ruling"
                )
            else:
                effective_status = "inherited_non_owner"
        else:
            effective_status = entry.effective_decided_by

        inherited = any(oid != canonical_id for oid in entry.origin_run_ids) or (
            entry.original_decided_by == "inherited"
        )
        out.append(
            EffectivePremise(
                id=entry.id,
                exclusion=entry.exclusion,
                scope_restriction=entry.scope_restriction,
                normalized_exclusion=entry.norm_exclusion,
                normalized_scope_restriction=entry.norm_scope_restriction,
                reason=entry.reason,
                consequence=entry.consequence,
                decided_by=entry.effective_decided_by,
                original_decided_by=entry.original_decided_by,
                effective_decided_by=entry.effective_decided_by,
                effective_status=effective_status,
                quote=entry.quote,
                date=entry.date,
                source=entry.source,
                sensitivity_check=entry.sensitivity_check,
                assumes_premises=entry.assumes_premises,
                transitive_non_owner_deps=non_owner_deps_sorted,
                inherited=inherited,
                origin_run_id=entry.primary_origin_run_id,
                origin_run_ids=entry.origin_run_ids,
                via_parents=entry.via_parents,
                lineage_history=entry.lineage_history,
                conflict=is_conflict,
                warnings=tuple(dict.fromkeys(warnings)),
                error_code=error_code,
            )
        )

    out.extend(sorted(unresolvable_entries, key=lambda e: e.origin_run_id))
    return out


def effective_premises_for_runs(
    run_ids: Sequence[str],
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, list[EffectivePremise]]:
    """Batch compute `effective_premises` for multiple runs."""
    return {
        rid: effective_premises(
            rid, db=db, catalog_dir=catalog_dir, workspace_root=workspace_root
        )
        for rid in run_ids
    }


def _validate_sensitivity_run(
    member_run_id: str,
    member_project_slug: str,
    premise: EffectivePremise,
    *,
    db: Any,
    catalog_dir: Path | None,
    workspace_root: Path | None,
    visited_sens_runs: frozenset[str],
) -> SensitivityFailure | None:
    """Validate a single `sensitivity_check` reference (fail closed on any gap)."""
    sens_val = premise.sensitivity_check
    if sens_val == "not run":
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} has sensitivity_check='not run'",
        )
    if sens_val is None:
        if premise.effective_status not in OWNER_AUTHORIZED_STATUSES:
            return SensitivityFailure(
                run_id=member_run_id,
                premise_id=premise.id,
                reason=(
                    f"premise {premise.id!r} has effective_status={premise.effective_status!r} "
                    "and omits sensitivity_check"
                ),
            )
        return None

    sens_ref = sens_val.strip()
    if not sens_ref:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} has blank sensitivity_check",
        )
    sens_id = sens_ref[4:].strip() if sens_ref.startswith("run:") else sens_ref
    if sens_id == member_run_id:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} sensitivity_check cannot reference itself ({member_run_id})",
        )

    sens_meta = _fetch_run_meta(sens_id, db=db, catalog_dir=catalog_dir)
    if sens_meta is None:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} sensitivity_check run {sens_id!r} not found in catalog",
        )
    if sens_meta.id == member_run_id:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} sensitivity_check cannot reference itself ({member_run_id})",
        )
    if member_project_slug and sens_meta.project_slug and sens_meta.project_slug != member_project_slug:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=(
                f"premise {premise.id!r} sensitivity_check run {sens_meta.id} belongs to foreign "
                f"project {sens_meta.project_slug!r} (expected {member_project_slug!r})"
            ),
        )
    if sens_meta.status != "completed":
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=(
                f"premise {premise.id!r} sensitivity_check run {sens_meta.id} has non-terminal "
                f"status={sens_meta.status!r}"
            ),
        )
    failed_reason = run_failed_reason(sens_meta.status, sens_meta.exit_code)
    if failed_reason:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=f"premise {premise.id!r} sensitivity_check run {sens_meta.id}: {failed_reason}",
        )
    if sens_meta.outcome != "pass":
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=(
                f"premise {premise.id!r} sensitivity_check run {sens_meta.id} has "
                f"outcome={sens_meta.outcome!r} (must be 'pass')"
            ),
        )

    if catalog_dir is not None or db is not None:
        try:
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                [sens_meta.id],
                catalog_dir or workspace_root,
                db=db,
                workspace_root=workspace_root,
            )
            v = v_map.get(sens_meta.id)
            if v is not None and v.is_hidden:
                return SensitivityFailure(
                    run_id=member_run_id,
                    premise_id=premise.id,
                    reason=(
                        f"premise {premise.id!r} sensitivity_check run {sens_meta.id} is hidden "
                        f"({v.state}: {v.reason or ''})"
                    ),
                )
        except Exception as exc:
            logger.debug("Could not check validity of sensitivity run %s: %s", sens_meta.id, exc)

    if sens_meta.id in visited_sens_runs:
        return SensitivityFailure(
            run_id=member_run_id,
            premise_id=premise.id,
            reason=(
                f"premise {premise.id!r} sensitivity_check chain contains a cycle at "
                f"{sens_meta.id}"
            ),
        )

    next_visited = visited_sens_runs | {sens_meta.id}
    sens_premises = effective_premises(
        sens_meta.id, db=db, catalog_dir=catalog_dir, workspace_root=workspace_root
    )
    for sp in sens_premises:
        if sp.error_code in {
            "unresolvable_ancestor_sidecar",
            "sidecar_sha_mismatch",
            "premise_assumes_cycle",
            "lineage_cycle_detected",
        }:
            return SensitivityFailure(
                run_id=member_run_id,
                premise_id=premise.id,
                reason=(
                    f"premise {premise.id!r} sensitivity_check run {sens_meta.id} has unresolved "
                    f"premise error ({sp.error_code})"
                ),
            )
        nested = _validate_sensitivity_run(
            sens_meta.id,
            sens_meta.project_slug or member_project_slug,
            sp,
            db=db,
            catalog_dir=catalog_dir,
            workspace_root=workspace_root,
            visited_sens_runs=next_visited,
        )
        if nested is not None:
            return SensitivityFailure(
                run_id=member_run_id,
                premise_id=premise.id,
                reason=(
                    f"sensitivity_check run {sens_meta.id} has unresolved sensitivity check: "
                    f"{nested.reason}"
                ),
            )
    return None


def check_run_premise_sensitivity(
    run_id: str,
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> tuple[SensitivityFailure, ...]:
    """Check a single run's effective premises (and `[excluded_levels]`) for sensitivity compliance."""
    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    run_meta = _fetch_run_meta(run_id, db=db, catalog_dir=cat_dir)
    if run_meta is None:
        return ()

    failures: list[SensitivityFailure] = []
    # Fail closed on bare [excluded_levels] lacking backing [[premises]]
    frozen_sc = resolve_frozen_run_sidecar(
        run_meta, db=db, catalog_dir=cat_dir, workspace_root=workspace_root
    )
    if isinstance(frozen_sc, Sidecar):
        for key, _reason in unbacked_excluded_levels(frozen_sc):
            failures.append(
                SensitivityFailure(
                    run_id=run_meta.id,
                    premise_id=f"excluded_levels.{key}",
                    reason=(
                        f"[excluded_levels] entry {key!r} has no backing [[premises]] declaration "
                        "(excluded_levels_without_premise)"
                    ),
                )
            )

    premises = effective_premises(
        run_meta.id, db=db, catalog_dir=cat_dir, workspace_root=workspace_root
    )
    for p in premises:
        if p.error_code in {
            "unresolvable_ancestor_sidecar",
            "sidecar_sha_mismatch",
            "premise_assumes_cycle",
            "lineage_cycle_detected",
        }:
            failures.append(
                SensitivityFailure(
                    run_id=run_meta.id,
                    premise_id=p.id,
                    reason=f"premise {p.id!r} failed verification ({p.error_code}): {'; '.join(p.warnings)}",
                )
            )
            continue

        fail = _validate_sensitivity_run(
            run_meta.id,
            run_meta.project_slug,
            p,
            db=db,
            catalog_dir=cat_dir,
            workspace_root=workspace_root,
            visited_sens_runs=frozenset({run_meta.id}),
        )
        if fail is not None:
            failures.append(fail)
    return tuple(failures)


def check_campaign_premise_sensitivity(
    db: Any,
    campaign_id: str,
    *,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> PremiseSensitivityResult:
    """Fail-closed check across all non-hidden campaign member runs."""
    from bathos.campaigns import union_campaign_member_ids

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    member_ids = union_campaign_member_ids(db, campaign_id, cat_dir)
    if not member_ids:
        return PremiseSensitivityResult(ok=True)

    active_ids = list(member_ids)
    if cat_dir is not None or db is not None:
        try:
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                member_ids,
                cat_dir or workspace_root,
                db=db,
                workspace_root=workspace_root,
            )
            active_ids = [
                mid for mid in member_ids if not (v_map.get(mid) and v_map[mid].is_hidden)
            ]
        except Exception as exc:
            logger.debug("Could not filter campaign member runs by validity: %s", exc)

    all_failures: list[SensitivityFailure] = []
    disqualified: set[str] = set()
    for mid in active_ids:
        run_failures = check_run_premise_sensitivity(
            mid, db=db, catalog_dir=cat_dir, workspace_root=workspace_root
        )
        if run_failures:
            all_failures.extend(run_failures)
            disqualified.add(mid)

    return PremiseSensitivityResult(
        ok=len(all_failures) == 0,
        failures=tuple(all_failures),
        disqualified_run_ids=frozenset(disqualified),
    )


def summarize_campaign_premises(
    member_run_ids: Sequence[str],
    *,
    db: Any = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Compute deduplicated campaign-level scope premises summary across *member_run_ids*."""
    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    grouped: dict[tuple[str, str, str], list[tuple[str, EffectivePremise]]] = {}
    all_ids_seen: dict[str, set[tuple[str, str, str]]] = {}

    for rid in sorted({r for r in member_run_ids if r}):
        for p in effective_premises(
            rid, db=db, catalog_dir=cat_dir, workspace_root=workspace_root
        ):
            key = (p.id, p.normalized_exclusion, p.normalized_scope_restriction)
            grouped.setdefault(key, []).append((rid, p))
            all_ids_seen.setdefault(p.id, set()).add(key)

    conflicted_ids = {pid for pid, keys in all_ids_seen.items() if len(keys) > 1}

    entries: list[dict[str, Any]] = []
    for key in sorted(grouped):
        pairs = grouped[key]
        affected = sorted({rid for rid, _ in pairs})
        premises_list = [p for _, p in pairs]

        # Weakest effective_status across member runs sharing this normalized definition
        def _status_rank(s: str) -> int:
            return {
                "unverified": 0,
                "agent_default": 1,
                "inherited_non_owner": 2,
                "conditional_owner_ruling": 3,
                "inherited_owner_ruling": 4,
                "owner_ruling": 5,
            }.get(s, 0)

        rep = min(premises_list, key=lambda p: (_status_rank(p.effective_status), p.origin_run_id))
        sens, _ = _weakest_sensitivity([p.sensitivity_check for p in premises_list])
        origin_ids = sorted({oid for p in premises_list for oid in p.origin_run_ids if oid})
        primary_origin = origin_ids[0] if origin_ids else rep.origin_run_id
        assumes = sorted({a for p in premises_list for a in p.assumes_premises})
        non_owner_deps = sorted({d for p in premises_list for d in p.transitive_non_owner_deps})
        is_conflict = rep.id in conflicted_ids or any(p.conflict for p in premises_list)
        is_inherited = any(p.inherited for p in premises_list)

        entries.append(
            {
                "id": rep.id,
                "exclusion": rep.exclusion,
                "scope_restriction": rep.scope_restriction,
                "reason": rep.reason,
                "consequence": rep.consequence,
                "decided_by": rep.effective_decided_by,
                "effective_status": rep.effective_status,
                "assumes_premises": assumes,
                "transitive_non_owner_deps": non_owner_deps,
                "quote": rep.quote,
                "date": rep.date,
                "source": rep.source,
                "sensitivity_check": sens,
                "origin_run_id": primary_origin,
                "origin_run_ids": origin_ids,
                "inherited": is_inherited,
                "affected_run_ids": affected,
                "conflict": is_conflict,
            }
        )

    owner_count = sum(
        1 for e in entries if e["effective_status"] in OWNER_AUTHORIZED_STATUSES
    )
    cond_count = sum(
        1 for e in entries if e["effective_status"] == "conditional_owner_ruling"
    )
    non_owner_count = sum(
        1
        for e in entries
        if e["effective_status"] not in OWNER_AUTHORIZED_STATUSES
        and e["effective_status"] != "conditional_owner_ruling"
    )
    inherited_count = sum(1 for e in entries if e["inherited"])
    unrun_count = sum(
        1
        for e in entries
        if e["sensitivity_check"] == "not run"
        or (
            e["sensitivity_check"] is None
            and e["effective_status"] not in OWNER_AUTHORIZED_STATUSES
        )
    )
    conflict_count = sum(1 for e in entries if e["conflict"])

    return {
        "premises": entries,
        "total_premises": len(entries),
        "owner_ruling_count": owner_count,
        "conditional_owner_ruling_count": cond_count,
        "non_owner_ruling_count": non_owner_count,
        "inherited_count": inherited_count,
        "unrun_sensitivity_count": unrun_count,
        "conflict_count": conflict_count,
    }


def summarize_run_premises(premises: Sequence[EffectivePremise]) -> dict[str, Any]:
    """Compute summary counters for a single run's `effective_premises` list."""
    owner_count = sum(
        1 for p in premises if p.effective_status in OWNER_AUTHORIZED_STATUSES
    )
    cond_count = sum(
        1 for p in premises if p.effective_status == "conditional_owner_ruling"
    )
    non_owner_count = sum(
        1
        for p in premises
        if p.effective_status not in OWNER_AUTHORIZED_STATUSES
        and p.effective_status != "conditional_owner_ruling"
    )
    inherited_count = sum(1 for p in premises if p.inherited)
    unrun_count = sum(
        1
        for p in premises
        if p.sensitivity_check == "not run"
        or (
            p.sensitivity_check is None
            and p.effective_status not in OWNER_AUTHORIZED_STATUSES
        )
    )
    conflict_count = sum(1 for p in premises if p.conflict)
    return {
        "total_premises": len(premises),
        "owner_ruling_count": owner_count,
        "conditional_owner_ruling_count": cond_count,
        "non_owner_ruling_count": non_owner_count,
        "inherited_count": inherited_count,
        "unrun_sensitivity_count": unrun_count,
        "conflict_count": conflict_count,
    }
