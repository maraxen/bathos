from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import logging
import re
import sys
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import MISSING, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
import pyarrow.parquet as pq

from bathos.catalog import read_runs
from bathos.index import catalog_readable, connect_read, validity_unavailable_reason
from bathos.schema import Run
from bathos.telemetry import event

logger = logging.getLogger(__name__)


class CatalogError(Exception):
    """Exception raised when catalog operations fail."""

    pass


def _filter_runs_by_output_file(
    runs: list[Run],
    pattern: str | None = None,
) -> list[Run]:
    """Filter runs by output file glob pattern.

    Checks both cool-tier output_paths and warm-tier output_metadata.
    Missing output files are ignored (status != 'present' is filtered out).

    Args:
        runs: List of Run objects
        pattern: Glob pattern for output file paths (e.g., "*.json")

    Returns:
        Filtered list of runs matching the pattern, or all runs if pattern is None
    """
    if not pattern:
        return runs

    filtered = []
    for run in runs:
        # First check output_paths (cool tier)
        if run.output_paths:
            matches = any(fnmatch.fnmatch(path, pattern) for path in run.output_paths)
            if matches:
                filtered.append(run)
                continue

        # Then check warm-tier output_metadata if no match in output_paths
        if run.output_metadata and run.output_metadata != "[]":
            try:
                output_files = json.loads(run.output_metadata)
                if isinstance(output_files, list):
                    matches = any(
                        fnmatch.fnmatch(f.get("path", ""), pattern)
                        for f in output_files
                        if f.get("status") == "present"
                    )
                    if matches:
                        filtered.append(run)
            except (json.JSONDecodeError, TypeError):
                pass

    return filtered


# Per-field fallbacks the legacy warm reader has always applied to a missing or falsy
# value. Kept verbatim from the old positional `_row_to_run` so the first 37 columns
# (`_WARM_LEGACY_COLUMNS`) read exactly as before.
_WARM_FALSY_DEFAULTS: dict[str, object] = {
    "argv": [],
    "output_paths": [],
    "tags": [],
    "slurm_job_id": "",
    "hostname": "",
    "metadata": "{}",
    "output_metadata": "[]",
    "outcome": "",
    "sidecar_sha256": "",
    "sidecar_path": "",
    "parent_run_id": "",
    "agent_mode": "",
    "sidecar_mode": "",
    "skill_sha256": "",
    "campaign_id": "",
    "script_sha256": "",
    "postmortem_status": "unassigned",
    "postmortem_override": "none",
    "postmortem_verdict_override": "none",
    "postmortem_author": "",
    "postmortem_path": "",
    "postmortem_hypothesis_status": "unassigned",
    "postmortem_summary": "",
    "postmortem_asset_links": "{}",
}
_WARM_NONE_FALSE = frozenset({"outcome_is_residual", "postmortem_has_anomalies"})
_WARM_LEGACY_COLUMNS = frozenset(
    {
        "id", "project_slug", "command", "argv", "git_hash", "git_branch", "git_dirty",
        "timestamp", "duration_s", "exit_code", "status", "output_paths", "tags",
        "schema_version", "slurm_job_id", "hostname", "metadata", "outcome",
        "output_metadata", "sidecar_sha256", "sidecar_path", "parent_run_id", "agent_mode",
        "sidecar_mode", "outcome_is_residual", "skill_sha256", "campaign_id",
        "script_sha256", "postmortem_status", "postmortem_override",
        "postmortem_verdict_override", "postmortem_author", "postmortem_path",
        "postmortem_hypothesis_status", "postmortem_has_anomalies", "postmortem_summary",
        "postmortem_asset_links",
    }
)  # fmt: skip


def _row_to_run(row: tuple, columns: list[str]) -> Run | None:
    """Convert a warm `runs` row to a Run, keyed by column NAME.

    `columns` is the cursor's `description` names for that row. The previous positional
    version read `row[0..36]` and silently dropped every later column (stage_name,
    claim_*, seed, ..., git_provenance_source), so warm get_run/list_runs lost them.

    Fields are looked up by name from the dataclass. Columns absent from the table are
    skipped (the dataclass default applies). A None in a legacy column passes through
    unchanged, as before; a None in any later column takes the dataclass default.
    """
    from dataclasses import fields

    try:
        values = dict(zip(columns, row, strict=False))
        kwargs: dict = {}
        for f in fields(Run):
            if f.name not in values:
                continue
            value = values[f.name]
            if f.name in _WARM_FALSY_DEFAULTS:
                if not value:
                    value = copy.copy(_WARM_FALSY_DEFAULTS[f.name])
            elif f.name in _WARM_NONE_FALSE:
                if value is None:
                    value = False
            elif value is None and f.name not in _WARM_LEGACY_COLUMNS:
                continue
            kwargs[f.name] = value
        return Run(**kwargs)
    except (ValueError, TypeError, IndexError, KeyError) as e:
        raise RuntimeError(f"Failed to convert DuckDB row to Run: {e}") from e


def _resolve_backend(catalog_dir: Path) -> Literal["cool", "warm", "index"]:
    """Determine which backend to use based on catalog state.

    Returns 'index' when the runlog flag is on (spec "Mode"): once cut over,
    `bathos.db` is frozen/absent and the folded index (`bathos.index.
    connect_read`) is the only live source, regardless of whether a stale
    `bathos.db` happens to still be lying around. Otherwise 'warm' if
    catalog_dir/bathos.db exists, else 'cool'.
    """
    from bathos.runlog.mode import is_log_mode

    if is_log_mode(catalog_dir):
        return "index"
    if (catalog_dir / "bathos.db").exists() and _warm_has_runs_table(catalog_dir):
        return "warm"
    return "cool"


