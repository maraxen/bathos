"""Five badge axes, clause formation, and gate-status computation (WP05d).

Implements Spec 261123 §9.3.1, §9.3.2, §9.3.4 (merging/ordering), and §12.4.1.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from bathos.parity.grader_registry import (
    waiver_matches_cell,
    waiver_target_keys_for_declaration,
)
from bathos.parity.headline import (
    base_gaps,
    cells_not_run,
    coverage_unknown,
    inputs_not_run,
    own_counts,
    port_refusals,
    relaxed_gates,
)
from bathos.parity.schema import (
    ALL_G_CODES,
    APPLICABLE_G_CODES,
    DATA_TIER_RANK,
    PARITY_KIND_ORDER_INDEX,
    resolve_authoritative_reference,
)

RING0_ACTIVE_G_CODES: frozenset[str] = frozenset({"G01", "G02", "G04"})
#: Ring 1 active checks (WP05a complete: G03, G05, G06, G07, G16, G20; spec §12.4.2, 15 pending).
RING1_ACTIVE_G_CODES: frozenset[str] = RING0_ACTIVE_G_CODES | frozenset(
    {"G03", "G05", "G06", "G07", "G16", "G20"}
)
#: Backwards-compatible alias for callers that imported the Part-A constant.
RING1_PART_A_ACTIVE_G_CODES: frozenset[str] = RING1_ACTIVE_G_CODES
#: Ring 2 active checks across WP05e (G08, G09, G19) and WP44 (G21) on top of Ring 1 (13 active / 11 pending).
RING2_ACTIVE_G_CODES: frozenset[str] = RING1_ACTIVE_G_CODES | frozenset(
    {"G08", "G09", "G19", "G21"}
)
#: Ring 3 Wave 2 active checks (WP05c: G10, G11, G12, G23, G25) on top of Ring 2 (18 active / 6 pending).
RING3_WAVE2_ACTIVE_G_CODES: frozenset[str] = RING2_ACTIVE_G_CODES | frozenset(
    {"G10", "G11", "G12", "G23", "G25"}
)
#: Ring 3 Wave 3 WP45 active check (G22: pin set & staleness engine).
RING3_WP45_G_CODES: frozenset[str] = frozenset({"G22"})
#: Ring 3 Wave 3 active checks after WP45 alone (19 active / 5 pending).
RING3_WAVE3_WP45_ACTIVE_G_CODES: frozenset[str] = RING3_WAVE2_ACTIVE_G_CODES | RING3_WP45_G_CODES
#: Ring 3 Wave 3 WP05b active checks (G13, G14, G15, G24 applicable; G17, G18 informational) on top of Wave 2 (22 applicable + 2 informational = 24 active / 2 applicable pending: G22, G26).
RING3_WAVE3_WP05B_ACTIVE_G_CODES: frozenset[str] = RING3_WAVE2_ACTIVE_G_CODES | frozenset(
    {"G13", "G14", "G15", "G17", "G18", "G24"}
)
#: Ring 3 Wave 3 Batch 1 active checks (WP05b + WP45: 23 applicable + 2 informational = 25 active; only G26 pending).
RING3_WAVE3_BATCH1_ACTIVE_G_CODES: frozenset[str] = (
    RING3_WAVE3_WP05B_ACTIVE_G_CODES | RING3_WP45_G_CODES
)
#: Ring 3 Wave 3 WP55 active check (G26: amendments after results, M, routes V/P/R).
RING3_WP55_G_CODES: frozenset[str] = frozenset({"G26"})
#: Ring 3 Wave 3 Batch 2 active checks (all 24 applicable + 2 informational = 26 active; 0 pending).
RING3_WAVE3_BATCH2_ACTIVE_G_CODES: frozenset[str] = (
    RING3_WAVE3_BATCH1_ACTIVE_G_CODES | RING3_WP55_G_CODES
)
#: Shared active G-code set for parity grading and badge assurance checks.
ACTIVE_G_CODES: frozenset[str] = RING3_WAVE3_BATCH2_ACTIVE_G_CODES

_STAGE_ORDER = {"shadow": 0, "advisory": 1, "enforce": 2}
_RESULT_ORDER = {
    "NO RESULT": 0,
    "FAILS": 1,
    "CONTESTED": 2,
    "INCONCLUSIVE": 3,
    "PASSES EXCEPT DECLARED DEVIATIONS": 4,
    "VALID EXCEPT DECLARED DEVIATIONS": 4,
    "PASSES": 5,
    "VALID": 5,
}


def build_gate_records(
    *,
    active_g_codes: Iterable[str] = RING0_ACTIVE_G_CODES,
    gate_stages: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Return the 26 G-code gate status objects (stage or ``not_active``)."""
    active_set = set(active_g_codes)
    stages = dict(gate_stages or {})
    records: list[dict[str, str]] = []
    for code in ALL_G_CODES:
        if code in active_set:
            stage = stages.get(code, "shadow")
            if stage not in _STAGE_ORDER:
                stage = "shadow"
            records.append({"code": code, "stage": stage})
        else:
            records.append({"code": code, "stage": "not_active"})
    return records


