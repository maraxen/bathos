from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import duckdb

from bathos.git import capture_git_state
from bathos.query import list_runs
from bathos.schema import Run

logger = logging.getLogger(__name__)


@dataclass
class CheckResult:
    """Result of checking a single run's git-drift validity."""

    run_id: str
    status: Literal["OK", "STALE", "DIRTY_RUN", "UNKNOWN_CODE"]
    run_git_hash: str
    current_hash: str


@dataclass
class OutputCheckResult:
    """Result of checking a single output file."""

    path: str
    status: str  # "present", "missing", "unreadable"
    size_bytes: int = 0


@dataclass
class OutputShaDriftResult:
    """Result of comparing catalogued output SHA256 to the file on disk."""

    path: str
    recorded_sha256: str
    current_sha256: str | None
    status: Literal["OK", "DRIFT", "MISSING", "UNRECORDED", "UNREADABLE"]


def check_runs(
    catalog_dir: Path,
    project_root: Path,
    status_filter: str | None = None,
    *,
    project: str | None = None,
    limit: int = 50,
    runs: list[Run] | None = None,
) -> list[CheckResult]:
    """Check all runs in catalog for git-drift validity.

    For each run:
    - STALE: run's git_hash != current HEAD and run's git_dirty was False
    - DIRTY_RUN: run's git_dirty was True
    - UNKNOWN_CODE: run's git_hash == "unknown"
    - OK: otherwise (hash matches current or dirty was True)

    Args:
        catalog_dir: Path to catalog directory
        project_root: Path to project root (used to get current git state)
        status_filter: Optional filter; return only results with this status
        project: Optional project_slug filter, passed through to list_runs().
        limit: Passed through to list_runs() (default 50, matching list_runs'
            own default -- unchanged for existing callers). list_runs() has no
            ORDER BY, so on a catalog with more than `limit` runs this silently
            drops an arbitrary subset, not "the most recent". Callers that need
            every run considered (e.g. bathos.blast_radius, where a dropped run
            is a false "not affected") must pass an explicit larger limit.
        runs: Optional preloaded run list, used instead of calling list_runs()
            again. For a caller (e.g. bathos.blast_radius.assess_blast_radius)
            that already scanned the same catalog/project/limit via its own
            list_runs() call and would otherwise double-scan the catalog for
            the exact same rows (debt #1486). `project`/`limit` are ignored
            when `runs` is given -- the caller is responsible for having
            fetched the equivalent set. Omit to fetch as before -- default
            behavior is unchanged.

    Returns:
        List of CheckResult objects
    """
    # Get current git state
    current_state = capture_git_state(project_root)
    current_hash = current_state.hash

    # Get all runs from catalog (or reuse a caller-supplied, already-scanned list)
    all_runs = runs if runs is not None else list_runs(catalog_dir, project=project, limit=limit)

    results = []
    for run in all_runs:
        if run.git_hash == "unknown":
            status = "UNKNOWN_CODE"
        elif run.git_dirty:
            status = "DIRTY_RUN"
        elif run.git_hash != current_hash:
            status = "STALE"
        else:
            status = "OK"

        result = CheckResult(
            run_id=run.id,
            status=status,
            run_git_hash=run.git_hash,
            current_hash=current_hash,
        )
        results.append(result)

    # Apply filter if provided
    if status_filter:
        results = [r for r in results if r.status == status_filter]

    return results