def _warm_has_runs_table(catalog_dir: Path) -> bool:
    """True unless bathos.db is readable and definitively lacks a `runs` table (debt #1477).

    A bathos.db can exist without `runs` (a compact that died right after creating
    the file, a foreign DB); picking "warm" then fails every read with a catalog
    error even though the cool fragments are fine. Opens read-only via
    `connect_read`, so it never blocks or is blocked by a writer more than any other
    read. If the DB cannot be opened at all (lock held by a writer, corrupt file)
    this answers True: that keeps the pre-existing behaviour of surfacing the real
    error from the warm path rather than silently serving cool data for a catalog
    that is merely busy or damaged.
    """
    try:
        con = connect_read(catalog_dir, read_only=True)
    except duckdb.Error:
        return True
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_name = 'runs'"
        ).fetchone()
        return bool(row and row[0])
    except duckdb.Error:
        return True
    finally:
        con.close()


def _run_from_index_row(row: dict) -> Run:
    """Build a `Run` from one row of the folded index's `runs` table.

    Column-name keyed, unlike the legacy warm tier's positional
    `_row_to_run` -- `bathos.index.RUNS_DDL`'s column order does not match
    the legacy warm table's, so `SELECT *` position is not portable between
    the two backends; every field is looked up by name here instead.
    """
    from dataclasses import fields

    def _json_list(value: object) -> list:
        if not value:
            return []
        if isinstance(value, str):
            return json.loads(value)
        if isinstance(value, Iterable):
            return list(value)
        return []

    timestamp = row.get("timestamp")
    if isinstance(timestamp, str):
        ts_clean = timestamp.strip()
        timestamp = (
            datetime.fromisoformat(ts_clean.replace("Z", "+00:00")) if ts_clean else None
        )

    kwargs: dict = {}
    for f in fields(Run):
        if f.name not in row:
            continue
        val = row[f.name]
        if f.name in ("argv", "output_paths", "tags"):
            kwargs[f.name] = _json_list(val)
        elif f.name == "timestamp":
            kwargs[f.name] = (
                timestamp
                if timestamp is not None
                else (f.default_factory() if f.default_factory is not MISSING else None)
            )
        elif f.name in _WARM_FALSY_DEFAULTS:
            kwargs[f.name] = val if val else copy.copy(_WARM_FALSY_DEFAULTS[f.name])
        elif f.name in _WARM_NONE_FALSE:
            kwargs[f.name] = False if val is None else val
        else:
            kwargs[f.name] = val
    return Run(**kwargs)


def outcome_provenance(run: Run) -> dict[str, object]:
    """Summarize outcome provenance, flagging active postmortem verdict overrides (#2224)."""
    override = (getattr(run, "postmortem_verdict_override", None) or "").strip()
    is_overridden = bool(override) and override.lower() != "none"
    return {
        "outcome": run.outcome,
        "postmortem_verdict_override": override or "none",
        "is_overridden": is_overridden,
        "note": (
            f"human-overridden via postmortem to {override!r} (not mechanically certified)"
            if is_overridden
            else ""
        ),
    }


# Every listing is newest first, ties broken by run id, so a LIMIT keeps the newest runs.
_WARM_NEWEST_FIRST = " ORDER BY timestamp DESC, id"
# The log index holds `timestamp` as text with the writer's UTC offset: order by the instant.
_INDEX_NEWEST_FIRST = " ORDER BY TRY_CAST(timestamp AS TIMESTAMPTZ) DESC NULLS LAST, id"


def _index_query_runs(catalog_dir: Path, query: str, params: list) -> list[Run]:
    con = connect_read(catalog_dir)
    con.execute("SET TimeZone='UTC'")  # text without an offset is UTC, not local time
    try:
        cur = con.execute(query, params)
        col_names = [d[0] for d in cur.description]
        rows = cur.fetchall()
    finally:
        con.close()
    return [_run_from_index_row(dict(zip(col_names, row, strict=True))) for row in rows]


def _cool_list_runs(
    catalog_dir: Path,
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
    include_superseded: bool = False,
) -> list[Run]:
    """List runs using cool tier (PyArrow Parquet files)."""
    runs = read_runs(catalog_dir)
    if project:
        runs = [r for r in runs if r.project_slug == project]
    if status:
        runs = [r for r in runs if r.status == status]
    if not include_superseded:
        from bathos.validity import resolve_validity

        v_map = resolve_validity([r.id for r in runs], catalog_dir)
        runs = [r for r in runs if not v_map.get(r.id) or not v_map[r.id].is_hidden]
    return runs[:limit]


def list_runs(
    catalog_dir: Path,
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
    include_superseded: bool = False,
) -> list[Run]:
    """List runs from catalog, with optional filtering and limit.

    Dispatches to the index, warm, or cool backend based on catalog state.
    """
    backend = _resolve_backend(catalog_dir)
    if backend == "index":
        return _index_list_runs(
            catalog_dir, project=project, status=status, limit=limit, include_superseded=include_superseded
        )
    if backend == "warm":
        return _warm_list_runs(
            catalog_dir, project=project, status=status, limit=limit, include_superseded=include_superseded
        )
    return _cool_list_runs(
        catalog_dir, project=project, status=status, limit=limit, include_superseded=include_superseded
    )


def hidden_run_ids(catalog_dir: Path, project: str | None = None) -> set[str]:
    """Ids `list_runs` leaves out unless `include_superseded` (superseded, void, affected,
    archived), without loading the runs."""
    if _resolve_backend(catalog_dir) == "cool":
        every = _cool_list_runs(catalog_dir, project=project, limit=sys.maxsize, include_superseded=True)
        shown = _cool_list_runs(catalog_dir, project=project, limit=sys.maxsize)
        return {r.id for r in every} - {r.id for r in shown}
    sql = "SELECT id FROM runs WHERE id NOT IN (SELECT id FROM runs_current)"
    params = []
    if project:
        sql += " AND project_slug = ?"
        params.append(project)
    con = connect_read(catalog_dir)
    try:
        return {r[0] for r in con.execute(sql, params).fetchall()}
    finally:
        con.close()


def _index_list_runs(
    catalog_dir: Path,
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
    include_superseded: bool = False,
) -> list[Run]:
    """List runs from the folded index (flag on; spec AC-3)."""
    table = "runs" if include_superseded else "runs_current"
    query = f"SELECT * FROM {table}"
    params: list = []
    conditions = []
    if project:
        conditions.append("project_slug = ?")
        params.append(project)
    if status:
        conditions.append("status = ?")
        params.append(status)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += f"{_INDEX_NEWEST_FIRST} LIMIT {limit}"
    return _index_query_runs(catalog_dir, query, params)