def _result_sort_rank(result_val: str) -> int:
    if result_val.startswith("PASSES EXCEPT DECLARED DEVIATIONS"):
        return 4
    if result_val.startswith("VALID EXCEPT DECLARED DEVIATIONS"):
        return 4
    return _RESULT_ORDER.get(result_val, 99)


def _compute_result_axis(
    v_cells: list[dict[str, Any]],
    d_cells: list[dict[str, Any]],
    *,
    is_experimental_data: bool,
) -> dict[str, Any]:
    pass_word = "VALID" if is_experimental_data else "PASSES"
    if not v_cells:
        val = "NO RESULT"
    elif any(c["verdict"] == "fail" for c in v_cells):
        val = "FAILS"
    elif any(c["verdict"] == "contested" for c in v_cells):
        val = "CONTESTED"
    elif any(c["verdict"] == "inconclusive" for c in v_cells):
        val = "INCONCLUSIVE"
    elif d_cells:
        val = f"{pass_word} EXCEPT DECLARED DEVIATIONS ({len(d_cells)})"
    else:
        val = pass_word
    return {
        "value": val,
        "v_count": len(v_cells),
        "d_count": len(d_cells),
        "axis_basis_pending": [],
    }


def _axis_signature(clause: Mapping[str, Any]) -> tuple[Any, ...]:
    axes = clause["axes"]
    cov = axes["coverage"]
    assur = axes["assurance"]
    fresh = axes["freshness"]
    reg = axes["registration"]
    res_val = str(axes["result"]["value"])
    if res_val.startswith("PASSES EXCEPT DECLARED DEVIATIONS"):
        res_sig = "PASSES EXCEPT DECLARED DEVIATIONS"
    elif res_val.startswith("VALID EXCEPT DECLARED DEVIATIONS"):
        res_sig = "VALID EXCEPT DECLARED DEVIATIONS"
    else:
        res_sig = res_val
    return (
        clause.get("fallback_from"),
        clause.get("incompatibility_class"),
        res_sig,
        cov["value"],
        cov["knobs_uncovered"],
        assur["value"],
        assur["pending_count"],
        assur["lowest_stage"],
        fresh["value"],
        reg["value"],
    )


