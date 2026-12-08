"""WP21b blast-radius propagation overlay hook (Spec 261123 §3.2, §3.11.2, §7.5, §12.2 WP21b).

Queries active (uncleared) entries in ``blast_radius_ledger`` via ``bathos.blast_radius``
read helpers (never calling ``duckdb.connect`` directly — AC-18) for the evidence runs
referenced by each parity cell:
- Unaffected or cleared records/cells are left completely unchanged.
- Active ``affected`` or ``unverifiable`` anchors mark passing/contested/hidden-run cells
  ``inconclusive`` and attach ``blast_radius:<anchor>`` to ``cell["flags"]``.
- Existing ``fail`` verdicts keep ``verdict == "fail"`` (precedence over ``inconclusive``)
  and still receive ``blast_radius:<anchor>``.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from bathos.blast_radius import (
    _LEDGER_RECORD_COLUMNS,
    _LEDGER_RECORD_COLUMNS_LEGACY,
    BlastRadiusRecord,
    _is_missing_ledger_table,
    _record_from_values,
    read_ledger_fragments,
)
from bathos.config import default_catalog_dir
from bathos.index import connect_read
from bathos.runlog.mode import is_log_mode

if TYPE_CHECKING:
    from bathos.parity.grader import CellOverlayHook, ContextCellHook
    from bathos.parity.grader_core import GradeContext

_ACTIVE_BLAST_STATES = frozenset({"affected", "unverifiable"})
_SKIPPED_VERDICTS = frozenset({"waived", "not_covered"})
_ACTIVE_CELL_VERDICTS = frozenset({"pass", "fail", "inconclusive", "contested"})
_AUX_CELL_SCALAR_KEYS = (
    "nc_run_id",
    "basis_run_id",
    "tolerance_basis_run_id",
    "transcription_run_id",
)
_AUX_CELL_LIST_KEYS = ("nc_run_ids", "auxiliary_run_ids", "aux_run_ids")


def format_blast_radius_flag(record: BlastRadiusRecord) -> str:
    """Format ``blast_radius:<anchor>`` flag from a ``BlastRadiusRecord``."""
    kind = (record.anchor_kind or "").strip()
    val = (record.anchor_value or "").strip()
    if kind and val:
        anchor = val if val.startswith(f"{kind}:") else f"{kind}:{val}"
    elif val:
        anchor = val
    elif kind:
        anchor = kind
    else:
        anchor = "unknown"
    return f"blast_radius:{anchor}"


def _is_active_anchor(record: BlastRadiusRecord | None) -> bool:
    return (
        record is not None
        and (record.anchor_kind or "").strip() != "dependency_range"
        and record.to_state in _ACTIVE_BLAST_STATES
    )


def _anchor_key(record: BlastRadiusRecord) -> tuple[str, str]:
    kind = (record.anchor_kind or "").strip()
    val = (record.anchor_value or "").strip()
    if kind and val.startswith(f"{kind}:"):
        val = val[len(kind) + 1 :].strip()
    return (kind, val)


def _fold_active_anchors(records: Sequence[BlastRadiusRecord]) -> list[BlastRadiusRecord]:
    """Fold full ledger history for one entity keyed by ``(anchor_kind, anchor_value)``.

    Mirrors ``validity.py:1153-1166``:
    - ``dependency_range`` records are per-revision defect exemptions and never
      flag or clear non-``dependency_range`` blast-radius anchors.
    - Clearing anchor A never suppresses a concurrent active anchor B.
    - A blanket clear (empty ``anchor_kind`` and ``anchor_value``) clears all
      active non-``dependency_range`` anchors recorded prior to it.
    """
    ordered = sorted(records, key=lambda r: (r.amended_at or "", r.id or ""))
    active_by_anchor: dict[tuple[str, str], BlastRadiusRecord] = {}
    for rec in ordered:
        kind, val = _anchor_key(rec)
        if kind == "dependency_range":
            continue
        state = (rec.to_state or "").strip()
        if state in _ACTIVE_BLAST_STATES:
            active_by_anchor[(kind, val)] = rec
        elif state == "cleared":
            if not kind and not val:
                active_by_anchor.clear()
            else:
                active_by_anchor.pop((kind, val), None)
    return list(active_by_anchor.values())


def _query_warm_blast_records(
    con: duckdb.DuckDBPyConnection,
    entity_ids: Sequence[str],
) -> list[BlastRadiusRecord]:
    if not entity_ids:
        return []
    out: list[BlastRadiusRecord] = []
    chunk_size = 500
    for start in range(0, len(entity_ids), chunk_size):
        chunk = list(entity_ids[start : start + chunk_size])
        placeholders = ", ".join("?" for _ in chunk)

        def _run_query(cols: tuple[str, ...]) -> list[tuple[Any, ...]]:
            cols_sql = ", ".join(cols)
            return con.execute(
                f"SELECT {cols_sql} FROM blast_radius_ledger "  # noqa: S608
                f"WHERE entity_type = 'run' AND entity_id IN ({placeholders}) "
                "ORDER BY amended_at ASC, id ASC",
                chunk,
            ).fetchall()

        try:
            used_cols = _LEDGER_RECORD_COLUMNS
            rows = _run_query(used_cols)
        except duckdb.BinderException:
            used_cols = _LEDGER_RECORD_COLUMNS_LEGACY
            rows = _run_query(used_cols)
        except duckdb.Error as exc:
            if _is_missing_ledger_table(exc):
                return []
            raise

        for row in rows:
            out.append(_record_from_values(dict(zip(used_cols, row, strict=True))))
    return out


def _read_ledger_records_for_runs(
    cat: Path,
    run_ids: Sequence[str],
) -> dict[str, list[BlastRadiusRecord]]:
    """Read full unfolded blast-radius ledger history for *run_ids*."""
    target_ids = sorted({str(r) for r in run_ids if r})
    if not target_ids or not cat.exists():
        return {}
    target_set = set(target_ids)

    if is_log_mode(cat):
        con = connect_read(cat, read_only=True, wire_validity=False, missing="empty")
        try:
            recs = _query_warm_blast_records(con, target_ids)
        finally:
            con.close()
        grouped: dict[str, list[BlastRadiusRecord]] = {}
        for rec in recs:
            grouped.setdefault(rec.entity_id, []).append(rec)
        for rid_list in grouped.values():
            rid_list.sort(key=lambda r: (r.amended_at or "", r.id or ""))
        return grouped

    by_pk: dict[str, BlastRadiusRecord] = {}
    db_path = cat / "bathos.db"
    if db_path.exists():
        try:
            con = connect_read(cat, read_only=True, wire_validity=False)
        except duckdb.ConnectionException as exc:
            if "different configuration" not in str(exc).lower():
                raise
            con = connect_read(cat, read_only=False, wire_validity=False)
        try:
            for rec in _query_warm_blast_records(con, target_ids):
                by_pk[rec.id] = rec
        finally:
            con.close()

    if (cat / "blast_radius").is_dir():
        for rec in read_ledger_fragments(cat):
            if rec.entity_type == "run" and rec.entity_id in target_set:
                by_pk.setdefault(rec.id, rec)

    grouped = {}
    for rec in by_pk.values():
        grouped.setdefault(rec.entity_id, []).append(rec)
    for rid_list in grouped.values():
        rid_list.sort(key=lambda r: (r.amended_at or "", r.id or ""))
    return grouped


def _resolve_catalog_dir(
    catalog_dir: Path | str | None,
    context: GradeContext | None,
) -> Path | None:
    if catalog_dir is not None:
        return Path(catalog_dir)
    if context is not None:
        ctx_cat = getattr(context, "catalog_dir", None)
        if ctx_cat is not None:
            return Path(ctx_cat)
        if getattr(context, "portable_context", None) is not None:
            return None
        if getattr(context, "validity_by_id", None) is not None and hasattr(context, "catalog_dir"):
            return None
    return default_catalog_dir()


def _resolve_validity_map(context: GradeContext | None) -> Mapping[str, Any]:
    if context is None:
        return {}
    direct = getattr(context, "validity_by_id", None)
    if isinstance(direct, Mapping) and direct:
        return direct
    portable_ctx = getattr(context, "portable_context", None)
    if portable_ctx is not None:
        pv = getattr(portable_ctx, "validity_by_id", None)
        if isinstance(pv, Mapping):
            return pv
    return {}


def _extend_run_ids(dest: list[str], seen: set[str], raw: Any) -> None:
    if isinstance(raw, str):
        rid = raw.strip()
        if rid and rid not in seen:
            seen.add(rid)
            dest.append(rid)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        for item in raw:
            if isinstance(item, str):
                rid = item.strip()
                if rid and rid not in seen:
                    seen.add(rid)
                    dest.append(rid)


def _auxiliary_candidate_runs(
    cell: Mapping[str, Any],
    *,
    context: GradeContext | None,
    verdict: str,
    superseded: set[str],
    already_seen: set[str],
) -> list[str]:
    """Collect G23 NC run IDs and auxiliary run IDs surfaced on *cell* or *context*."""
    out: list[str] = []
    seen = set(superseded) | set(already_seen)

    for key in _AUX_CELL_SCALAR_KEYS:
        _extend_run_ids(out, seen, cell.get(key))
    for key in _AUX_CELL_LIST_KEYS:
        _extend_run_ids(out, seen, cell.get(key))

    if context is None or verdict not in _ACTIVE_CELL_VERDICTS:
        return out

    cid = str(cell.get("cell_id", "") or "").strip()
    uid = str(cell.get("effective_use_id") or cell.get("use_id") or "").strip()
    nc_by_use = getattr(context, "nc_run_ids_by_use", None)
    has_explicit_nc_attr = False
    if isinstance(nc_by_use, Mapping):
        has_explicit_nc_attr = True
        if uid and uid in nc_by_use:
            _extend_run_ids(out, seen, nc_by_use[uid])

    for attr in ("nc_runs_by_cell", "auxiliary_runs_by_cell"):
        by_cell = getattr(context, attr, None)
        if isinstance(by_cell, Mapping):
            if attr.startswith("nc_"):
                has_explicit_nc_attr = True
            if cid and cid in by_cell:
                _extend_run_ids(out, seen, by_cell[cid])

    for attr in ("nc_run_ids", "auxiliary_run_ids", "aux_run_ids"):
        val = getattr(context, attr, None)
        if val is not None:
            if attr == "nc_run_ids":
                has_explicit_nc_attr = True
            _extend_run_ids(out, seen, val)

    if not has_explicit_nc_attr and uid and "/" not in uid and "\\" not in uid and ".." not in uid:
        store_root = getattr(context, "store_root", None)
        record_id = getattr(context, "record_id", None)
        if store_root is not None and isinstance(record_id, str) and record_id:
            nc_json = Path(store_root) / "negative_controls" / record_id / f"{uid}.json"
            if nc_json.is_file():
                with contextlib.suppress(OSError, ValueError):
                    payload = json.loads(nc_json.read_text(encoding="utf-8"))
                    if isinstance(payload, Mapping):
                        _extend_run_ids(out, seen, payload.get("run_id"))
    return out


def _active_candidate_runs(cell: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return ``(usable_run_ids, hidden_candidate_run_ids)`` excluding superseded runs."""
    superseded = {str(r) for r in (cell.get("superseded_run_ids") or ()) if r}
    usable: list[str] = []
    seen_usable: set[str] = set()
    for rv in cell.get("run_verdicts") or ():
        if isinstance(rv, Mapping) and rv.get("run_id"):
            rid = str(rv["run_id"])
            if rid not in superseded and rid not in seen_usable:
                seen_usable.add(rid)
                usable.append(rid)

    hidden_candidates: list[str] = []
    seen_hidden: set[str] = set()
    for raw_rid in cell.get("evidence_run_ids") or ():
        if not raw_rid:
            continue
        rid = str(raw_rid)
        if rid in superseded or rid in seen_usable or rid in seen_hidden:
            continue
        seen_hidden.add(rid)
        hidden_candidates.append(rid)
    return usable, hidden_candidates