def _warm_list_runs(
    catalog_dir: Path,
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
    include_superseded: bool = False,
) -> list[Run]:
    """List runs using warm tier (DuckDB)."""
    t_start = time.monotonic()

    con = connect_read(catalog_dir)
    con.execute("SET TimeZone='UTC'")

    # Build query
    table = "runs" if include_superseded else "runs_current"
    query = f"SELECT * FROM {table}"
    params = []
    conditions = []

    if project:
        conditions.append("project_slug = ?")
        params.append(project)
    if status:
        conditions.append("status = ?")
        params.append(status)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += f"{_WARM_NEWEST_FIRST} LIMIT {limit}"

    cur = con.execute(query, params)
    rows = cur.fetchall()
    columns = [d[0] for d in cur.description]

    # Convert rows to Run objects
    runs = []
    for row in rows:
        run = _row_to_run(row, columns)
        if run:
            runs.append(run)

    con.close()

    # Emit telemetry event
    duration_ms = (time.monotonic() - t_start) * 1000
    event("catalog.query", query_kind="ls", duration_ms=int(duration_ms), rows=len(runs))

    return runs


class AmbiguousRunId(Exception):  # noqa: N818 -- spec 261026 D5 name
    """A run-id prefix matches more than one distinct run."""

    def __init__(self, prefix: str, candidates: list[str]) -> None:
        self.prefix = prefix
        self.candidates = candidates
        super().__init__(f"run id prefix {prefix!r} is ambiguous: matches {', '.join(candidates)}")


def _escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _backend_prefix_ids(catalog_dir: Path, prefix: str) -> list[str]:
    """Full ids starting with `prefix` on the index or warm backend (literal prefix match)."""
    try:
        con = connect_read(catalog_dir)
    except Exception:  # noqa: BLE001 -- no readable backend: only the cool tier can answer
        return []
    try:
        rows = con.execute(
            "SELECT id FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'", [_escape_like(prefix)]
        ).fetchall()
    except duckdb.Error:
        return []
    finally:
        con.close()
    return [r[0] for r in rows]


def lookup_run(
    run_id: str,
    catalog_dir: Path,
    *,
    cool_runs: list[Run] | None = None,
    ingest_state: dict | None = None,
) -> Run | None:
    """Resolve a run by unique id prefix, or None (spec 261026 D5; the one helper behind
    postmortem validation, the `near_bound` entity check, scaffold and conclude).

    Candidate full ids are the union of the active backend (index or warm) and the cool
    fragments, deduplicated (a compacted run is in both). More than one distinct id raises
    `AmbiguousRunId`. Exactly one: the backend row wins when it exists; on a warm or cool
    catalog a cool-only run is returned as the cool `Run` itself, tagged `cool_unindexed`. On
    the index (log) backend there is no cool fallback (fresh runs write events only), so a miss
    folds pending events once (`ingest_state` shares that one fold across a whole validation or
    conclude) and retries. Where ingest is a no-op by design (SLURM, `BTH_NO_INGEST=1`) a
    not-yet-ingested run stays unresolved and None comes back.

    `cool_runs` lets a caller doing many lookups pass one pre-read list (one scan, not N).
    """
    if not run_id:
        return None
    backend = _resolve_backend(catalog_dir)

    def candidates() -> tuple[list[str], dict[str, Run]]:
        ids = set(_backend_prefix_ids(catalog_dir, run_id)) if backend != "cool" else set()
        cool_by_id: dict[str, Run] = {}
        if backend != "index":
            pool = cool_runs if cool_runs is not None else read_runs(catalog_dir)
            cool_by_id = {r.id: r for r in pool if r.id.startswith(run_id)}
            ids |= set(cool_by_id)
        return sorted(ids), cool_by_id

    ids, cool_by_id = candidates()
    if not ids and backend == "index" and _fold_once(catalog_dir, ingest_state):
        ids, cool_by_id = candidates()
    if not ids:
        return None
    if len(ids) > 1:
        raise AmbiguousRunId(run_id, ids)
    full = ids[0]
    row: Run | None = None
    if backend == "index":
        row = _index_get_run(full, catalog_dir)
    elif backend == "warm":
        row = _warm_get_run(full, catalog_dir)
    if row is not None:
        return row
    cool = cool_by_id.get(full)
    if cool is None:
        return None
    try:
        meta = json.loads(cool.metadata or "{}")
    except (json.JSONDecodeError, TypeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta[_SOURCE_KEY] = COOL_UNINDEXED_SOURCE
    tagged = copy.copy(cool)
    tagged.metadata = json.dumps(meta)
    return tagged


def _fold_once(catalog_dir: Path, ingest_state: dict | None) -> bool:
    """Fold pending log events into the index once per `ingest_state`. True if one ran now."""
    if ingest_state is not None and ingest_state.get("done"):
        return False
    if ingest_state is not None:
        ingest_state["done"] = True
    from bathos.runlog.ingest import run_ingest

    try:
        return bool(run_ingest(catalog_dir, require_log_mode=False, lock_timeout_s=60.0).ran)
    except Exception as e:  # noqa: BLE001 -- an ingest failure is a miss, not a crash
        logger.warning("lookup_run: ingest failed: %s", e)
        return False


def _cool_get_run(run_id: str, catalog_dir: Path) -> Run | None:
    """Get a single run by exact ID or unambiguous prefix using cool tier (PyArrow)."""
    runs = read_runs(catalog_dir)
    for r in runs:
        if r.id == run_id:
            return r
    prefix_matches = [r for r in runs if r.id.startswith(run_id)]
    unique_ids = sorted({r.id for r in prefix_matches})
    if len(unique_ids) > 1:
        raise AmbiguousRunId(run_id, unique_ids)
    if len(unique_ids) == 1:
        return prefix_matches[0]
    return None


def get_run(
    run_id: str,
    catalog_dir: Path,
    *,
    allow_cool_fallback: bool = False,
    include_superseded: bool = False,
    raise_if_not_found: bool = False,
) -> Run | None:
    """Get a single run by ID or unambiguous prefix, or None if not found.

    Exact ID match is preferred when both an exact ID and longer IDs sharing that
    prefix exist. Raises ``AmbiguousRunId`` if ``run_id`` matches multiple distinct
    runs as a prefix. When 0 matches exist, returns ``None`` by default (or raises
    ``CatalogError`` if ``raise_if_not_found=True``).

    Dispatches to the index, warm, or cool backend based on catalog state.

    `allow_cool_fallback`: on a warm miss, also return a run that exists only
    as a cool fragment (written after the last compact), tagged
    `_source="cool_unindexed"`. Such a Run LACKS compact-time fields
    (`output_metadata` is "[]", postmortem overrides are unapplied), so this is
    opt-in for display callers only (`get_run_tool` / `bth show`). Callers
    that act on outputs or outcomes (blast radius, outputs, pin resolution)
    must keep the default and see None.
    """
    if not run_id:
        if raise_if_not_found:
            raise CatalogError("Run not found: empty run_id")
        return None

    backend = _resolve_backend(catalog_dir)
    if backend == "index":
        run = _index_resolve_run(run_id, catalog_dir)
    elif backend == "warm":
        run = _warm_get_run(run_id, catalog_dir, allow_cool_fallback=allow_cool_fallback)
    else:
        run = _cool_get_run(run_id, catalog_dir)

    if run is None:
        if raise_if_not_found:
            raise CatalogError(f"Run not found: {run_id!r} in catalog {catalog_dir}")
        return None

    if not include_superseded:
        from bathos.errors import HIDDEN_STATE_TO_EXCEPTION, ResultHiddenError
        from bathos.validity import resolve_validity

        v_map = resolve_validity([run.id], catalog_dir)
        v = v_map.get(run.id)
        if v and v.is_hidden:
            exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
            raise exc_cls(
                f"Result {run.id} is hidden ({v.state}): {v.reason or ''} "
                "(`bth show --include-superseded` shows it)",
                run_id=run.id,
                state=v.state,
                defect_id=v.defect_id,
                reason=v.reason,
                replacement_id=v.replacement_id,
            )

    return run


def _index_get_run(run_id: str, catalog_dir: Path) -> Run | None:
    """Get a single run by exact ID from the folded index (flag on; spec AC-3)."""
    runs = _index_query_runs(catalog_dir, "SELECT * FROM runs WHERE id = ?", [run_id])
    return runs[0] if runs else None


def _index_resolve_run(run_id: str, catalog_dir: Path) -> Run | None:
    """Get a single run by exact ID or unambiguous prefix from the folded index."""
    con = connect_read(catalog_dir)
    try:
        cur = con.execute("SELECT * FROM runs WHERE id = ?", [run_id])
        col_names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        if rows:
            return _run_from_index_row(dict(zip(col_names, rows[0], strict=True)))

        prefix_rows = con.execute(
            "SELECT DISTINCT id FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'",
            [_escape_like(run_id)],
        ).fetchall()
        ids = sorted({r[0] for r in prefix_rows})
        if len(ids) > 1:
            raise AmbiguousRunId(run_id, ids)
        if not ids:
            return None

        cur = con.execute("SELECT * FROM runs WHERE id = ?", [ids[0]])
        col_names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        return _run_from_index_row(dict(zip(col_names, rows[0], strict=True))) if rows else None
    finally:
        con.close()


COOL_UNINDEXED_SOURCE = "cool_unindexed"
_SOURCE_KEY = "_source"
_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9_-]+")