def compute_axes_and_clauses(
    *,
    declaration: Mapping[str, Any],
    cells: Sequence[Mapping[str, Any]],
    active_g_codes: Iterable[str] = RING0_ACTIVE_G_CODES,
    gate_stages: Mapping[str, str] | None = None,
    baseline_sha: str | None = None,
    graded_sha: str | None = None,
    has_registered_declaration: bool = False,
    knobs_uncovered: int | None = None,
    knobs_non_excluded: int | None = None,
    knobs_covered: int | None = None,
    knobs_excluded: int | None = None,
    knobs_extension: int | None = None,
    refused_waivers: Sequence[Mapping[str, Any]] = (),
    force_amended: bool = False,
    accounted_differences: bool = False,
    unaccounted_cell_ids: Iterable[str] | None = None,
    registered_exploratory_cell_ids: Iterable[str] | None = None,
    chained_base: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, Any]]:
    """Compute clauses with five axes, 26 gate records, and cell_counts per §9.3."""
    active_set = frozenset(active_g_codes)
    gate_records = build_gate_records(active_g_codes=active_set, gate_stages=gate_stages)
    pending_codes = [c for c in APPLICABLE_G_CODES if c not in active_set]
    active_applicable_stages = [
        rec["stage"]
        for rec in gate_records
        if rec["code"] in APPLICABLE_G_CODES and rec["stage"] != "not_active"
    ]

    parity_cfg = declaration.get("parity", {})
    badge_min_tier = str(parity_cfg.get("badge_min_tier", "production_shape"))
    auth_ref = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    is_experimental = auth_ref.get("kind") == "experimental_data"

    # Registration comparison (§9.3.2 step 5)
    mode_str = str(parity_cfg.get("mode", "confirmatory")).strip()
    unaccounted_diff = bool(
        force_amended
        or (
            baseline_sha and graded_sha and graded_sha != baseline_sha and not accounted_differences
        )
    )
    unacc_set = (
        frozenset(str(cid) for cid in unaccounted_cell_ids)
        if unaccounted_cell_ids is not None
        else None
    )
    reg_exp_set = (
        frozenset(str(cid) for cid in registered_exploratory_cell_ids)
        if registered_exploratory_cell_ids is not None
        else None
    )
    reg_pending = [c for c in ("G03", "G26") if c not in active_set]

    # Assurance axis (identical across clauses at std 1.0.0)
    if pending_codes:
        assur_axis: dict[str, Any] = {
            "value": "PROVISIONAL",
            "pending_count": len(pending_codes),
            "lowest_stage": None,
            "axis_basis_pending": list(pending_codes),
        }
    else:
        lowest = (
            min(active_applicable_stages, key=lambda s: _STAGE_ORDER[s])
            if active_applicable_stages
            else "shadow"
        )
        assur_axis = {
            "value": "gated",
            "pending_count": 0,
            "lowest_stage": lowest,
            "axis_basis_pending": [],
        }

    # Group counted cells by (effective_kind, fallback_from, incompatibility_class)
    # Include planned kinds even if 0 counted cells? Only declared counted cells form clauses,
    # and WP03a guarantees at least 1 required cell at or above badge_min_tier.
    grouped: dict[tuple[str, str | None, str | None], list[dict[str, Any]]] = {}
    all_counted: list[dict[str, Any]] = []
    for raw_cell in cells:
        cell = dict(raw_cell)
        if not cell_is_counted(
            cell,
            badge_min_tier=badge_min_tier,
            registered_exploratory=reg_exp_set,
            has_registered_declaration=has_registered_declaration,
        ):
            continue
        all_counted.append(cell)
        fallback_from = cell.get("fallback_from")
        incompat_cls_key = cell.get("incompatibility_class") if fallback_from is not None else None
        key = (
            str(cell["declared_kind"]),
            fallback_from,
            incompat_cls_key,
        )
        grouped.setdefault(key, []).append(cell)

    unmerged_clauses: list[dict[str, Any]] = []
    for (kind, fallback_from, incompat_cls), grp_cells in sorted(
        grouped.items(),
        key=lambda item: (
            PARITY_KIND_ORDER_INDEX.get(item[0][0], 99),
            item[0][1] or "",
            item[0][2] or "",
        ),
    ):
        r_cells = [
            c
            for c in grp_cells
            if c["verdict"] in ("pass", "fail", "not_run", "inconclusive", "contested")
        ]
        v_cells = [c for c in r_cells if c["verdict"] != "not_run"]
        d_cells = [c for c in grp_cells if c["verdict"] == "declared_deviation"]
        waived_cells = [c for c in grp_cells if c["verdict"] == "waived"]
        not_covered_cells = [c for c in grp_cells if c["verdict"] == "not_covered"]
        not_run_cnt = sum(1 for c in r_cells if c["verdict"] == "not_run")
        passing_cnt = sum(1 for c in r_cells if c["verdict"] == "pass")

        result_axis = _compute_result_axis(v_cells, d_cells, is_experimental_data=is_experimental)
        cov_full = (
            not_run_cnt == 0
            and len(not_covered_cells) == 0
            and knobs_uncovered is not None
            and knobs_uncovered == 0
        )
        cov_pending = [] if "G09" in active_set and knobs_uncovered is not None else ["G09"]
        coverage_axis = {
            "value": "full" if cov_full else "partial",
            "not_run": not_run_cnt,
            "not_covered": len(not_covered_cells),
            "knobs_uncovered": knobs_uncovered,
            "axis_basis_pending": cov_pending,
        }

        stale_cnt = sum(
            1
            for c in (r_cells + d_cells)
            if any(str(ov).startswith("stale") for ov in c.get("overlays", []))
        )
        fresh_axis = {
            "value": "stale" if stale_cnt > 0 else "current",
            "stale_count": stale_cnt,
            "axis_basis_pending": [] if "G22" in active_set else ["G22"],
        }

        if unacc_set is not None and mode_str != "exploratory":
            grp_cids = {str(c.get("cell_id", "")) for c in grp_cells}
            clause_unacc = bool(force_amended or (grp_cids & unacc_set))
        else:
            clause_unacc = unaccounted_diff
        clause_reg_val = (
            ("amended" if clause_unacc else "prospective")
            if has_registered_declaration
            else ("amended" if clause_unacc else "retrospective")
        )
        reg_axis = {
            "value": clause_reg_val,
            "has_registered_declaration": has_registered_declaration,
            "axis_basis_pending": list(reg_pending),
        }

        unmerged_clauses.append(
            {
                "kinds": [kind],
                "fallback_from": fallback_from,
                "incompatibility_class": incompat_cls,
                "passing": passing_cnt,
                "required": len(r_cells),
                "deviations": len(d_cells),
                "waived": len(waived_cells),
                "not_covered": len(not_covered_cells),
                "axes": {
                    "result": result_axis,
                    "coverage": coverage_axis,
                    "assurance": dict(assur_axis),
                    "freshness": fresh_axis,
                    "registration": reg_axis,
                },
            }
        )

    # Merge clauses with identical five axis values (except fallback clauses stay separate)
    merged: list[dict[str, Any]] = []
    by_sig: dict[tuple[Any, ...], dict[str, Any]] = {}
    for clause in unmerged_clauses:
        sig = _axis_signature(clause)
        if clause.get("fallback_from") is None and sig in by_sig:
            existing = by_sig[sig]
            for k in clause["kinds"]:
                if k not in existing["kinds"]:
                    existing["kinds"].append(k)
            existing["kinds"].sort(key=lambda k: PARITY_KIND_ORDER_INDEX.get(k, 99))
            existing["passing"] += clause["passing"]
            existing["required"] += clause["required"]
            existing["deviations"] += clause["deviations"]
            existing["waived"] += clause["waived"]
            existing["not_covered"] += clause["not_covered"]
            existing["axes"]["result"]["v_count"] += clause["axes"]["result"]["v_count"]
            existing["axes"]["result"]["d_count"] += clause["axes"]["result"]["d_count"]
            existing["axes"]["coverage"]["not_run"] += clause["axes"]["coverage"]["not_run"]
            existing["axes"]["coverage"]["not_covered"] += clause["axes"]["coverage"]["not_covered"]
            existing["axes"]["freshness"]["stale_count"] += clause["axes"]["freshness"][
                "stale_count"
            ]
        else:
            merged.append(clause)
            if clause.get("fallback_from") is None:
                by_sig[sig] = clause

    for cl in merged:
        res_ax = cl["axes"]["result"]
        r_val = str(res_ax["value"])
        if r_val.startswith("PASSES EXCEPT DECLARED DEVIATIONS"):
            res_ax["value"] = f"PASSES EXCEPT DECLARED DEVIATIONS ({int(res_ax['d_count'])})"
        elif r_val.startswith("VALID EXCEPT DECLARED DEVIATIONS"):
            res_ax["value"] = f"VALID EXCEPT DECLARED DEVIATIONS ({int(res_ax['d_count'])})"

    if chained_base:
        _apply_chained_floor_to_clauses(merged, chained_base)

    merged.sort(
        key=lambda cl: (
            _result_sort_rank(cl["axes"]["result"]["value"]),
            min(PARITY_KIND_ORDER_INDEX.get(k, 99) for k in cl["kinds"]),
            cl.get("fallback_from") or "",
        )
    )
    for idx, cl in enumerate(merged):
        cl["clause_id"] = f"clause_{idx}"

    # Overall cell_counts across all counted cells
    by_kind: dict[str, dict[str, int]] = {}
    for c in all_counted:
        k = str(c["declared_kind"])
        bucket = by_kind.setdefault(
            k,
            {
                "required": 0,
                "passing": 0,
                "not_run": 0,
                "not_covered": 0,
                "waived": 0,
                "declared_deviations": 0,
            },
        )
        v = c["verdict"]
        if v in ("pass", "fail", "not_run", "inconclusive", "contested"):
            bucket["required"] += 1
        if v == "pass":
            bucket["passing"] += 1
        elif v == "not_run":
            bucket["not_run"] += 1
        elif v == "not_covered":
            bucket["not_covered"] += 1
        elif v == "waived":
            bucket["waived"] += 1
        elif v == "declared_deviation":
            bucket["declared_deviations"] += 1

    r_all = [
        c
        for c in all_counted
        if c["verdict"] in ("pass", "fail", "not_run", "inconclusive", "contested")
    ]
    instrumentation = str(parity_cfg.get("instrumentation", "instrumented"))
    waived_counted_cells = [c for c in all_counted if c["verdict"] == "waived"]
    waived_cell_ids = {str(c["cell_id"]) for c in waived_counted_cells}

    raw_waivers = declaration.get("waiver", [])
    waiver_list = raw_waivers if isinstance(raw_waivers, list) else []
    unmatched_declared_waivers: list[Mapping[str, Any]] = []
    explicit_waiver_knob_keys: set[str] = set()
    for c in waived_counted_cells:
        ks = c.get("knob_setting")
        if isinstance(ks, Mapping):
            explicit_waiver_knob_keys.update(str(k) for k in ks if str(k).strip())

    for w in waiver_list:
        if not isinstance(w, Mapping):
            continue
        if str(w.get("reason_code", "")) == "not_exposed" and instrumentation != "black_box":
            continue
        if any(
            waiver_matches_cell(w, c, instrumentation=instrumentation) for c in waived_counted_cells
        ):
            continue
        unmatched_declared_waivers.append(w)
        explicit_waiver_knob_keys.update(
            waiver_target_keys_for_declaration(
                w,
                counted_cells=all_counted,
                instrumentation=instrumentation,
            )
        )

    deduped_refused_refs: set[str] = set()
    for rw in refused_waivers:
        if not isinstance(rw, Mapping):
            continue
        ref = str(rw.get("ref", "")).strip()
        if not ref or ref in deduped_refused_refs:
            continue
        rw_keys = {ref, *(str(t) for t in rw.get("targets", ()) if str(t).strip())}
        sel = str(rw.get("cell_selector", "")).strip()
        if sel:
            rw_keys.add(sel)
        if rw_keys & explicit_waiver_knob_keys:
            continue
        deduped_refused_refs.add(ref)

    waived_total = (
        len(waived_cell_ids) + len(unmatched_declared_waivers) + len(deduped_refused_refs)
    )
    decl_dev_cnt = sum(1 for c in all_counted if c["verdict"] == "declared_deviation")
    cell_counts: dict[str, Any] = {
        "required": len(r_all),
        "passing": sum(1 for c in r_all if c["verdict"] == "pass"),
        "by_kind": by_kind,
        "not_covered": sum(1 for c in all_counted if c["verdict"] == "not_covered"),
        "waived": waived_total,
        "not_run": sum(1 for c in r_all if c["verdict"] == "not_run"),
        "declared_deviations": decl_dev_cnt,
        "registry_knobs_non_excluded": knobs_non_excluded,
        "registry_knobs_covered": knobs_covered,
        "unplanned_knobs": knobs_uncovered,
    }
    if knobs_excluded is not None:
        cell_counts["registry_knobs_excluded"] = knobs_excluded
    if knobs_extension is not None:
        cell_counts["registry_knobs_extension"] = knobs_extension
    tolerated_failing_keys: set[Any] = set()
    tolerated_total_keys: set[Any] = set()
    for c in all_counted:
        if c.get("verdict") != "pass" or c.get("declared_kind") != "behavioural":
            continue
        mv_raw = c.get("metric_values")
        mv = mv_raw if isinstance(mv_raw, Mapping) else {}
        thr_raw = mv.get("threshold")
        if isinstance(thr_raw, Mapping):
            thr_raw = thr_raw.get("value")
        if not (
            isinstance(thr_raw, (int, float))
            and not isinstance(thr_raw, bool)
            and float(thr_raw) < 1.0
        ):
            continue
        pir = c.get("per_input_results")
        if isinstance(pir, Mapping) and pir:
            for inp_sha, info in pir.items():
                inp_key: Any = ("inp_sha", str(inp_sha))
                tolerated_total_keys.add(inp_key)
                if isinstance(info, Mapping) and info.get("agreed") is False:
                    tolerated_failing_keys.add(inp_key)
    cell_counts["tolerated_failing"] = len(tolerated_failing_keys)
    cell_counts["tolerated_total"] = len(tolerated_total_keys)

    if decl_dev_cnt > 0 and any(
        c.get("deviation_category") in ("defect", "policy", "mixed")
        for c in all_counted
        if c.get("verdict") == "declared_deviation"
    ):
        deviations_by_category: dict[str, int] = {"defect": 0, "policy": 0}
        mixed_cnt = 0
        total_input_keys: set[Any] = set()
        affected_input_keys: set[Any] = set()
        for c in all_counted:
            v = c.get("verdict")
            if v == "declared_deviation":
                cat = str(c.get("deviation_category") or "").strip().lower()
                if cat == "mixed":
                    mixed_cnt += 1
                elif cat in deviations_by_category:
                    deviations_by_category[cat] += 1
            pir = c.get("per_input_results")
            if isinstance(pir, Mapping) and pir:
                for inp_sha, info in pir.items():
                    inp_key = ("inp_sha", str(inp_sha))
                    total_input_keys.add(inp_key)
                    if (
                        v == "declared_deviation"
                        and isinstance(info, Mapping)
                        and not info.get("agreed")
                    ):
                        affected_input_keys.add(inp_key)
            else:
                explicit_tot = c.get("inputs_total")
                explicit_aff = c.get("inputs_affected")
                if (
                    isinstance(explicit_tot, int)
                    and not isinstance(explicit_tot, bool)
                    and explicit_tot > 0
                ):
                    for idx_inp in range(explicit_tot):
                        total_input_keys.add(("cell_inp", str(c["cell_id"]), idx_inp))
                    if v == "declared_deviation":
                        aff_n = (
                            explicit_aff
                            if isinstance(explicit_aff, int)
                            and not isinstance(explicit_aff, bool)
                            and explicit_aff >= 0
                            else explicit_tot
                        )
                        for idx_inp in range(min(aff_n, explicit_tot)):
                            affected_input_keys.add(("cell_inp", str(c["cell_id"]), idx_inp))
                elif v in ("pass", "fail", "inconclusive", "contested", "declared_deviation"):
                    ours_inps = (
                        c.get("input_sha256", {}).get("ours", [])
                        if isinstance(c.get("input_sha256"), Mapping)
                        else []
                    )
                    if len(ours_inps) == 1:
                        inp_key = ("inp_sha", str(ours_inps[0]))
                    elif ours_inps:
                        inp_key = ("ours_inp", tuple(str(x) for x in ours_inps))
                    else:
                        inp_key = ("cell", str(c["cell_id"]))
                    total_input_keys.add(inp_key)
                    if v == "declared_deviation":
                        affected_input_keys.add(inp_key)
        if mixed_cnt > 0:
            deviations_by_category["mixed"] = mixed_cnt
        cell_counts["deviations_by_category"] = deviations_by_category
        cell_counts["deviation_inputs_affected"] = len(affected_input_keys)
        cell_counts["deviation_inputs_total"] = len(total_input_keys)

    known_defect_cnt = sum(
        1
        for c in all_counted
        if c.get("verdict") == "declared_deviation" and isinstance(c.get("known_from"), Mapping)
    )
    if known_defect_cnt > 0:
        cell_counts["known_defect_deviations"] = known_defect_cnt

    counted_sup_ids = sorted(
        {
            str(rid)
            for c in all_counted
            for rid in (c.get("superseded_run_ids") or ())
            if str(rid).strip()
        }
    )
    if counted_sup_ids:
        cell_counts["superseded_runs"] = len(counted_sup_ids)

    return merged, gate_records, cell_counts