def apply_blast_radius_to_cell(
    cell: dict[str, Any],
    declaration: Mapping[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    context: GradeContext | None = None,
) -> list[str]:
    """Propagate active blast-radius anchors to *cell* in place; returns overlay strings (empty)."""
    _ = declaration
    verdict = str(cell.get("verdict", ""))
    if verdict in _SKIPPED_VERDICTS:
        return []

    cat = _resolve_catalog_dir(catalog_dir, context)
    validity_map = _resolve_validity_map(context)
    cat_exists = cat is not None and cat.exists()
    if not cat_exists and not validity_map:
        return []

    superseded = {str(r) for r in (cell.get("superseded_run_ids") or ()) if r}
    usable_rids, hidden_rids = _active_candidate_runs(cell)
    aux_rids = _auxiliary_candidate_runs(
        cell,
        context=context,
        verdict=verdict,
        superseded=superseded,
        already_seen=set(usable_rids) | set(hidden_rids),
    )
    all_rids = [*usable_rids, *hidden_rids, *aux_rids]
    if not all_rids:
        return []

    records_by_run = (
        _read_ledger_records_for_runs(cat, all_rids) if cat_exists and cat is not None else {}
    )

    matched_flags: list[str] = []
    saw_affected_hidden = False

    def _check_run(rid: str, *, allow_unverifiable: bool) -> None:
        nonlocal saw_affected_hidden
        recs = records_by_run.get(rid)
        if recs:
            for rec in _fold_active_anchors(recs):
                if rec.to_state == "unverifiable" and not allow_unverifiable:
                    continue
                if rec.to_state == "affected":
                    saw_affected_hidden = True
                flag = format_blast_radius_flag(rec)
                if flag not in matched_flags:
                    matched_flags.append(flag)
            return

        val = validity_map.get(rid)
        if val is None:
            return
        v_state = str(getattr(val, "state", "") or "")
        v_defect = getattr(val, "defect_id", None)
        if v_state == "affected" or (
            v_state == "unverifiable" and allow_unverifiable and v_defect is None
        ):
            if v_state == "affected":
                saw_affected_hidden = True
            flag = f"blast_radius:{v_state}"
            if flag not in matched_flags:
                matched_flags.append(flag)

    for rid in sorted(usable_rids):
        _check_run(rid, allow_unverifiable=True)
    for rid in sorted(aux_rids):
        _check_run(rid, allow_unverifiable=True)

    # Runs not in run_verdicts may have been hidden by resolve_validity (to_state == "affected"),
    # or passed directly in unit-test cell dicts that omit run_verdicts. Even when ordering
    # exclusions (e.g. ordering_other_version) also apply, an affected run must still surface.
    has_direct_verdict_without_rv = not usable_rids and verdict in _ACTIVE_CELL_VERDICTS
    for rid in sorted(hidden_rids):
        _check_run(rid, allow_unverifiable=has_direct_verdict_without_rv)

    if not matched_flags:
        return []

    flags = cell.setdefault("flags", [])
    if isinstance(flags, list):
        for flag in sorted(matched_flags):
            if flag not in flags:
                flags.append(flag)

    # Precedence (§3.11.2 / axes.py): fail stays fail; pass/contested/inconclusive and
    # blast-radius-hidden not_run become inconclusive.
    if verdict in ("pass", "contested", "inconclusive") or (
        verdict == "not_run" and saw_affected_hidden
    ):
        cell["verdict"] = "inconclusive"

    return []


def apply_blast_radius_overlays(
    cells: Sequence[dict[str, Any]],
    declaration: Mapping[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    context: GradeContext | None = None,
) -> None:
    """Apply blast-radius propagation across a sequence of evaluated parity cells."""
    for cell in cells:
        apply_blast_radius_to_cell(cell, declaration, catalog_dir=catalog_dir, context=context)


def make_blast_radius_overlay_hook(catalog_dir: Path | str | None = None) -> CellOverlayHook:
    """Return a ``grader.CellOverlayHook`` querying active anchors in *catalog_dir*."""
    resolved = Path(catalog_dir) if catalog_dir is not None else None

    def blast_radius_overlay_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
    ) -> list[str]:
        return apply_blast_radius_to_cell(cell, declaration, catalog_dir=resolved)

    return blast_radius_overlay_hook


def make_blast_radius_context_hook(catalog_dir: Path | str | None = None) -> ContextCellHook:
    """Return a ``grader.ContextCellHook`` querying active anchors in *catalog_dir* or *context*."""
    resolved = Path(catalog_dir) if catalog_dir is not None else None

    def blast_radius_context_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
        context: GradeContext,
    ) -> list[str]:
        return apply_blast_radius_to_cell(cell, declaration, catalog_dir=resolved, context=context)

    return blast_radius_context_hook