def run_source(run: Run) -> str | None:
    """Return the `_source` marker a fallback-read run carries in its metadata, or None."""
    try:
        meta = json.loads(run.metadata or "{}")
    except (json.JSONDecodeError, TypeError):
        return None
    return meta.get(_SOURCE_KEY) if isinstance(meta, dict) else None


def _cool_fallback_exact_paths(run_id: str, catalog_dir: Path) -> list[Path] | None:
    """Return exact-match cool fragment paths for `run_id`, or None if `run_id` is unsafe."""
    if not _SAFE_RUN_ID.fullmatch(run_id or ""):
        return None
    return sorted(
        p
        for p in (catalog_dir / "runs").glob(f"*/run_{run_id}.parquet")
        if not p.name.endswith(".tmp.parquet")
    )


def _cool_fallback_prefix_ids(prefix: str, catalog_dir: Path) -> set[str]:
    """Return distinct cool-fragment run IDs starting with `prefix`."""
    if not _SAFE_RUN_ID.fullmatch(prefix or ""):
        return set()
    ids: set[str] = set()
    for p in (catalog_dir / "runs").glob(f"*/run_{prefix}*.parquet"):
        if p.name.endswith(".tmp.parquet"):
            continue
        name = p.name
        if name.startswith("run_") and name.endswith(".parquet"):
            cand = name[len("run_") : -len(".parquet")]
            if cand.startswith(prefix):
                ids.add(cand)
    return ids