def dual_display_is_superseded_not_rerun(
    dual: Mapping[str, Any] | None,
) -> bool:
    """Return True when dual display has only un-run NO RESULT clauses and baseline runs were superseded."""
    if not isinstance(dual, Mapping):
        return False
    clauses = dual.get("clauses")
    if not isinstance(clauses, Sequence) or isinstance(clauses, (str, bytes)) or not clauses:
        return False
    dual_counts = dual.get("cell_counts")
    dual_sup = (
        int(dual_counts.get("superseded_runs") or 0) if isinstance(dual_counts, Mapping) else 0
    )
    has_superseded = bool(dual.get("runs_superseded")) or dual_sup > 0
    if not has_superseded:
        return False
    for cl in clauses:
        if not isinstance(cl, Mapping):
            return False
        axes = cl.get("axes")
        if not isinstance(axes, Mapping):
            return False
        res = axes.get("result")
        cov = axes.get("coverage")
        if not isinstance(res, Mapping) or not isinstance(cov, Mapping):
            return False
        req = int(cl.get("required") or 0)
        passing = int(cl.get("passing") or 0)
        not_run = int(cov.get("not_run") or 0)
        if str(res.get("value", "")) != "NO RESULT" or passing != 0 or req <= 0 or not_run != req:
            return False
    return True