def rebaseline_run_outputs(
    catalog_dir: Path,
    run: Run,
    *,
    cwd: Path | None = None,
) -> list[dict]:
    """Recompute the output-metadata drift baseline for one run's
    `output_paths` (`run.outputs_hashed`, delivery step 2b / AC-25) -- the
    explicit `bth check --rebaseline` counterpart to the automatic refresh
    `compact.py` already performs on every compact (Debt #71). Per the spec's
    "Authoritative writes" table: "Behaviour change: compact no longer
    silently refreshes the baseline when outputs change" once cut over --
    compact.py itself is unchanged here (step 3 territory); this is only the
    new explicit path.

    Flag on: emits `run.outputs_hashed` with the freshly computed metadata
    and does not touch the warm DB. Flag off: writes directly into
    `runs.output_metadata` for `run.id` in the warm DB, mirroring what
    `compact.py`'s own refresh does -- this on-demand command has no other
    existing legacy writer to reuse, since `--rebaseline` does not exist
    before this change.
    """
    from bathos.compact import _collect_output_metadata
    from bathos.output_tiers.reference import (
        filter_output_relpath,
        relpath_under_any_root,
        with_run_end,
    )
    from bathos.runlog.emit import emit_or_legacy, unit_of_work

    decl_roots, decl_include, decl_exclude = _resolve_run_outputs_filter(
        run, worktree_root=cwd, catalog_dir=catalog_dir
    )
    filtered_paths = []
    for p in run.output_paths:
        if (
            (decl_include or decl_exclude)
            and (rel := _entry_relpath_for_filter({"path": p}, worktree_root=cwd)) is not None
            and (not decl_roots or relpath_under_any_root(rel, decl_roots))
            and not filter_output_relpath(
                rel, include=decl_include, exclude=decl_exclude, roots=decl_roots
            )
        ):
            continue
        filtered_paths.append(p)
    try:
        at_end = {m["path"]: m for m in json.loads(run.output_metadata or "[]")}
    except (json.JSONDecodeError, TypeError, KeyError):
        at_end = {}
    # A new baseline for drift replaces the current facts, never what the run left.
    output_metadata = [
        with_run_end({"path": p, **_collect_output_metadata(p)}, at_end.get(p))
        for p in filtered_paths
    ]

    with unit_of_work(catalog_dir):

        def _legacy_write() -> None:
            import duckdb

            db_path = catalog_dir / "bathos.db"
            if not db_path.exists():
                return
            con = duckdb.connect(str(db_path))
            try:
                con.execute(
                    "UPDATE runs SET output_metadata = ? WHERE id = ?",
                    [json.dumps(output_metadata), run.id],
                )
                con.commit()
            finally:
                con.close()

        emit_or_legacy(
            kind="run.outputs_hashed",
            entity=[run.id],
            # `phase: "rebaseline"` keeps this out of the reference hash set (spec 261023 section
            # 3.3): a rebaseline replaces `output_metadata` for drift purposes, never the reference.
            data={"output_metadata": output_metadata, "phase": "rebaseline"},
            legacy_write=_legacy_write,
            cwd=cwd,
        )

    return output_metadata


def check_output_files(run: Run) -> list[OutputCheckResult]:
    """Verify output files exist and are readable.

    Args:
        run: Run object with output_paths

    Returns:
        List of OutputCheckResult for each file
    """
    from bathos.compact import _collect_output_metadata

    results = []
    for path in run.output_paths:
        meta = _collect_output_metadata(path)
        results.append(
            OutputCheckResult(
                path=path,
                status=meta["status"],
                size_bytes=meta.get("size_bytes", 0),
            )
        )

    return results


def _resolve_local_output_path(
    entry: dict,
    run: Run,
    *,
    worktree_root: Path | str | None = None,
    catalog_dir: Path | None = None,
) -> str:
    """Resolve an output entry's local path using recorded ``path``, ``external_root``, or ``relpath``."""
    raw_path = str(entry.get("path") or "")
    if raw_path and Path(raw_path).exists():
        return raw_path

    relpath = entry.get("relpath")
    if not relpath:
        return raw_path

    ext_root = entry.get("external_root")
    if not ext_root:
        adopted_raw = getattr(run, "adopted_outputs", None)
        if adopted_raw:
            try:
                adopted_list = (
                    json.loads(adopted_raw) if isinstance(adopted_raw, str) else adopted_raw
                )
                if isinstance(adopted_list, list):
                    for ae in adopted_list:
                        if (
                            isinstance(ae, dict)
                            and ae.get("relpath") == relpath
                            and ae.get("external_root")
                        ):
                            ext_root = ae.get("external_root")
                            break
            except (json.JSONDecodeError, TypeError):
                pass
    if ext_root:
        cand_ext = Path(str(ext_root)) / relpath
        if cand_ext.exists():
            return str(cand_ext)

    roots: list[Path] = []
    if worktree_root is not None:
        roots.append(Path(worktree_root))
    if getattr(run, "id", None):
        try:
            from bathos.query import latest_import_receipt

            receipt = latest_import_receipt(run.id, catalog_dir)
            if receipt and receipt.get("local_worktree_root"):
                roots.append(Path(receipt["local_worktree_root"]))
        except (OSError, RuntimeError, ValueError, duckdb.Error):
            pass
    try:
        from bathos.workspace import resolve_workspace

        roots.append(resolve_workspace(Path.cwd()).fs_root)
    except (OSError, RuntimeError, ValueError, duckdb.Error):
        pass

    for root in roots:
        cand = root / relpath
        if cand.exists():
            return str(cand)

    return raw_path


