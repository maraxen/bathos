"""Parity report diff (`bth parity report diff a.json b.json`) (WP30b).

Implements Spec 261123 §9.1 and §12.2 WP30b:
Reports added and removed cells, verdict changes, overlay changes, kind changes,
metric deltas, clause axis changes, and shared-stage changes as deterministic JSON.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.badge import display_badge
from bathos.parity.base_gaps import shown_with_base_gaps
from bathos.parity.headline import headline_qualifier, qualify, record_headline

REPORT_DIFF_SCHEMA_VERSION = "parity_report_diff.v1"
_AXES = ("result", "coverage", "assurance", "freshness", "registration")


class ParityReportDiffError(ValueError):
    """Raised when ``bth parity report diff`` receives missing or invalid report inputs."""


def _is_real_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _metric_values_equal(a: Any, b: Any) -> bool:
    if _is_real_number(a) and _is_real_number(b):
        fa = float(a)
        fb = float(b)
        if math.isnan(fa) and math.isnan(fb):
            return True
        return fa == fb and type(a) is type(b) if isinstance(a, bool) or isinstance(b, bool) else fa == fb
    return a == b


def _load_report_json(path: Path | str, *, label: str) -> Mapping[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ParityReportDiffError(f"Report {label} file not found: {p}")
    try:
        raw = p.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityReportDiffError(f"Failed to read report {label} JSON at {p}: {exc}") from exc
    if not isinstance(obj, Mapping):
        raise ParityReportDiffError(f"Report {label} at {p} must be a JSON object")
    return obj


def _validate_report_for_diff(report: Mapping[str, Any], *, label: str) -> dict[str, Mapping[str, Any]]:
    if not isinstance(report, Mapping):
        raise ParityReportDiffError(f"Report {label} must be a mapping")
    sv = report.get("schema_version")
    if sv != "parity_report.v1":
        raise ParityReportDiffError(
            f"Report {label} must have schema_version='parity_report.v1', got {sv!r}"
        )
    cells = report.get("cells")
    if not isinstance(cells, list):
        raise ParityReportDiffError(f"Report {label} is missing 'cells' list")
    by_id: dict[str, Mapping[str, Any]] = {}
    for idx, cell in enumerate(cells):
        if not isinstance(cell, Mapping):
            raise ParityReportDiffError(f"Report {label} cells[{idx}] must be an object")
        cid = cell.get("cell_id")
        if not isinstance(cid, str) or not cid.strip():
            raise ParityReportDiffError(f"Report {label} cells[{idx}] missing non-empty cell_id")
        if cid in by_id:
            raise ParityReportDiffError(f"Report {label} has duplicate cell_id {cid!r}")
        by_id[cid] = cell
    return by_id


def _report_meta(report: Mapping[str, Any]) -> dict[str, Any]:
    badge = report.get("badge")
    badge_summary: dict[str, Any] | None = None
    if isinstance(badge, Mapping):
        shown_t0, shown_t1 = display_badge(report)
        badge_summary = {
            "t0": shown_t0,
            "t1": shown_t1,
            "t1_sha256": badge.get("t1_sha256"),
            "t2_sha256": badge.get("t2_sha256"),
        }
    view = shown_with_base_gaps(report)
    headline = {"headline": record_headline(view)} if headline_qualifier(view) else {}
    return {
        **headline,
        "record_id": report.get("record_id"),
        "record_sha256": report.get("record_sha256"),
        "result_sha256": report.get("result_sha256"),
        "bundle_sha256": report.get("bundle_sha256"),
        "standard_version": report.get("standard_version"),
        "evidence_level": report.get("evidence_level"),
        "badge": badge_summary,
    }


def _cell_snapshot(cell: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "cell_id": str(cell.get("cell_id", "")),
        "component_id": cell.get("component_id"),
        "use_id": cell.get("use_id"),
        "data_tier": cell.get("data_tier"),
        "pairing": cell.get("pairing"),
        "verdict": cell.get("verdict"),
        "declared_kind": cell.get("declared_kind"),
        "achieved_kinds": list(cell.get("achieved_kinds") or ()),
        "overlays": sorted({str(x) for x in (cell.get("overlays") or ())}),
        "flags": sorted({str(x) for x in (cell.get("flags") or ())}),
        "metric_values": dict(cell.get("metric_values") or {}),
    }


def _diff_metric_values(
    mv_a: Mapping[str, Any] | Any,
    mv_b: Mapping[str, Any] | Any,
) -> dict[str, dict[str, Any]]:
    map_a = dict(mv_a) if isinstance(mv_a, Mapping) else {}
    map_b = dict(mv_b) if isinstance(mv_b, Mapping) else {}
    deltas: dict[str, dict[str, Any]] = {}
    for key in sorted(set(map_a) | set(map_b)):
        in_a = key in map_a
        in_b = key in map_b
        va = map_a.get(key)
        vb = map_b.get(key)
        if in_a and in_b and _metric_values_equal(va, vb):
            continue
        delta_val: float | None = None
        if (
            in_a
            and in_b
            and isinstance(va, (int, float))
            and not isinstance(va, bool)
            and isinstance(vb, (int, float))
            and not isinstance(vb, bool)
        ):
            diff_num = float(vb) - float(va)
            if math.isfinite(diff_num):
                delta_val = diff_num
        deltas[str(key)] = {
            "from": va if in_a else None,
            "to": vb if in_b else None,
            "delta": delta_val,
        }
    return deltas


def _clause_base_key(clause: Mapping[str, Any], idx: int) -> str:
    """Build a semantic clause key independent of positional ``clause_id`` sorting."""
    parts: list[str] = []
    raw_kinds = clause.get("kinds")
    if isinstance(raw_kinds, Sequence) and not isinstance(raw_kinds, (str, bytes)):
        kinds_norm = sorted({str(k).strip() for k in raw_kinds if str(k).strip()})
        if kinds_norm:
            parts.append("+".join(kinds_norm))
    fb = clause.get("fallback_from")
    if isinstance(fb, str) and fb.strip():
        parts.append(f"fallback_from={fb.strip()}")
    ic = clause.get("incompatibility_class")
    if isinstance(ic, str) and ic.strip():
        parts.append(f"incompat={ic.strip()}")
    raw_uses = clause.get("use_ids")
    if isinstance(raw_uses, Sequence) and not isinstance(raw_uses, (str, bytes)):
        uses_norm = sorted({str(u).strip() for u in raw_uses if str(u).strip()})
        if uses_norm:
            parts.append(f"uses={','.join(uses_norm)}")
    if parts:
        return "|".join(parts)
    cid = clause.get("clause_id")
    if isinstance(cid, str) and cid.strip():
        return cid.strip()
    return f"clause[{idx}]"


def _index_clauses(clauses: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Index clauses by semantic key, disambiguating duplicate keys deterministically."""
    pairs: list[tuple[str, Mapping[str, Any]]] = []
    counts: dict[str, int] = {}
    for idx, c in enumerate(clauses):
        if not isinstance(c, Mapping):
            continue
        base = _clause_base_key(c, idx)
        counts[base] = counts.get(base, 0) + 1
        pairs.append((base, c))

    seen: dict[str, int] = {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for base, c in pairs:
        if counts[base] == 1:
            indexed[base] = c
        else:
            occ = seen.get(base, 0)
            seen[base] = occ + 1
            indexed[f"{base}#{occ}"] = c
    return indexed


def _diff_clauses(
    clauses_a: Sequence[Mapping[str, Any]],
    clauses_b: Sequence[Mapping[str, Any]],
    *,
    missing: tuple[str, str] = ("", ""),
) -> list[dict[str, Any]]:
    map_a = _index_clauses(clauses_a)
    map_b = _index_clauses(clauses_b)
    changes: list[dict[str, Any]] = []
    for key in sorted(set(map_a) | set(map_b)):
        ca = map_a.get(key)
        cb = map_b.get(key)
        if ca is None or cb is None:
            changes.append(
                {
                    "clause_id": key,
                    "status": "added" if ca is None else "removed",
                    "from": dict(ca) if ca is not None else None,
                    "to": dict(cb) if cb is not None else None,
                }
            )
            continue
        raw_axes_a = ca.get("axes")
        raw_axes_b = cb.get("axes")
        axes_a: Mapping[str, Any] = raw_axes_a if isinstance(raw_axes_a, Mapping) else {}
        axes_b: Mapping[str, Any] = raw_axes_b if isinstance(raw_axes_b, Mapping) else {}
        axis_diffs: dict[str, dict[str, Any]] = {}
        for axis in _AXES:
            ax_a = axes_a.get(axis)
            ax_b = axes_b.get(axis)
            va = ax_a.get("value") if isinstance(ax_a, Mapping) else None
            vb = ax_b.get("value") if isinstance(ax_b, Mapping) else None
            if va != vb:
                if axis == "result":
                    # Quoted values: a pass says what is missing from its report.
                    va, vb = (
                        v if v is None else qualify(v, q)
                        for v, q in zip((va, vb), missing, strict=True)
                    )
                axis_diffs[axis] = {"from": va, "to": vb}
        counts_changed = (ca.get("passing"), ca.get("required")) != (cb.get("passing"), cb.get("required"))
        if axis_diffs or counts_changed:
            entry: dict[str, Any] = {"clause_id": key, "status": "changed", "axes": axis_diffs}
            if counts_changed:
                entry["counts"] = {
                    "from": {"passing": ca.get("passing"), "required": ca.get("required")},
                    "to": {"passing": cb.get("passing"), "required": cb.get("required")},
                }
            changes.append(entry)
    return changes


def _diff_shared_stages(report_a: Mapping[str, Any], report_b: Mapping[str, Any]) -> dict[str, Any] | None:
    ss_a = report_a.get("shared_stages")
    ss_b = report_b.get("shared_stages")
    if ss_a == ss_b:
        return None
    stages_a = (
        {
            str(s.get("id")): s
            for s in (ss_a.get("stages") or ())
            if isinstance(s, Mapping) and s.get("id")
        }
        if isinstance(ss_a, Mapping)
        else {}
    )
    stages_b = (
        {
            str(s.get("id")): s
            for s in (ss_b.get("stages") or ())
            if isinstance(s, Mapping) and s.get("id")
        }
        if isinstance(ss_b, Mapping)
        else {}
    )
    added = [dict(stages_b[sid]) for sid in sorted(set(stages_b) - set(stages_a))]
    removed = [dict(stages_a[sid]) for sid in sorted(set(stages_a) - set(stages_b))]
    changed: list[dict[str, Any]] = []
    for sid in sorted(set(stages_a) & set(stages_b)):
        if stages_a[sid] != stages_b[sid]:
            changed.append({"id": sid, "from": dict(stages_a[sid]), "to": dict(stages_b[sid])})
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "from_count": len(stages_a),
        "to_count": len(stages_b),
    }