_REG_ORDER = {"amended": 0, "retrospective": 1, "prospective": 2}


def extract_chained_base_axes(base_result: Mapping[str, Any]) -> dict[str, Any]:
    """Compute the weakest effective axis values across a base result's leading clauses (§9.3.2)."""
    clauses = [c for c in base_result.get("clauses", []) if isinstance(c, Mapping)]
    if not clauses:
        return {"status": "unresolved"}
    weakest_res = min(
        (str(c["axes"]["result"]["value"]) for c in clauses),
        key=_result_sort_rank,
    )
    weakest_cov = (
        "partial"
        if any(c["axes"]["coverage"].get("value") == "partial" for c in clauses)
        else "full"
    )
    is_prov = any(c["axes"]["assurance"].get("value") == "PROVISIONAL" for c in clauses)
    if is_prov:
        pend = max(int(c["axes"]["assurance"].get("pending_count") or 0) for c in clauses)
        weakest_assur: dict[str, Any] = {
            "value": "PROVISIONAL",
            "pending_count": pend,
            "lowest_stage": None,
        }
    else:
        stages = [str(c["axes"]["assurance"].get("lowest_stage") or "shadow") for c in clauses]
        weakest_assur = {
            "value": "gated",
            "pending_count": 0,
            "lowest_stage": min(stages, key=lambda s: _STAGE_ORDER.get(s, 0)),
        }
    weakest_fresh = (
        "stale"
        if any(c["axes"]["freshness"].get("value") == "stale" for c in clauses)
        else "current"
    )
    weakest_reg = min(
        (str(c["axes"]["registration"].get("value", "prospective")) for c in clauses),
        key=lambda v: _REG_ORDER.get(v, 99),
    )
    reading_mods: list[str] = []
    if weakest_cov == "partial":
        reading_mods.append("partial")
    if weakest_fresh == "stale":
        reading_mods.append("stale")
    if weakest_reg != "prospective":
        reading_mods.append(weakest_reg)
    base_head = (
        f"PROVISIONAL {weakest_res}"
        if weakest_assur.get("value") == "PROVISIONAL"
        else str(weakest_res)
    )
    base_reading = f"{base_head} ({', '.join(reading_mods)})" if reading_mods else base_head
    return {
        "status": "ok",
        "record_id": base_result.get("record_id"),
        "record_sha256": base_result.get("record_sha256"),
        "base_reading": base_reading,
        "result": weakest_res,
        "coverage": weakest_cov,
        "assurance": weakest_assur,
        "freshness": weakest_fresh,
        "registration": weakest_reg,
        **_missing_from_base(base_result),
    }