def _resolve_run_outputs_filter(
    run: Run,
    *,
    worktree_root: Path | str | None = None,
    catalog_dir: Path | None = None,
    include: Iterable[str] | None = None,
    exclude: Iterable[str] | None = None,
    roots: Iterable[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Resolve ``(roots, include, exclude)`` for ``run`` from explicit kwargs, run.started event, or sidecar."""
    if include is not None or exclude is not None:
        return (
            tuple(roots) if roots is not None else (),
            tuple(include) if include is not None else (),
            tuple(exclude) if exclude is not None else (),
        )
    if catalog_dir is not None and getattr(run, "id", None):
        try:
            from bathos.index import catalog_readable, connect_read

            if catalog_readable(catalog_dir):
                con = connect_read(catalog_dir, read_only=True)
                try:
                    row = con.execute(
                        "SELECT json_extract(data, '$.sidecar.outputs') FROM events "
                        "WHERE entity_key = ? AND kind = 'run.started' LIMIT 1",
                        [json.dumps([run.id])],
                    ).fetchone()
                    if row and row[0]:
                        out = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                        if isinstance(out, dict):
                            return (
                                tuple(
                                    str(x) for x in (out.get("roots") or []) if isinstance(x, str)
                                ),
                                tuple(
                                    str(x) for x in (out.get("include") or []) if isinstance(x, str)
                                ),
                                tuple(
                                    str(x) for x in (out.get("exclude") or []) if isinstance(x, str)
                                ),
                            )
                finally:
                    con.close()
        except Exception as exc:
            logger.debug("Could not read sidecar outputs from events db for %s: %s", run.id, exc)
    sc_path_raw = getattr(run, "sidecar_path", "") or ""
    if sc_path_raw:
        from bathos.sidecar import SidecarError, parse_sidecar

        candidates: list[Path] = []
        p = Path(sc_path_raw)
        if p.is_absolute():
            candidates.append(p)
        else:
            if worktree_root is not None:
                candidates.append(Path(worktree_root) / p)
            try:
                from bathos.workspace import resolve_workspace

                candidates.append(resolve_workspace(Path.cwd()).fs_root / p)
            except Exception as exc:
                logger.debug("Could not resolve workspace for sidecar path %s: %s", p, exc)
            candidates.append(Path.cwd() / p)
        for cand in candidates:
            if cand.is_file():
                try:
                    sc = parse_sidecar(cand)
                    if sc.outputs is not None:
                        return (sc.outputs.roots, sc.outputs.include, sc.outputs.exclude)
                except SidecarError:
                    pass
                break
    return (), (), ()


def _entry_relpath_for_filter(
    entry: dict,
    *,
    worktree_root: Path | str | None = None,
) -> str | None:
    """Best-effort POSIX relpath of an ``output_metadata`` entry for include/exclude filtering."""
    from bathos.output_tiers.reference import normalize_relpath

    rel = entry.get("relpath")
    if isinstance(rel, str) and rel:
        return rel
    raw = str(entry.get("path") or "")
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        return p.as_posix()
    roots: list[Path] = []
    if worktree_root is not None:
        roots.append(Path(worktree_root))
    try:
        from bathos.workspace import resolve_workspace

        roots.append(resolve_workspace(Path.cwd()).fs_root)
    except Exception as exc:
        logger.debug("Could not resolve workspace for relpath %s: %s", raw, exc)
    for root in roots:
        norm = normalize_relpath(p, root)
        if norm is not None:
            return norm
    return None


def check_output_sha_drift(
    run: Run,
    *,
    worktree_root: Path | str | None = None,
    catalog_dir: Path | None = None,
    include: Iterable[str] | None = None,
    exclude: Iterable[str] | None = None,
    roots: Iterable[str] | None = None,
) -> list[OutputShaDriftResult]:
    """Compare warm-tier output_metadata SHA256 hashes to on-disk files.

    Args:
        run: Run object with output_metadata JSON (warm tier)
        worktree_root: Optional local worktree root for imported relpath resolution
        catalog_dir: Optional catalog directory for import receipt lookup
        include: Optional include globs overriding sidecar lookup
        exclude: Optional exclude globs overriding sidecar lookup
        roots: Optional declared output roots overriding sidecar lookup

    Returns:
        List of OutputShaDriftResult for each catalogued output with a recorded hash
    """
    from bathos.compact import _collect_output_metadata
    from bathos.output_tiers.reference import filter_output_relpath, relpath_under_any_root

    if not run.output_metadata or run.output_metadata == "[]":
        return []

    try:
        entries = json.loads(run.output_metadata)
    except (json.JSONDecodeError, TypeError):
        return []

    if not isinstance(entries, list):
        return []

    decl_roots, decl_include, decl_exclude = _resolve_run_outputs_filter(
        run,
        worktree_root=worktree_root,
        catalog_dir=catalog_dir,
        include=include,
        exclude=exclude,
        roots=roots,
    )

    results: list[OutputShaDriftResult] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path", "")
        recorded = entry.get("sha256")
        if not path:
            continue
        if (
            (decl_include or decl_exclude)
            and (rel := _entry_relpath_for_filter(entry, worktree_root=worktree_root)) is not None
            and (not decl_roots or relpath_under_any_root(rel, decl_roots))
            and not filter_output_relpath(
                rel, include=decl_include, exclude=decl_exclude, roots=decl_roots
            )
        ):
            continue
        if not recorded:
            results.append(
                OutputShaDriftResult(
                    path=path,
                    recorded_sha256="",
                    current_sha256=None,
                    status="UNRECORDED",
                )
            )
            continue

        resolved_path = _resolve_local_output_path(
            entry, run, worktree_root=worktree_root, catalog_dir=catalog_dir
        )
        fresh = _collect_output_metadata(resolved_path)
        if fresh["status"] == "missing":
            results.append(
                OutputShaDriftResult(
                    path=path,
                    recorded_sha256=recorded,
                    current_sha256=None,
                    status="MISSING",
                )
            )
        elif fresh["status"] == "unreadable":
            results.append(
                OutputShaDriftResult(
                    path=path,
                    recorded_sha256=recorded,
                    current_sha256=None,
                    status="UNREADABLE",
                )
            )
        else:
            current = fresh.get("sha256")
            if current and current != recorded:
                results.append(
                    OutputShaDriftResult(
                        path=path,
                        recorded_sha256=recorded,
                        current_sha256=current,
                        status="DRIFT",
                    )
                )
            elif current and current == recorded:
                results.append(
                    OutputShaDriftResult(
                        path=path,
                        recorded_sha256=recorded,
                        current_sha256=current,
                        status="OK",
                    )
                )
            else:
                results.append(
                    OutputShaDriftResult(
                        path=path,
                        recorded_sha256=recorded,
                        current_sha256=None,
                        status="UNREADABLE",
                    )
                )

    return results


def hash_dependency_lock(workspace_root: Path) -> str | None:
    """SHA256 of <workspace_root>/uv.lock, or None if it doesn't exist (debt #1071).

    Captured unconditionally on every run (runner.py) -- cheap, and the incident this
    guards against (a dependency re-pin silently invalidating every prior differential/SC
    result) is a general provenance gap, not something specific to differential runs.
    """
    lock_path = workspace_root / "uv.lock"
    if not lock_path.exists():
        return None
    try:
        h = hashlib.sha256()
        with open(lock_path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


#: Sentinel distinguishing "no current_sha256 supplied" (compute it) from "caller
#: already computed it and it happens to be None" (no uv.lock present) -- see
#: check_dependency_lock_drift's `current_sha256` param (debt #1487).
_UNSET = object()


def check_dependency_lock_drift(
    recorded_sha256: str | None,
    workspace_root: Path,
    *,
    current_sha256: str | None | object = _UNSET,
) -> bool:
    """Return True iff the current uv.lock hash differs from recorded_sha256 (debt #1071).

    Fails open (False, "no drift") if recorded_sha256 is falsy (e.g. a run predating this
    field) or if the current lockfile is itself absent -- nothing to compare against, and
    a missing baseline shouldn't be treated as evidence of change.

    Args:
        current_sha256: Optional precomputed `hash_dependency_lock(workspace_root)` result,
            for a caller (e.g. bathos.blast_radius.assess_blast_radius) that already hashed
            the lockfile once and would otherwise re-hash it on every call in a per-run loop
            (debt #1487). Omit to hash lazily as before -- default behavior is unchanged.
    """
    if not recorded_sha256:
        return False
    current = hash_dependency_lock(workspace_root) if current_sha256 is _UNSET else current_sha256
    if current is None:
        return False
    return current != recorded_sha256


def output_metadata_has_sha_drift(
    output_metadata_json: str | None,
    *,
    worktree_root: Path | str | None = None,
    run_id: str = "",
    catalog_dir: Path | None = None,
) -> bool:
    """Return True if any catalogued output SHA no longer matches disk."""
    if not output_metadata_json or output_metadata_json == "[]":
        return False
    run_obj = Run(
        id=run_id,
        project_slug="",
        command="",
        argv=[],
        git_hash="",
        git_branch="",
        git_dirty=False,
        output_metadata=output_metadata_json,
    )
    return any(
        r.status in ("DRIFT", "MISSING", "UNREADABLE")
        for r in check_output_sha_drift(
            run_obj, worktree_root=worktree_root, catalog_dir=catalog_dir
        )
    )