def diff_parity_reports(report_a: Mapping[str, Any], report_b: Mapping[str, Any]) -> dict[str, Any]:
    """Compute a deterministic structured diff between two ``parity_report.v1`` objects."""
    cells_a = _validate_report_for_diff(report_a, label="a")
    cells_b = _validate_report_for_diff(report_b, label="b")

    ids_a = set(cells_a)
    ids_b = set(cells_b)

    added_cells = [_cell_snapshot(cells_b[cid]) for cid in sorted(ids_b - ids_a)]
    removed_cells = [_cell_snapshot(cells_a[cid]) for cid in sorted(ids_a - ids_b)]

    verdict_changes: list[dict[str, Any]] = []
    overlay_changes: list[dict[str, Any]] = []
    kind_changes: list[dict[str, Any]] = []
    metric_deltas: list[dict[str, Any]] = []
    flag_changes: list[dict[str, Any]] = []

    for cid in sorted(ids_a & ids_b):
        ca = cells_a[cid]
        cb = cells_b[cid]
        comp_id = cb.get("component_id") if cb.get("component_id") is not None else ca.get("component_id")
        use_id = cb.get("use_id") if cb.get("use_id") is not None else ca.get("use_id")

        va = ca.get("verdict")
        vb = cb.get("verdict")
        if va != vb:
            verdict_changes.append(
                {
                    "cell_id": cid,
                    "component_id": comp_id,
                    "use_id": use_id,
                    "from": va,
                    "to": vb,
                }
            )

        oa = sorted({str(x) for x in (ca.get("overlays") or ())})
        ob = sorted({str(x) for x in (cb.get("overlays") or ())})
        if oa != ob:
            overlay_changes.append(
                {
                    "cell_id": cid,
                    "component_id": comp_id,
                    "use_id": use_id,
                    "from": oa,
                    "to": ob,
                    "added": sorted(set(ob) - set(oa)),
                    "removed": sorted(set(oa) - set(ob)),
                }
            )

        dka = ca.get("declared_kind")
        dkb = cb.get("declared_kind")
        aka = list(ca.get("achieved_kinds") or ())
        akb = list(cb.get("achieved_kinds") or ())
        fba = ca.get("fallback_from")
        fbb = cb.get("fallback_from")
        ica = ca.get("incompatibility_class")
        icb = cb.get("incompatibility_class")
        if dka != dkb or aka != akb or fba != fbb or ica != icb:
            kind_changes.append(
                {
                    "cell_id": cid,
                    "component_id": comp_id,
                    "use_id": use_id,
                    "declared_kind": {"from": dka, "to": dkb},
                    "achieved_kinds": {"from": aka, "to": akb},
                    "declared_kind_changed": dka != dkb,
                    "achieved_kinds_changed": aka != akb,
                    "fallback_from": {"from": fba, "to": fbb},
                    "incompatibility_class": {"from": ica, "to": icb},
                }
            )

        md = _diff_metric_values(ca.get("metric_values"), cb.get("metric_values"))
        if md:
            metric_deltas.append(
                {
                    "cell_id": cid,
                    "component_id": comp_id,
                    "use_id": use_id,
                    "metrics": md,
                }
            )

        fa = sorted({str(x) for x in (ca.get("flags") or ())})
        fb = sorted({str(x) for x in (cb.get("flags") or ())})
        if fa != fb:
            flag_changes.append(
                {
                    "cell_id": cid,
                    "component_id": comp_id,
                    "use_id": use_id,
                    "from": fa,
                    "to": fb,
                    "added": sorted(set(fb) - set(fa)),
                    "removed": sorted(set(fa) - set(fb)),
                }
            )

    clause_axis_changes = _diff_clauses(
        report_a.get("clauses") or (),
        report_b.get("clauses") or (),
        missing=(
            headline_qualifier(shown_with_base_gaps(report_a)),
            headline_qualifier(shown_with_base_gaps(report_b)),
        ),
    )
    shared_stages_changes = _diff_shared_stages(report_a, report_b)

    has_changes = bool(
        added_cells
        or removed_cells
        or verdict_changes
        or overlay_changes
        or kind_changes
        or metric_deltas
        or flag_changes
        or clause_axis_changes
        or shared_stages_changes is not None
    )

    return {
        "schema_version": REPORT_DIFF_SCHEMA_VERSION,
        "a": _report_meta(report_a),
        "b": _report_meta(report_b),
        "added_cells": added_cells,
        "removed_cells": removed_cells,
        "verdict_changes": verdict_changes,
        "overlay_changes": overlay_changes,
        "kind_changes": kind_changes,
        "metric_deltas": metric_deltas,
        "flag_changes": flag_changes,
        "clause_axis_changes": clause_axis_changes,
        "shared_stages_changes": shared_stages_changes,
        "summary": {
            "added_cells": len(added_cells),
            "removed_cells": len(removed_cells),
            "verdict_changes": len(verdict_changes),
            "overlay_changes": len(overlay_changes),
            "kind_changes": len(kind_changes),
            "metric_deltas": len(metric_deltas),
            "flag_changes": len(flag_changes),
            "clause_axis_changes": len(clause_axis_changes),
            "shared_stages_changed": shared_stages_changes is not None,
            "has_changes": has_changes,
        },
    }


def diff_parity_report_files(path_a: Path | str, path_b: Path | str) -> dict[str, Any]:
    """Load two ``parity_report.v1`` JSON files and return :func:`diff_parity_reports`."""
    rep_a = _load_report_json(path_a, label="a")
    rep_b = _load_report_json(path_b, label="b")
    return diff_parity_reports(rep_a, rep_b)


__all__ = [
    "REPORT_DIFF_SCHEMA_VERSION",
    "ParityReportDiffError",
    "diff_parity_report_files",
    "diff_parity_reports",
]