def _missing_from_base(base_result: Mapping[str, Any]) -> dict[str, Any]:
    """What a headline over this base must name, for it and every link below it.

    ``not_run`` is always present: a chained base without it was graded before 0.24.1.
    """
    refused, one_side, both = port_refusals(base_result)
    weak = relaxed_gates(own_counts(base_result), base_result)
    not_run = cells_not_run(base_result)
    own = {"not_run": not_run, "inputs_not_run": inputs_not_run(base_result)}
    if coverage_unknown(base_result):
        own["unknown"] = True
    gaps = [{"record_id": base_result.get("record_id"), **{k: v for k, v in own.items() if v}}]
    gaps = [g for g in gaps if len(g) > 1] + [dict(g) for g in base_gaps(base_result)]
    counts = {
        "gaps": gaps,
        "port_refusals": refused,
        "one_side_refusals": one_side,
        "both_refusals": both,
        "relaxed_gates": weak,
    }
    return {"not_run": not_run, **{k: v for k, v in counts.items() if v}}


def cell_is_counted(
    cell: Mapping[str, Any],
    *,
    badge_min_tier: str,
    registered_exploratory: frozenset[str] | None,
    has_registered_declaration: bool,
) -> bool:
    """Whether the clauses count *cell*: its tier reaches the badge's, and it was not registered
    as exploratory."""
    if DATA_TIER_RANK.get(str(cell.get("data_tier", "toy")), 0) < DATA_TIER_RANK.get(
        badge_min_tier, 2
    ):
        return False
    flagged = (
        str(cell.get("cell_id", "")) in registered_exploratory
        if registered_exploratory is not None
        else bool(cell.get("exploratory", False))
    )
    return not (flagged and has_registered_declaration)