def _cool_fallback_get_run(run_id: str, catalog_dir: Path) -> Run | None:
    """Look up a run that exists only as a cool fragment (written after the last compact).

    Only a single, unambiguous fragment is returned; the run is tagged with
    `_source = "cool_unindexed"` so callers can tell it has not been compacted.
    run_id is restricted to a safe charset before any glob is built.
    """
    t_start = time.monotonic()
    matches = _cool_fallback_exact_paths(run_id, catalog_dir)
    if not matches:
        return None
    if len(matches) > 1:
        event(
            "catalog.cool_fallback_ambiguous",
            run_id=run_id,
            paths=[str(p) for p in matches],
        )
        return None

    from bathos.compact import _apply_migrations

    try:
        table = pq.read_table(matches[0])
        run = _apply_migrations(Run.from_arrow_row(table.to_pydict(), 0))
    except Exception as exc:
        logger.warning("Cool fallback for run %s failed to read %s: %s", run_id, matches[0], exc)
        return None

    try:
        meta = json.loads(run.metadata or "{}")
    except (json.JSONDecodeError, TypeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta[_SOURCE_KEY] = COOL_UNINDEXED_SOURCE
    run.metadata = json.dumps(meta)

    duration_ms = (time.monotonic() - t_start) * 1000
    event("catalog.query", query_kind="get_cool_fallback", duration_ms=int(duration_ms), rows=1)
    return run


def _warm_get_run(run_id: str, catalog_dir: Path, *, allow_cool_fallback: bool = False) -> Run | None:
    """Get a single run by exact ID or unambiguous prefix using warm tier (DuckDB)."""
    t_start = time.monotonic()

    con = connect_read(catalog_dir)
    try:
        con.execute("SET TimeZone='UTC'")

        cur = con.execute("SELECT * FROM runs WHERE id = ?", [run_id])
        rows = cur.fetchall()
        columns = [d[0] for d in cur.description]

        if rows:
            run = _row_to_run(rows[0], columns)
            duration_ms = (time.monotonic() - t_start) * 1000
            event("catalog.query", query_kind="get", duration_ms=int(duration_ms), rows=len(rows))
            return run

        prefix_rows = con.execute(
            "SELECT DISTINCT id FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'",
            [_escape_like(run_id)],
        ).fetchall()
        warm_ids = {r[0] for r in prefix_rows}

        cool_ids: set[str] = set()
        if allow_cool_fallback:
            exact_cool = _cool_fallback_exact_paths(run_id, catalog_dir)
            if exact_cool:
                # Exact match (or exact-ID multi-slug ambiguity) in cool tier takes precedence.
                con.close()
                return _cool_fallback_get_run(run_id, catalog_dir)
            cool_ids = _cool_fallback_prefix_ids(run_id, catalog_dir)

        all_ids = sorted(warm_ids | cool_ids)
        if len(all_ids) > 1:
            raise AmbiguousRunId(run_id, all_ids)

        if not all_ids:
            duration_ms = (time.monotonic() - t_start) * 1000
            event("catalog.query", query_kind="get", duration_ms=int(duration_ms), rows=0)
            return None

        resolved_id = all_ids[0]
        if resolved_id in warm_ids:
            cur = con.execute("SELECT * FROM runs WHERE id = ?", [resolved_id])
            rows = cur.fetchall()
            columns = [d[0] for d in cur.description]
            run = _row_to_run(rows[0], columns) if rows else None
            duration_ms = (time.monotonic() - t_start) * 1000
            event("catalog.query", query_kind="get", duration_ms=int(duration_ms), rows=len(rows))
            return run
    finally:
        con.close()

    return _cool_fallback_get_run(resolved_id, catalog_dir)


def _cool_find_runs(
    catalog_dir: Path,
    since: datetime | None = None,
    project: str | None = None,
    status: str | None = None,
    tags: list[str] | None = None,
    slurm_job_id: str | None = None,
    include_superseded: bool = False,
) -> list[Run]:
    """Find runs using cool tier (PyArrow)."""
    runs = read_runs(catalog_dir)
    if not include_superseded:
        from bathos.validity import resolve_validity

        v_map = resolve_validity([r.id for r in runs], catalog_dir)
        runs = [r for r in runs if not v_map.get(r.id) or not v_map[r.id].is_hidden]
    if since:
        runs = [r for r in runs if r.timestamp >= since]
    if project:
        runs = [r for r in runs if r.project_slug == project]
    if status:
        runs = [r for r in runs if r.status == status]
    if tags:
        runs = [r for r in runs if any(t in r.tags for t in tags)]
    if slurm_job_id:
        runs = [r for r in runs if r.slurm_job_id == slurm_job_id]
    return runs


def find_runs(
    catalog_dir: Path,
    since: datetime | None = None,
    project: str | None = None,
    status: str | None = None,
    tags: list[str] | None = None,
    slurm_job_id: str | None = None,
    include_superseded: bool = False,
) -> list[Run]:
    """Find runs with multiple filter criteria.

    Dispatches to the index, warm, or cool backend based on catalog state.
    """
    backend = _resolve_backend(catalog_dir)
    if backend == "index":
        return _index_find_runs(
            catalog_dir,
            since=since,
            project=project,
            status=status,
            tags=tags,
            slurm_job_id=slurm_job_id,
            include_superseded=include_superseded,
        )
    if backend == "warm":
        return _warm_find_runs(
            catalog_dir,
            since=since,
            project=project,
            status=status,
            tags=tags,
            slurm_job_id=slurm_job_id,
            include_superseded=include_superseded,
        )
    return _cool_find_runs(
        catalog_dir,
        since=since,
        project=project,
        status=status,
        tags=tags,
        slurm_job_id=slurm_job_id,
        include_superseded=include_superseded,
    )


def _index_find_runs(
    catalog_dir: Path,
    since: datetime | None = None,
    project: str | None = None,
    status: str | None = None,
    tags: list[str] | None = None,
    slurm_job_id: str | None = None,
    include_superseded: bool = False,
) -> list[Run]:
    """Find runs in the folded index (flag on; spec AC-3).

    `since` and `tags` are applied in Python after the fetch, like the cool
    backend: the index's `timestamp` column is text (an RFC3339 string, spec
    "Line envelope"), not a DuckDB TIMESTAMP, so comparing it against a
    `datetime` parameter belongs on the already-parsed `Run.timestamp`
    values, not as a SQL predicate; `tags` is JSON-encoded text for the same
    reason `_warm_find_runs` also filters it in Python.
    """
    table = "runs" if include_superseded else "runs_current"
    query = f"SELECT * FROM {table}"
    params: list = []
    conditions = []
    if project:
        conditions.append("project_slug = ?")
        params.append(project)
    if status:
        conditions.append("status = ?")
        params.append(status)
    if slurm_job_id:
        conditions.append("slurm_job_id = ?")
        params.append(slurm_job_id)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += _INDEX_NEWEST_FIRST

    runs = _index_query_runs(catalog_dir, query, params)
    if since:
        runs = [r for r in runs if r.timestamp >= since]
    if tags:
        runs = [r for r in runs if any(t in r.tags for t in tags)]
    return runs


def _warm_find_runs(
    catalog_dir: Path,
    since: datetime | None = None,
    project: str | None = None,
    status: str | None = None,
    tags: list[str] | None = None,
    slurm_job_id: str | None = None,
    include_superseded: bool = False,
) -> list[Run]:
    """Find runs using warm tier (DuckDB)."""
    t_start = time.monotonic()

    con = connect_read(catalog_dir)
    con.execute("SET TimeZone='UTC'")

    table = "runs" if include_superseded else "runs_current"
    query = f"SELECT * FROM {table}"
    params = []
    conditions = []

    if since:
        conditions.append("timestamp >= ?")
        params.append(since)
    if project:
        conditions.append("project_slug = ?")
        params.append(project)
    if status:
        conditions.append("status = ?")
        params.append(status)
    if slurm_job_id:
        conditions.append("slurm_job_id = ?")
        params.append(slurm_job_id)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += _WARM_NEWEST_FIRST

    cur = con.execute(query, params)
    rows = cur.fetchall()
    columns = [d[0] for d in cur.description]

    # For tags filtering, need to check each run (tags are stored as arrays)
    runs = []
    for row in rows:
        run = _row_to_run(row, columns)
        if run:
            if tags and not any(t in run.tags for t in tags):
                continue
            runs.append(run)

    con.close()

    # Emit telemetry event
    duration_ms = (time.monotonic() - t_start) * 1000
    event("catalog.query", query_kind="find", duration_ms=int(duration_ms), rows=len(runs))

    return runs


def _is_read_only_violation(exc: BaseException) -> bool:
    """True if `exc` is DuckDB refusing a write on a read-only connection.

    DuckDB rejects the statement at bind time with `InvalidInputException:
    Cannot execute statement of type "INSERT" on database "..." which is
    attached in read-only mode!` -- so the write has NOT been partially
    applied and is safe to retry on a read-write connection. Matching the
    message is the only way to tell this apart from a genuine SQL error:
    both arrive as the same exception type.
    """
    return "read-only mode" in str(exc)


def _is_missing_runs_table(exc: BaseException) -> bool:
    """True only if `exc` is DuckDB reporting that the `runs` table does not exist.

    DuckDB raises `CatalogException` ("Table with name runs does not exist!")
    for this condition. Syntax errors (`ParserException`), binder errors, and
    I/O or lock errors (`IOException`) arrive as other types, so they never
    match. Debt #2812: any SQL error used to be reported as a missing catalog.
    """
    return isinstance(exc, duckdb.CatalogException) and bool(
        re.search(r"\bruns\b", str(exc), re.IGNORECASE)
    )


_RAW_RUNS_RE = re.compile(r'(?i)\b(?:FROM|JOIN)\s+(?:[a-zA-Z_]\w*\s*\.\s*)?"?runs"?(?!_current\b)\b')


def run_sql(
    sql: str,
    catalog_dir: Path | None = None,
    *,
    include_superseded: bool = False,
    allow_hidden: bool = False,
) -> list[tuple]:
    """Execute a raw DuckDB SQL query and return rows as list of tuples.

    If catalog_dir is provided, attempts to open warm tier catalog (bathos.db).
    If warm DB doesn't exist and query requires it (e.g., SELECT FROM runs),
    DuckDB will raise an appropriate error.
    Otherwise, connects to DuckDB without a specific catalog (for arbitrary queries).
    """
    t_start = time.monotonic()
    result = []

    def _open(read_only: bool) -> duckdb.DuckDBPyConnection:
        if catalog_dir is None:
            return duckdb.connect()
        return connect_read(catalog_dir, read_only=read_only, missing="empty")

    if catalog_dir is not None and _RAW_RUNS_RE.search(sql) and not (include_superseded or allow_hidden):
        try:
            chk_con = _open(True)
            unavailable = validity_unavailable_reason(chk_con)
            if unavailable:
                import sys

                print(
                    f"Notice: {unavailable}; 'runs' was not checked for hidden results.",
                    file=sys.stderr,
                )
            tables = {
                r[0]
                for r in chk_con.execute(
                    "SELECT table_name FROM duckdb_tables()"
                ).fetchall()
            }
            if "validity_cache" in tables:
                cnt_row = chk_con.execute(
                    "SELECT count(*) FROM validity_cache WHERE validity_state IN ('void', 'affected', 'superseded', 'archived')"
                ).fetchone()
                if cnt_row and cnt_row[0] > 0:
                    import sys

                    print(
                        f"Notice: query targets 'runs' (unmuted history including {cnt_row[0]} hidden/void results). "
                        "Query 'runs_current' to inspect active results or pass --allow-hidden / --include-superseded.",
                        file=sys.stderr,
                    )
            chk_con.close()
        except Exception as exc:
            logger.debug("Could not check validity_cache notice before SQL query: %s", exc)

    # Open read-only first: a read-write connection holds an EXCLUSIVE file
    # lock and shuts out every concurrent reader, and `bth sql` is almost
    # always a SELECT. Escalate to read-write only once DuckDB tells us the
    # statement actually writes.
    read_only = True
    while True:
        con = _open(read_only)
        con.execute("SET TimeZone='UTC'")
        try:
            result = con.execute(sql).fetchall()
            break
        except Exception as e:
            if read_only and _is_read_only_violation(e):
                # A write. Reopen read-write and run it for real; the
                # read-only attempt rejected the statement before executing
                # it, so nothing has been applied twice.
                read_only = False
                continue
            # A genuinely missing `runs` table gets a remedy hint. Every other
            # error (lock, I/O, syntax, binder) re-raises with its original text.
            if catalog_dir is not None and _is_missing_runs_table(e):
                from bathos.runlog.mode import is_log_mode

                if is_log_mode(catalog_dir):
                    # `bth compact` builds the legacy warm tier only; in log mode
                    # the runs view is folded from the event log instead.
                    raise RuntimeError(
                        "No warm catalog (log mode): the run index for "
                        f"{catalog_dir} has not been folded from the event log yet. "
                        "Ingest with run_ingest()."
                    ) from e
                if not catalog_readable(catalog_dir):
                    raise RuntimeError("No warm catalog. Run `bth compact` first.") from e
            raise
        finally:
            con.close()

    # Emit telemetry event
    duration_ms = (time.monotonic() - t_start) * 1000
    event("catalog.query", query_kind="sql", duration_ms=int(duration_ms), rows=len(result))

    return result


def lineage(run_id: str, catalog_dir: Path, depth: int = 50) -> list[Run]:
    """Return ancestor chain of run_id following parent_run_id links (recursive CTE).

    Args:
        run_id: The run ID to trace ancestry for.
        catalog_dir: Path to catalog directory.
        depth: Maximum number of ancestor hops to traverse. The starting run is
            depth 0, so depth=0 returns only that run and depth=50 (the default)
            reproduces the historical hardcoded cycle guard. Also bounds runaway
            recursion on a cyclic parent_run_id chain.

    Returns:
        List of Run objects in chronological order (oldest ancestor first).
        Returns empty list if run not found or catalog doesn't exist.

    Raises:
        ValueError: If depth is negative.
        CatalogError: If the query fails due to a schema or database error.
    """
    if depth < 0:
        raise ValueError(f"depth must be >= 0, got {depth}")

    if not catalog_readable(catalog_dir):
        return []

    db = connect_read(catalog_dir, read_only=True)
    db.execute("SET TimeZone='UTC'")
    try:
        # Use recursive CTE to find all ancestors
        # COALESCE handles both NULL and empty string for parent_run_id
        # a.depth < ? bounds the walk: it is both the caller's requested limit and
        # the cycle guard. Bound as a parameter, never interpolated.
        cur = db.execute(
            """
            WITH RECURSIVE ancestors AS (
                SELECT *, 0 AS depth FROM runs WHERE id = ?
                UNION ALL
                SELECT r.*, a.depth + 1 FROM runs r
                INNER JOIN ancestors a ON r.id = a.parent_run_id
                WHERE COALESCE(a.parent_run_id, '') != '' AND a.depth < ?
            )
            SELECT * EXCLUDE (depth) FROM ancestors ORDER BY timestamp
        """,
            [run_id, depth],
        )
        rows = cur.fetchall()
        columns = [d[0] for d in cur.description]
        runs = [_row_to_run(row, columns) for row in rows]
        return [run for run in runs if run is not None]
    except Exception as e:
        raise CatalogError(f"Failed to query lineage for run {run_id}: {e}") from e
    finally:
        db.close()


@dataclass(frozen=True)
class LineageGraph:
    """Result of a multi-parent ancestor DAG walk for a run (WP20)."""

    root_run_id: str
    runs: list[Run]
    edges: list[tuple[str, str]]
    parent_edges: dict[str, list[str]]
    cycles: list[list[str]]
    cycle_detected: bool
    truncated: bool = False


def lineage_graph(run_id: str, catalog_dir: Path, depth: int = 50) -> LineageGraph:
    """Traverse the full multi-parent ancestor DAG (``run_edges`` + ``parent_run_id``).

    Terminates cleanly and reports any cycle present in storage instead of
    looping or silently truncating.

    Args:
        run_id: Starting run ID (full or unambiguous prefix).
        catalog_dir: Path to catalog directory.
        depth: Maximum number of ancestor hops to traverse.

    Returns:
        :class:`LineageGraph` with chronologically ordered runs, edges, and cycle report.
    """
    if depth < 0:
        raise ValueError(f"depth must be >= 0, got {depth}")

    if not catalog_readable(catalog_dir):
        return LineageGraph(
            root_run_id=run_id,
            runs=[],
            edges=[],
            parent_edges={},
            cycles=[],
            cycle_detected=False,
        )

    root_run = get_run(run_id, catalog_dir, include_superseded=True)
    if root_run is None:
        return LineageGraph(
            root_run_id=run_id,
            runs=[],
            edges=[],
            parent_edges={},
            cycles=[],
            cycle_detected=False,
        )

    db = connect_read(catalog_dir, read_only=True)
    db.execute("SET TimeZone='UTC'")
    try:
        edge_map: dict[str, set[str]] = {}
        with suppress(duckdb.Error):
            for child_id, parent_id in db.execute(
                "SELECT child_run_id, parent_run_id FROM run_edges"
            ).fetchall():
                if child_id and parent_id:
                    edge_map.setdefault(str(child_id), set()).add(str(parent_id))

        with suppress(Exception):
            from bathos.campaign_edges import _uningested_edges
            from bathos.runlog.mode import is_log_mode

            if is_log_mode(catalog_dir):
                extra = _uningested_edges(db, catalog_dir, "run", "runs")
                for cid, pids in extra.items():
                    edge_map.setdefault(str(cid), set()).update(str(p) for p in pids if p)

        fetched: dict[str, Run | None] = {root_run.id: root_run}

        def _fetch(rid: str) -> Run | None:
            if rid in fetched:
                return fetched[rid]
            cur = db.execute("SELECT * FROM runs WHERE id = ?", [rid])
            row = cur.fetchone()
            if row is None:
                fetched[rid] = None
                return None
            columns = [d[0] for d in cur.description]
            run_obj = _row_to_run(row, columns)
            fetched[rid] = run_obj
            return run_obj

        def _parents_of(rid: str) -> list[str]:
            parents: set[str] = set(edge_map.get(rid, ()))
            robj = _fetch(rid)
            if robj is not None and robj.parent_run_id:
                parents.add(robj.parent_run_id)
            return sorted(parents)

        state: dict[str, int] = {}
        min_depth: dict[str, int] = {}
        stack: list[str] = []
        recorded_edges: set[tuple[str, str]] = set()
        cycles: list[list[str]] = []
        seen_cycle_sigs: set[tuple[str, ...]] = set()
        truncated = False

        def _dfs(cur_id: str, cur_depth: int) -> None:
            nonlocal truncated
            state[cur_id] = 1
            min_depth[cur_id] = min(min_depth.get(cur_id, cur_depth), cur_depth)
            stack.append(cur_id)
            for p_id in _parents_of(cur_id):
                recorded_edges.add((cur_id, p_id))
                if state.get(p_id) == 1:
                    idx = stack.index(p_id)
                    cyc = [*stack[idx:], p_id]
                    sig = tuple(cyc)
                    if sig not in seen_cycle_sigs:
                        seen_cycle_sigs.add(sig)
                        cycles.append(cyc)
                    continue
                if cur_depth >= depth:
                    truncated = True
                    continue
                next_d = cur_depth + 1
                if state.get(p_id, 0) == 0 or (
                    state.get(p_id) == 2 and next_d < min_depth.get(p_id, next_d)
                ):
                    _dfs(p_id, next_d)
            stack.pop()
            state[cur_id] = 2

        _dfs(root_run.id, 0)

        runs = sorted(
            [r for r in fetched.values() if r is not None],
            key=lambda r: (r.timestamp, r.id),
        )
        edges = sorted(recorded_edges)
        parent_edges: dict[str, list[str]] = {}
        for cid, pid in edges:
            parent_edges.setdefault(cid, []).append(pid)
        return LineageGraph(
            root_run_id=root_run.id,
            runs=runs,
            edges=edges,
            parent_edges=parent_edges,
            cycles=cycles,
            cycle_detected=bool(cycles),
            truncated=truncated,
        )
    except Exception as e:
        raise CatalogError(f"Failed to query lineage graph for run {run_id}: {e}") from e
    finally:
        db.close()


def read_import_receipts(run_id: str, catalog_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return all `import_receipts` rows for ``run_id`` ordered newest first."""
    from bathos.config import default_catalog_dir
    from bathos.runlog.mode import is_log_mode

    cd = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    if not is_log_mode(cd) or not catalog_readable(cd):
        return []
    con = connect_read(cd, read_only=True, wire_validity=False)
    try:
        cur = con.execute(
            "SELECT * FROM import_receipts WHERE run_id = ? "
            "ORDER BY imported_at DESC, bundle_sha256 DESC",
            [run_id],
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    except duckdb.Error:
        return []
    finally:
        con.close()


def latest_import_receipt(run_id: str, catalog_dir: Path | None = None) -> dict[str, Any] | None:
    """Return the latest `import_receipts` row for ``run_id``, or None."""
    receipts = read_import_receipts(run_id, catalog_dir)
    return receipts[0] if receipts else None


def _file_matches_sha256(path: Path, expected_sha: str) -> bool:
    if not path.is_file():
        return False
    if not expected_sha:
        return True
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha
    except OSError:
        return False


def _probe_sidecar_in_root(ws_root: Path, sidecar_path: str, expected_sha: str) -> Path | None:
    if not sidecar_path or not ws_root.is_dir():
        return None
    p = Path(sidecar_path)
    if not p.is_absolute():
        cand = ws_root / p
        if _file_matches_sha256(cand, expected_sha):
            return cand.resolve()
        return None
    if expected_sha:
        for idx in range(1, len(p.parts)):
            rel_cand = ws_root.joinpath(*p.parts[idx:])
            if _file_matches_sha256(rel_cand, expected_sha):
                return rel_cand.resolve()
    return None


def resolve_local_sidecar_path(
    run: Run,
    catalog_dir: Path | None = None,
    worktree_root: Path | str | None = None,
) -> Path | None:
    """Resolve a SHA-256-verified local sidecar path for ``run`` (spec 261125 §4.3).

    Checks local checkout first (explicit ``worktree_root``, ``import_receipts.local_worktree_root``,
    current workspace, or ``run.sidecar_path``), then ``import_receipts.local_sidecar_path``,
    then ``<catalog_dir>/imported_sidecars/<run_id>/<sha256>.bth.toml``, then
    ``<catalog_dir>/sidecars/snapshots/``.
    """
    from bathos.config import default_catalog_dir
    from bathos.workspace import resolve_workspace

    cd = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    expected_sha = (run.sidecar_sha256 or "").strip()
    recorded_path = (run.sidecar_path or "").strip()
    if not expected_sha and not recorded_path:
        return None

    receipt = latest_import_receipt(run.id, cd)

    ws_candidates: list[Path] = []
    seen_roots: set[str] = set()

    def _add_ws(raw_root: Path | str | None) -> None:
        if not raw_root:
            return
        p = Path(raw_root)
        key = str(p)
        if key not in seen_roots:
            seen_roots.add(key)
            ws_candidates.append(p)

    if worktree_root is not None:
        _add_ws(worktree_root)
    if receipt and receipt.get("local_worktree_root"):
        _add_ws(receipt["local_worktree_root"])
    with suppress(Exception):
        _add_ws(resolve_workspace(Path.cwd()).fs_root)

    for ws_root in ws_candidates:
        matched = _probe_sidecar_in_root(ws_root, recorded_path, expected_sha)
        if matched is not None:
            return matched

    if worktree_root is None and recorded_path and not run.imported_from_host and receipt is None:
        p = Path(recorded_path)
        if p.is_absolute() and _file_matches_sha256(p, expected_sha):
            return p.resolve()

    if receipt and receipt.get("local_sidecar_path"):
        rec_sc = Path(receipt["local_sidecar_path"])
        if _file_matches_sha256(rec_sc, expected_sha):
            return rec_sc.resolve()

    if expected_sha:
        imported_cached = cd / "imported_sidecars" / run.id / f"{expected_sha}.bth.toml"
        if _file_matches_sha256(imported_cached, expected_sha):
            return imported_cached.resolve()

        for snap in (
            Path.home() / ".bth" / "sidecar-cache" / expected_sha[:2] / f"{expected_sha}.bth.toml",
            Path.home() / ".bth" / "sidecar-cache" / f"{expected_sha}.bth.toml",
            cd / "sidecars" / "snapshots" / f"{expected_sha}.bth.toml",
            cd / "sidecars" / "snapshots" / f"{run.id}.bth.toml",
        ):
            if _file_matches_sha256(snap, expected_sha):
                return snap.resolve()

    return None


def get_run_probe_records(run_id: str, catalog_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return ingested ``ProbeRecord`` dictionaries attached to *run_id*."""
    from bathos.config import default_catalog_dir
    from bathos.probe_ingest import read_run_probe_records

    cd = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    run = get_run(run_id, cd, allow_cool_fallback=True)
    if run is None:
        return []
    return read_run_probe_records(run)