def install_blast_radius_overlay(
    catalog_dir: Path | str | None = None,
    *,
    as_context_hook: bool = False,
) -> CellOverlayHook | ContextCellHook:
    """Register the WP21b blast-radius hook with ``grader`` and return the registered hook."""
    from bathos.parity.grader import register_context_hook, register_overlay_hook

    if as_context_hook:
        ctx_hook = make_blast_radius_context_hook(catalog_dir)
        register_context_hook(ctx_hook)
        return ctx_hook
    ov_hook = make_blast_radius_overlay_hook(catalog_dir)
    register_overlay_hook(ov_hook)
    return ov_hook


def uninstall_blast_radius_overlay(hook: CellOverlayHook | ContextCellHook) -> bool:
    """Remove *hook* from ``grader._REGISTERED_OVERLAY_HOOKS`` / ``_REGISTERED_CONTEXT_HOOKS``."""
    import bathos.parity.grader as grader_mod

    removed = False
    kept_ov = [h for h in grader_mod._REGISTERED_OVERLAY_HOOKS if h is not hook]
    if len(kept_ov) != len(grader_mod._REGISTERED_OVERLAY_HOOKS):
        grader_mod._REGISTERED_OVERLAY_HOOKS[:] = kept_ov
        removed = True
    kept_ctx = [h for h in grader_mod._REGISTERED_CONTEXT_HOOKS if h is not hook]
    if len(kept_ctx) != len(grader_mod._REGISTERED_CONTEXT_HOOKS):
        grader_mod._REGISTERED_CONTEXT_HOOKS[:] = kept_ctx
        removed = True
    return removed