def _apply_chained_floor_to_clauses(
    clauses: list[dict[str, Any]],
    base: Mapping[str, Any],
) -> None:
    """Apply the 5-axis chained-record floor in place (§9.3.2)."""
    if base.get("status") != "ok":
        return
    base_res = str(base.get("result", ""))
    base_res_rank = _result_sort_rank(base_res)
    base_cov = str(base.get("coverage", "full"))
    raw_assur = base.get("assurance")
    base_assur: Mapping[str, Any] = raw_assur if isinstance(raw_assur, Mapping) else {}
    base_fresh = str(base.get("freshness", "current"))
    base_reg = str(base.get("registration", "prospective"))

    for cl in clauses:
        axes = cl["axes"]
        own_res = str(axes["result"]["value"])
        if base_res_rank < 4 and base_res_rank < _result_sort_rank(own_res):
            axes["result"]["value"] = base_res
            axes["result"]["floored_by_base"] = True

        if base_cov == "partial":
            axes["coverage"]["value"] = "partial"
            axes["coverage"]["base_partial"] = True

        own_assur = axes["assurance"]
        if base_assur.get("value") == "PROVISIONAL":
            own_assur["value"] = "PROVISIONAL"
            own_assur["base_pending_count"] = int(base_assur.get("pending_count") or 0)
            own_assur["lowest_stage"] = None
        elif own_assur.get("value") == "gated" and base_assur.get("value") == "gated":
            b_stage = str(base_assur.get("lowest_stage") or "shadow")
            o_stage = str(own_assur.get("lowest_stage") or "shadow")
            if _STAGE_ORDER.get(b_stage, 0) < _STAGE_ORDER.get(o_stage, 0):
                own_assur["lowest_stage"] = b_stage

        if base_fresh == "stale":
            axes["freshness"]["value"] = "stale"
            axes["freshness"]["base_stale"] = True

        own_reg = str(axes["registration"]["value"])
        if _REG_ORDER.get(base_reg, 99) < _REG_ORDER.get(own_reg, 99):
            axes["registration"]["value"] = base_reg
            axes["registration"]["from_base"] = True
