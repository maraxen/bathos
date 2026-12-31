"""Amendments after results, M, routes V/P/R, and G26 evaluation (WP55).

Implements Spec 261123 §3.17.3–§3.17.7, §9.3.1–§9.3.2 (registration & M scope),
and §12.2 WP55.

Vocabulary reconciliation with Lakens (2024, Collabra: Psychology,
doi:10.1525/collabra.117094; spec §3.17.7, §2.5 — no rule changes):
- Preregistration -> ``registered_declaration`` (§3.17.3)
- Unregistered / post-hoc analysis -> ``retrospective`` (no registered declaration)
- Transparent deviation disclosure & justification -> judged criteria, amendment set M,
  post-results ``amend`` judgement (``rationale``, ``why_original_wrong``, ``alternatives``,
  ``evidence[]``), and dual-display segments (``as registered:`` / ``as first declared:``)
- Substantive vs non-substantive edits -> judged criteria vs free tightenings & non-criteria
- Sensitivity comparison -> dual display beside the graded result & route qualifiers
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import re
import shlex
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TypeIs

import numpy as np

from bathos.observations import get_observation
from bathos.parity.control_choice import control_run_id
from bathos.parity.exit_shim import ExitShimError, load_loaded_files
from bathos.parity.grader_core import GradeContext, _aware
from bathos.parity.grader_kinds import (
    DecisionFunctionResolutionError,
    _nc_path,
    decisions_equal,
    resolve_decision_fn,
)
from bathos.parity.judgement import (
    JudgementError,
    independence_problem,
    parse_actor,
    validate_recorded_judgement_without_actor_check,
)
from bathos.parity.ledger import KIND_DECLARATION, KIND_DISCREPANCY
from bathos.parity.npy_stdlib import STRING_DTYPE, normalize_dtype_str
from bathos.parity.output_form import shape_exceptions
from bathos.parity.run_order import order_context, precedes_results, precedes_runs, started_after
from bathos.parity.schema import (
    DATA_TIER_RANK,
    STANDARD_POOL_CRITICAL_1_0_0,
    canonical_json,
    compute_cell_id,
    normalize_repo_url,
)
from bathos.parity.sealed_dump import SealedDumpError, compute_sealed_dump_floor
from bathos.parity.selectors import (
    SelectorEmptyMatchError,
    SelectorSchemaError,
    resolve_cell_selector,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run

OWNED_G_CODES: frozenset[str] = frozenset({"G26"})

ROUTE_V = "V"
ROUTE_P = "P"
ROUTE_R = "R"
ROUTE_NC_TIGHTEN = "NC-Tighten"

STANDARD_FLOOR_MULTIPLE = 4.0
STANDARD_DRIFT_MAX_AGE_DAYS = 30
STANDARD_BADGE_MIN_TIER = "production_shape"
STANDARD_MODE = "confirmatory"

LAKENS_2024_VOCABULARY: dict[str, str] = {
    "preregistration": "registered_declaration (§3.17.3)",
    "unregistered_post_hoc": "retrospective (§3.17.3)",
    "deviation_justification": "amend judgement + M (§3.17.4)",
    "substantive_deviation": "judged criterion in M (§3.17.4)",
    "non_substantive_tightening": "free tightening / non-criterion (§3.17.4)",
    "unplanned_deviation_without_evidence": "uncleared M / deviation_declared_after_results (§3.17.6)",
    "sensitivity_comparison": "dual_display_result: as registered / as first declared (§3.17.3)",
}

_FLOAT_EPS: dict[str, float] = {
    "float16": 2.0**-10,
    "bfloat16": 2.0**-7,
    "float32": 2.0**-23,
    "float64": 2.0**-52,
}

_USE_NON_CRITERIA_KEYS = frozenset(
    {
        "id",
        "purpose",
        "output_type",
        "quantity",
        "notes",
        "description",
        "judgement_id",
        "precedent",
        "reference_repro_floor",
        "basis_evidence",
        "basis",
    }
)
_SSH_GIT_RE = re.compile(r"^[^@]+@([^:]+):(.+?)(?:\.git)?/?\Z")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AmendmentEntry:
    """One judged criterion entry in M or cleared by route V/P/R (§3.17.4–§3.17.5)."""

    entry_id: str
    kind: str
    route: str | None
    status: str  # "uncleared" | "cleared"
    from_baseline_diff: bool
    scope_cell_ids: tuple[str, ...]
    record_level: bool
    detail: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "kind": self.kind,
            "route": self.route,
            "status": self.status,
            "cleared": self.status == "cleared",
            "from_baseline_diff": self.from_baseline_diff,
            "scope_cell_ids": list(self.scope_cell_ids),
            "record_level": self.record_level,
            "detail": self.detail,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class G26Evaluation:
    """Result of evaluating G26 amendments, clearing routes, and M scope."""

    mode: str
    entries: tuple[AmendmentEntry, ...]
    uncleared_entries: tuple[AmendmentEntry, ...]
    cleared_v: tuple[AmendmentEntry, ...]
    cleared_p: tuple[AmendmentEntry, ...]
    cleared_r: tuple[AmendmentEntry, ...]
    route_r_cleared_pins: dict[str, dict[str, Any]]
    unaccounted_cell_ids: frozenset[str]
    record_level_unaccounted: bool
    accounted_differences: bool
    withdrawn_deviations: frozenset[str]
    cleared_deviations: frozenset[str]
    route_p_observation_states: dict[str, str]
    route_p_ref_reexec_states: dict[str, str] = field(default_factory=dict)
    union_violation_reason: str | None = None


def _is_num(val: Any) -> TypeIs[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _as_mapping(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _norm_repo(raw: Any) -> str:
    return normalize_repo_url(raw)


def _repos_equal(a: Any, b: Any) -> bool:
    na = _norm_repo(a)
    nb = _norm_repo(b)
    return bool(na and nb and na == nb)


def _cell_id_for_plan(pc: Mapping[str, Any]) -> str:
    return compute_cell_id(
        str(pc["component_id"]),
        str(pc["use_id"]),
        pc["knob_setting"],
        pc["axis_value"],
        str(pc["data_tier"]),
        str(pc["pairing"]),
    )


def _cells_for_use(decl: Mapping[str, Any], use_id: str) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                _cell_id_for_plan(pc)
                for pc in decl.get("cell_plan", ()) or ()
                if isinstance(pc, Mapping) and str(pc.get("use_id", "")) == use_id
            }
        )
    )


def _cells_for_tolerance(
    decl: Mapping[str, Any], tol_id: str, tol_obj: Mapping[str, Any] | None = None
) -> tuple[str, ...]:
    cids: set[str] = set()
    applies_to = set(str(x) for x in (tol_obj or {}).get("applies_to", ()) or ())
    for pc in decl.get("cell_plan", ()) or ():
        if not isinstance(pc, Mapping):
            continue
        if pc.get("tolerance_id") == tol_id or (
            pc.get("tolerance_id") is None and str(pc.get("component_id", "")) in applies_to
        ):
            cids.add(_cell_id_for_plan(pc))
    return tuple(sorted(cids))


def _waiver_key(w: Mapping[str, Any]) -> tuple[Any, ...]:
    sel = w.get("cell_selector")
    sel_key = json.dumps(sel, sort_keys=True) if isinstance(sel, Mapping) else str(sel or "")
    targets = tuple(sorted(str(t) for t in w.get("targets", ()) or ()))
    return (sel_key, targets, str(w.get("reason_code", "")), str(w.get("knob", "")))


def _normalize_metric(metric: Any) -> Any:
    if not isinstance(metric, Mapping):
        return metric
    out: dict[str, Any] = {}
    for k, v in metric.items():
        if k in ("description", "notes", "purpose"):
            continue
        if k == "kwargs" and isinstance(v, Mapping):
            try:
                out[k] = json.loads(canonical_json(dict(v)))
            except (TypeError, ValueError):
                out[k] = dict(v)
        else:
            out[k] = v
    return out


def _normalize_negative_controls(use_obj: Mapping[str, Any]) -> Any:
    if "negative_controls" in use_obj:
        raw_list = use_obj.get("negative_controls")
        if not isinstance(raw_list, Sequence) or isinstance(raw_list, (str, bytes)):
            return ("plural", raw_list)
        norm_items = [dict(item) if isinstance(item, Mapping) else item for item in raw_list]
        norm_items.sort(key=lambda x: str(x.get("id", "")) if isinstance(x, Mapping) else str(x))
        return ("plural", norm_items)
    neg = use_obj.get("negative_control")
    return ("singular", dict(neg) if isinstance(neg, Mapping) else neg)


def _classify_nc_item_route(
    old_nc: Mapping[str, Any],
    new_nc: Mapping[str, Any],
    *,
    use_id: str,
    old_cell_plan: Sequence[Mapping[str, Any]] = (),
    new_cell_plan: Sequence[Mapping[str, Any]] = (),
) -> str | None:
    """Classify a negative_control change into ``ROUTE_NC_TIGHTEN``, ``ROUTE_P``, or ``None`` (legacy #4097)."""
    old_ec = old_nc.get("expect_cells")
    new_ec = new_nc.get("expect_cells")
    has_expect_fields = any(
        nc.get(k) is not None
        for nc in (old_nc, new_nc)
        for k in ("expect_cells", "expect_cells_mode", "domain_scope")
    )
    if not has_expect_fields:
        return None

    for nc_field in ("kind", "impl", "expect"):
        if old_nc.get(nc_field) != new_nc.get(nc_field):
            return ROUTE_P

    if old_ec is None and new_ec is not None:
        return ROUTE_NC_TIGHTEN
    if old_ec is not None and new_ec is None:
        return ROUTE_P

    old_ds = str(old_nc.get("domain_scope") or "agreeing_only")
    new_ds = str(new_nc.get("domain_scope") or "agreeing_only")
    if old_ds != new_ds:
        return ROUTE_P

    if old_ec is not None and new_ec is not None:
        old_use_cells = [
            c
            for c in old_cell_plan
            if isinstance(c, Mapping) and str(c.get("use_id", "")) == use_id
        ]
        new_use_cells = [
            c
            for c in new_cell_plan
            if isinstance(c, Mapping) and str(c.get("use_id", "")) == use_id
        ]
        if old_use_cells and new_use_cells:
            try:
                old_resolved = resolve_cell_selector(old_ec, old_use_cells, allow_domain_scope=True)
                new_resolved = resolve_cell_selector(new_ec, new_use_cells, allow_domain_scope=True)
            except (SelectorSchemaError, SelectorEmptyMatchError):
                return ROUTE_P
            if old_resolved != new_resolved:
                return ROUTE_P
        elif canonical_json(old_ec) != canonical_json(new_ec):
            return ROUTE_P

    old_mode = str(old_nc.get("expect_cells_mode") or "exact")
    new_mode = str(new_nc.get("expect_cells_mode") or "exact")
    if old_mode == "subset" and new_mode == "exact":
        return ROUTE_NC_TIGHTEN
    if old_mode == "exact" and new_mode == "subset":
        return ROUTE_P
    return ROUTE_P


def _classify_negative_control_route(
    *,
    use_id: str,
    old_u: Mapping[str, Any],
    new_u: Mapping[str, Any],
    old_cell_plan: Sequence[Mapping[str, Any]] = (),
    new_cell_plan: Sequence[Mapping[str, Any]] = (),
) -> str | None:
    if ("negative_controls" in old_u) != ("negative_controls" in new_u):
        return ROUTE_P
    if "negative_controls" in old_u and "negative_controls" in new_u:
        old_list = [x for x in (old_u.get("negative_controls") or ()) if isinstance(x, Mapping)]
        new_list = [x for x in (new_u.get("negative_controls") or ()) if isinstance(x, Mapping)]
        old_by_id = {str(x.get("id", "")): x for x in old_list}
        new_by_id = {str(x.get("id", "")): x for x in new_list}
        if set(old_by_id) != set(new_by_id):
            return ROUTE_P
        routes = [
            _classify_nc_item_route(
                old_by_id[nc_id],
                new_by_id[nc_id],
                use_id=use_id,
                old_cell_plan=old_cell_plan,
                new_cell_plan=new_cell_plan,
            )
            for nc_id in sorted(old_by_id)
            if old_by_id[nc_id] != new_by_id[nc_id]
        ]
        if not routes:
            return None
        if ROUTE_P in routes:
            return ROUTE_P
        if all(r is None for r in routes):
            return None
        return ROUTE_NC_TIGHTEN

    old_nc = old_u.get("negative_control")
    new_nc = new_u.get("negative_control")
    if not isinstance(old_nc, Mapping) or not isinstance(new_nc, Mapping):
        return ROUTE_P
    return _classify_nc_item_route(
        old_nc,
        new_nc,
        use_id=use_id,
        old_cell_plan=old_cell_plan,
        new_cell_plan=new_cell_plan,
    )


def _norm_dtype_str_safe(raw: Any) -> str:
    if isinstance(raw, str):
        if raw == STRING_DTYPE:
            return STRING_DTYPE
        try:
            return normalize_dtype_str(raw)
        except ValueError:
            return raw
    return repr(raw)


def _norm_tensor_dtypes_map(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    return {str(k): _norm_dtype_str_safe(v) for k, v in sorted(raw.items())}


def _norm_precision_partition(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {
        "target_dtype": _norm_dtype_str_safe(raw.get("target_dtype")),
    }
    if isinstance(raw.get("preserve_dtypes"), Mapping):
        out["preserve_dtypes"] = _norm_tensor_dtypes_map(raw.get("preserve_dtypes"))
    else:
        out["preserve_dtypes"] = None
    return out


def _norm_precision_qualification(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    rtol = raw.get("max_output_degradation_rtol")
    atol = raw.get("max_output_degradation_atol")
    return {
        "baseline_use_id": str(raw.get("baseline_use_id", "")),
        "qualification_status": str(raw.get("qualification_status", "unqualified")),
        "max_output_degradation_rtol": float(rtol) if _is_num(rtol) else rtol,
        "max_output_degradation_atol": float(atol) if _is_num(atol) else 1e-12,
    }


def _extract_component_diff_entries(
    old_decl: Mapping[str, Any],
    new_decl: Mapping[str, Any],
) -> list[AmendmentEntry]:
    """Emit non-clearable entries if ``[[component]].precision_partition`` or ``precision_qualification`` changes."""
    old_comps = {
        str(c["id"]): c
        for c in old_decl.get("component", ()) or ()
        if isinstance(c, Mapping) and c.get("id")
    }
    new_comps = {
        str(c["id"]): c
        for c in new_decl.get("component", ()) or ()
        if isinstance(c, Mapping) and c.get("id")
    }

    def _cells_for_component(decl: Mapping[str, Any], cid: str) -> tuple[str, ...]:
        out: list[str] = []
        for pc in decl.get("cell_plan", ()) or ():
            if isinstance(pc, Mapping) and str(pc.get("component_id", "")) == cid:
                out.append(_cell_id_for_plan(pc))
        return tuple(sorted(set(out)))

    entries: list[AmendmentEntry] = []
    for comp_id in sorted(set(old_comps) | set(new_comps)):
        old_c = old_comps.get(comp_id) or {}
        new_c = new_comps.get(comp_id) or {}
        scope_cells = _cells_for_component(new_decl, comp_id) or _cells_for_component(
            old_decl, comp_id
        )
        old_pp = _norm_precision_partition(old_c.get("precision_partition"))
        new_pp = _norm_precision_partition(new_c.get("precision_partition"))
        if old_pp != new_pp:
            entries.append(
                AmendmentEntry(
                    entry_id=f"component:{comp_id}.precision_partition",
                    kind="component_precision_partition",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=(
                        f"component {comp_id!r} precision_partition changed from {old_pp!r} to {new_pp!r}"
                    ),
                    evidence={"component_id": comp_id},
                )
            )
        old_pq = _norm_precision_qualification(old_c.get("precision_qualification"))
        new_pq = _norm_precision_qualification(new_c.get("precision_qualification"))
        if old_pq != new_pq:
            entries.append(
                AmendmentEntry(
                    entry_id=f"component:{comp_id}.precision_qualification",
                    kind="component_precision_qualification",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=(
                        f"component {comp_id!r} precision_qualification changed from {old_pq!r} to {new_pq!r}"
                    ),
                    evidence={"component_id": comp_id},
                )
            )
    return entries


def _extract_use_diff_entries(
    *,
    use_id: str,
    old_u: Mapping[str, Any],
    new_u: Mapping[str, Any],
    scope_cells: tuple[str, ...],
    prefix: str = "use",
    old_cell_plan: Sequence[Mapping[str, Any]] = (),
    new_cell_plan: Sequence[Mapping[str, Any]] = (),
) -> list[AmendmentEntry]:
    entries: list[AmendmentEntry] = []
    if old_u.get("parity_kind") != new_u.get("parity_kind"):
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.parity_kind",
                kind="parity_kind",
                route=ROUTE_P,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"parity_kind changed from {old_u.get('parity_kind')!r} to {new_u.get('parity_kind')!r}",
                evidence={},
            )
        )
    if _normalize_metric(old_u.get("metric")) != _normalize_metric(new_u.get("metric")):
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.metric",
                kind="metric",
                route=ROUTE_P,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"metric changed on use {use_id!r}",
                evidence={},
            )
        )
    for df_key in ("decision_fn", "decision_function", "decision"):
        if old_u.get(df_key) != new_u.get(df_key):
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.{df_key}",
                    kind="decision_fn",
                    route=ROUTE_P,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"{df_key} changed on use {use_id!r}",
                    evidence={},
                )
            )
            break

    # Numeric & acceptance parameters
    if _is_num(old_u.get("floor_multiple")) or _is_num(new_u.get("floor_multiple")):
        old_fm = (
            float(old_u["floor_multiple"])
            if _is_num(old_u.get("floor_multiple"))
            else STANDARD_FLOOR_MULTIPLE
        )
        new_fm = (
            float(new_u["floor_multiple"])
            if _is_num(new_u.get("floor_multiple"))
            else STANDARD_FLOOR_MULTIPLE
        )
        if new_fm > old_fm + 1e-12:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.floor_multiple",
                    kind="floor_multiple",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} floor_multiple raised from {old_fm} to {new_fm}",
                    evidence={},
                )
            )

    if _is_num(old_u.get("threshold")) and _is_num(new_u.get("threshold")):
        old_t = float(old_u["threshold"])
        new_t = float(new_u["threshold"])
        if new_t < old_t - 1e-15:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.threshold",
                    kind="threshold",
                    route=ROUTE_V,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} threshold lowered from {old_t} to {new_t}",
                    evidence={"use_id": use_id, "old_threshold": old_t, "new_threshold": new_t},
                )
            )

    if _is_num(old_u.get("delta")) and _is_num(new_u.get("delta")):
        old_d = float(old_u["delta"])
        new_d = float(new_u["delta"])
        if new_d > old_d + 1e-15:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.delta",
                    kind="numeric_param",
                    route=ROUTE_V,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} delta widened from {old_d} to {new_d}",
                    evidence={"use_id": use_id, "param": "delta", "old": old_d, "new": new_d},
                )
            )

    if _is_num(old_u.get("alpha")) and _is_num(new_u.get("alpha")):
        old_a = float(old_u["alpha"])
        new_a = float(new_u["alpha"])
        if new_a > old_a + 1e-15:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.alpha",
                    kind="numeric_param",
                    route=ROUTE_V,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} alpha widened from {old_a} to {new_a}",
                    evidence={},
                )
            )

    if _is_num(old_u.get("min_n")) and _is_num(new_u.get("min_n")):
        old_n = float(old_u["min_n"])
        new_n = float(new_u["min_n"])
        if new_n < old_n:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.min_n",
                    kind="numeric_param",
                    route=ROUTE_V,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} min_n lowered from {old_n} to {new_n}",
                    evidence={},
                )
            )

    old_mult = old_u.get("multiplicity")
    new_mult = new_u.get("multiplicity")
    if old_mult != new_mult and not (old_mult == "none" and new_mult == "holm"):
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.multiplicity",
                kind="numeric_param",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"use {use_id!r} multiplicity changed from {old_mult!r} to {new_mult!r}",
                evidence={},
            )
        )

    for str_crit in ("interval", "procedure", "independent_unit", "paired", "alternative"):
        if old_u.get(str_crit) != new_u.get(str_crit):
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.{str_crit}",
                    kind="numeric_param",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} {str_crit} changed from {old_u.get(str_crit)!r} to {new_u.get(str_crit)!r}",
                    evidence={},
                )
            )

    if _normalize_negative_controls(old_u) != _normalize_negative_controls(new_u):
        nc_route = _classify_negative_control_route(
            use_id=use_id,
            old_u=old_u,
            new_u=new_u,
            old_cell_plan=old_cell_plan,
            new_cell_plan=new_cell_plan,
        )
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.negative_control",
                kind="negative_control",
                route=nc_route,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=(
                    f"use {use_id!r} negative control(s) changed from "
                    f"{_normalize_negative_controls(old_u)!r} to {_normalize_negative_controls(new_u)!r}"
                ),
                evidence={"use_id": use_id},
            )
        )

    # Check precision_amplification
    old_pa = old_u.get("precision_amplification")
    new_pa = new_u.get("precision_amplification")
    if isinstance(old_pa, Mapping) and isinstance(new_pa, Mapping):
        old_mut = old_pa.get("max_useful_tolerance")
        new_mut = new_pa.get("max_useful_tolerance")
        if isinstance(old_mut, Mapping) and isinstance(new_mut, Mapping):
            loosened_mut = False
            for dt in set(old_mut) | set(new_mut):
                om = old_mut.get(dt)
                nm = new_mut.get(dt)
                if isinstance(om, Mapping) and isinstance(nm, Mapping):
                    for k in ("atol", "rtol"):
                        if (
                            _is_num(om.get(k))
                            and _is_num(nm.get(k))
                            and float(nm[k]) > float(om[k]) + 1e-18
                        ):
                            loosened_mut = True
            if loosened_mut:
                entries.append(
                    AmendmentEntry(
                        entry_id=f"{prefix}:{use_id}.max_useful_tolerance",
                        kind="max_useful_tolerance",
                        route=None,
                        status="uncleared",
                        from_baseline_diff=True,
                        scope_cell_ids=scope_cells,
                        record_level=not scope_cells,
                        detail=f"use {use_id!r} max_useful_tolerance loosened",
                        evidence={},
                    )
                )
        if isinstance(old_pa.get("fallback_use"), Mapping) and isinstance(
            new_pa.get("fallback_use"), Mapping
        ):
            entries.extend(
                _extract_use_diff_entries(
                    use_id=f"{use_id}.pa_fallback",
                    old_u=old_pa["fallback_use"],
                    new_u=new_pa["fallback_use"],
                    scope_cells=scope_cells,
                    prefix=prefix,
                )
            )

    old_td = _norm_tensor_dtypes_map(old_u.get("tensor_dtypes"))
    new_td = _norm_tensor_dtypes_map(new_u.get("tensor_dtypes"))
    if old_td != new_td:
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.tensor_dtypes",
                kind="use_tensor_dtypes",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"use {use_id!r} tensor_dtypes changed from {old_td!r} to {new_td!r}",
                evidence={"use_id": use_id},
            )
        )
    old_ahp = bool(old_u.get("allow_higher_precision_cast", False))
    new_ahp = bool(new_u.get("allow_higher_precision_cast", False))
    if old_ahp != new_ahp:
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.allow_higher_precision_cast",
                kind="use_tensor_dtypes",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=(
                    f"use {use_id!r} allow_higher_precision_cast changed from {old_ahp!r} to {new_ahp!r}"
                ),
                evidence={"use_id": use_id},
            )
        )
    old_stk = (
        bool(old_u["strict_tensor_keys"])
        if "strict_tensor_keys" in old_u and old_u["strict_tensor_keys"] is not None
        else old_td is not None
    )
    new_stk = (
        bool(new_u["strict_tensor_keys"])
        if "strict_tensor_keys" in new_u and new_u["strict_tensor_keys"] is not None
        else new_td is not None
    )
    if (
        (old_td is not None and new_td is not None)
        or "strict_tensor_keys" in old_u
        or "strict_tensor_keys" in new_u
    ) and old_stk != new_stk:
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.strict_tensor_keys",
                kind="use_tensor_dtypes",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"use {use_id!r} strict_tensor_keys changed from {old_stk!r} to {new_stk!r}",
                evidence={"use_id": use_id},
            )
        )

    old_se = shape_exceptions(old_u)
    new_se = shape_exceptions(new_u)
    if old_se != new_se:
        entries.append(
            AmendmentEntry(
                entry_id=f"{prefix}:{use_id}.shape_exceptions",
                kind="use_shape_exceptions",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=scope_cells,
                record_level=not scope_cells,
                detail=f"use {use_id!r} shape_exceptions changed from {old_se!r} to {new_se!r}",
                evidence={"use_id": use_id},
            )
        )

    # Any other numeric acceptance parameters on use
    handled_num = {"floor_multiple", "threshold", "delta", "alpha", "min_n"}
    for key in sorted(set(old_u) | set(new_u)):
        if (
            key in _USE_NON_CRITERIA_KEYS
            or key in handled_num
            or key
            in (
                "parity_kind",
                "metric",
                "decision_fn",
                "decision_function",
                "decision",
                "multiplicity",
                "interval",
                "procedure",
                "independent_unit",
                "paired",
                "alternative",
                "negative_control",
                "negative_controls",
                "precision_amplification",
                "tensor_dtypes",
                "allow_higher_precision_cast",
                "strict_tensor_keys",
                "shape_exceptions",
            )
        ):
            continue
        ov = old_u.get(key)
        nv = new_u.get(key)
        if (_is_num(ov) or _is_num(nv)) and ov != nv:
            entries.append(
                AmendmentEntry(
                    entry_id=f"{prefix}:{use_id}.{key}",
                    kind="numeric_param",
                    route=ROUTE_V,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"use {use_id!r} parameter {key!r} changed from {ov!r} to {nv!r}",
                    evidence={},
                )
            )
    return entries


def _is_reference_owned_by_us(
    old_ref: Mapping[str, Any],
    new_ref: Mapping[str, Any],
    decl: Mapping[str, Any],
) -> bool:
    if old_ref.get("in_house") is True or new_ref.get("in_house") is True:
        return True
    impl_repo = (
        (decl.get("implementation") or {}).get("repo")
        if isinstance(decl.get("implementation"), Mapping)
        else None
    )
    new_ident = _as_mapping(new_ref.get("identity"))
    old_ident = _as_mapping(old_ref.get("identity"))
    ref_repo = new_ident.get("repo") or old_ident.get("repo")
    return _repos_equal(ref_repo, impl_repo)


def _classify_reference_diff(
    old_decl: Mapping[str, Any],
    new_decl: Mapping[str, Any],
) -> list[AmendmentEntry]:
    entries: list[AmendmentEntry] = []
    old_refs = {
        str(r["id"]): r
        for r in old_decl.get("reference", ()) or ()
        if isinstance(r, Mapping) and r.get("id")
    }
    new_refs = {
        str(r["id"]): r
        for r in new_decl.get("reference", ()) or ()
        if isinstance(r, Mapping) and r.get("id")
    }

    old_rs = _as_mapping(old_decl.get("reference_set"))
    new_rs = _as_mapping(new_decl.get("reference_set"))
    if old_rs.get("authoritative") != new_rs.get("authoritative"):
        entries.append(
            AmendmentEntry(
                entry_id="reference_set.authoritative",
                kind="reference_source",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail="authoritative reference changed",
                evidence={},
            )
        )

    for rid in sorted(set(old_refs) | set(new_refs)):
        old_r = old_refs.get(rid)
        new_r = new_refs.get(rid)
        if old_r is None or new_r is None:
            entries.append(
                AmendmentEntry(
                    entry_id=f"reference:{rid}",
                    kind="reference_source",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(),
                    record_level=True,
                    detail=f"reference {rid!r} added or removed",
                    evidence={},
                )
            )
            continue
        if old_r.get("kind") != new_r.get("kind") or old_r.get("role") != new_r.get("role"):
            entries.append(
                AmendmentEntry(
                    entry_id=f"reference:{rid}",
                    kind="reference_source",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(),
                    record_level=True,
                    detail=f"reference {rid!r} kind/role changed",
                    evidence={},
                )
            )
            continue
        old_ident = dict(old_r.get("identity") or {})
        new_ident = dict(new_r.get("identity") or {})
        old_w = old_r.get("weights") if isinstance(old_r.get("weights"), Mapping) else {}
        new_w = new_r.get("weights") if isinstance(new_r.get("weights"), Mapping) else {}
        if old_ident == new_ident and dict(old_w) == dict(new_w):
            continue

        rkind = str(new_r.get("kind", ""))
        weights_changed = dict(old_w) != dict(new_w) or old_ident.get(
            "weights_sha256"
        ) != new_ident.get("weights_sha256")
        r_eligible = False
        reason_detail = f"reference {rid!r} pin/identity changed"

        if rkind == "upstream_live":
            is_release_old = (
                "package" in old_ident or "version" in old_ident or "artifact_sha256" in old_ident
            )
            is_release_new = (
                "package" in new_ident or "version" in new_ident or "artifact_sha256" in new_ident
            )
            if not is_release_old and not is_release_new:
                if _repos_equal(old_ident.get("repo"), new_ident.get("repo")) and old_ident.get(
                    "commit"
                ) != new_ident.get("commit"):
                    r_eligible = True
            elif is_release_old and is_release_new:
                pkg_old = old_ident.get("package") or old_ident.get("distribution")
                pkg_new = new_ident.get("package") or new_ident.get("distribution")
                if pkg_old == pkg_new and (
                    old_ident.get("version") != new_ident.get("version")
                    or old_ident.get("artifact_sha256") != new_ident.get("artifact_sha256")
                ):
                    r_eligible = True
        elif rkind == "sealed_dump":
            if old_ident.get("upstream_commit") != new_ident.get(
                "upstream_commit"
            ) and old_ident.get("dump_sha256") != new_ident.get("dump_sha256"):
                r_eligible = True
            else:
                reason_detail = f"sealed_dump {rid!r} changed at same upstream_commit (not Route R)"
        elif rkind == "reference_implementation":
            if _repos_equal(old_ident.get("repo"), new_ident.get("repo")) and old_ident.get(
                "commit"
            ) != new_ident.get("commit"):
                if not _is_reference_owned_by_us(old_r, new_r, new_decl):
                    r_eligible = True
                else:
                    reason_detail = f"reference_implementation {rid!r} in repo we own (not Route R)"
        elif rkind == "own_prior_version":
            reason_detail = f"own_prior_version {rid!r} commit bump (not Route R)"

        if not r_eligible and weights_changed:
            reason_detail = f"reference {rid!r} weights changed without an R-eligible pin bump"

        entries.append(
            AmendmentEntry(
                entry_id=f"reference:{rid}",
                kind="reference_pin"
                if rkind
                in ("upstream_live", "sealed_dump", "reference_implementation", "own_prior_version")
                else "reference_source",
                route=ROUTE_R if r_eligible else None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail=reason_detail,
                evidence={"ref_id": rid, "ref_kind": rkind, "new_reference": dict(new_r)},
            )
        )
    return entries


def classify_declaration_diff(
    old_decl: Mapping[str, Any],
    new_decl: Mapping[str, Any],
) -> list[AmendmentEntry]:
    """Classify all judged criterion differences between *old_decl* and *new_decl* (§3.17.4).

    Tightenings, added cells, ``prior_runs`` additions, and non-criteria fields
    (such as ``strictness``, licences, ``control``, ``third_party``, and descriptive text)
    are NOT judged and are omitted.
    """
    entries: list[AmendmentEntry] = []

    old_parity = _as_mapping(old_decl.get("parity"))
    new_parity = _as_mapping(new_decl.get("parity"))

    if old_parity.get("mode") != new_parity.get("mode"):
        entries.append(
            AmendmentEntry(
                entry_id="parity.mode",
                kind="mode",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail=f"mode changed from {old_parity.get('mode')!r} to {new_parity.get('mode')!r}",
                evidence={},
            )
        )

    old_bmt = str(old_parity.get("badge_min_tier", STANDARD_BADGE_MIN_TIER))
    new_bmt = str(new_parity.get("badge_min_tier", STANDARD_BADGE_MIN_TIER))
    if DATA_TIER_RANK.get(new_bmt, 2) < DATA_TIER_RANK.get(old_bmt, 2):
        entries.append(
            AmendmentEntry(
                entry_id="parity.badge_min_tier",
                kind="badge_min_tier",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail=f"badge_min_tier lowered from {old_bmt!r} to {new_bmt!r}",
                evidence={},
            )
        )

    old_reg = _as_mapping(old_decl.get("registry"))
    new_reg = _as_mapping(new_decl.get("registry"))
    if old_reg.get("registry_id") != new_reg.get("registry_id"):
        entries.append(
            AmendmentEntry(
                entry_id="registry.registry_id",
                kind="registry_id",
                route=None,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail="registry_id changed",
                evidence={},
            )
        )
    old_age = old_reg.get("drift_status_max_age_days")
    new_age = new_reg.get("drift_status_max_age_days")
    if _is_num(old_age) and _is_num(new_age) and float(new_age) > float(old_age):
        entries.append(
            AmendmentEntry(
                entry_id="registry.drift_status_max_age_days",
                kind="drift_status_max_age_days",
                route=ROUTE_V,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail=f"drift_status_max_age_days increased from {old_age} to {new_age}",
                evidence={},
            )
        )

    old_env = _as_mapping(old_decl.get("environment"))
    new_env = _as_mapping(new_decl.get("environment"))
    old_pc = {str(x) for x in old_env.get("pool_critical", ()) or ()}
    new_pc = {str(x) for x in new_env.get("pool_critical", ()) or ()}
    removed_pc = sorted(old_pc - new_pc)
    if removed_pc:
        entries.append(
            AmendmentEntry(
                entry_id="environment.pool_critical",
                kind="pool_critical",
                route=ROUTE_V,
                status="uncleared",
                from_baseline_diff=True,
                scope_cell_ids=(),
                record_level=True,
                detail=f"pool_critical removed fields: {removed_pc}",
                evidence={},
            )
        )

    # Tolerances
    old_tols = {
        str(t["id"]): t
        for t in old_decl.get("tolerance", ()) or ()
        if isinstance(t, Mapping) and t.get("id")
    }
    new_tols = {
        str(t["id"]): t
        for t in new_decl.get("tolerance", ()) or ()
        if isinstance(t, Mapping) and t.get("id")
    }
    for tid, old_t in old_tols.items():
        new_t = new_tols.get(tid)
        if new_t is None:
            continue
        scope_cells = _cells_for_tolerance(new_decl, tid, new_t) or _cells_for_tolerance(
            old_decl, tid, old_t
        )
        old_fm = (
            float(old_t["floor_multiple"])
            if _is_num(old_t.get("floor_multiple"))
            else STANDARD_FLOOR_MULTIPLE
        )
        new_fm = (
            float(new_t["floor_multiple"])
            if _is_num(new_t.get("floor_multiple"))
            else STANDARD_FLOOR_MULTIPLE
        )
        fm_raised = new_fm > old_fm + 1e-12
        if fm_raised:
            entries.append(
                AmendmentEntry(
                    entry_id=f"tolerance:{tid}.floor_multiple",
                    kind="floor_multiple",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"tolerance {tid!r} floor_multiple raised from {old_fm} to {new_fm}",
                    evidence={"tol_id": tid, "old_fm": old_fm, "new_fm": new_fm},
                )
            )
        old_atol = float(old_t.get("atol", 0.0))
        new_atol = float(new_t.get("atol", 0.0))
        old_rtol = float(old_t.get("rtol", 0.0))
        new_rtol = float(new_t.get("rtol", 0.0))
        old_basis = str(old_t.get("basis", ""))
        new_basis = str(new_t.get("basis", ""))
        widened = (new_atol > old_atol + 1e-18) or (new_rtol > old_rtol + 1e-18)
        basis_changed_non_tighter = old_basis != new_basis and not (
            new_atol <= old_atol + 1e-18
            and new_rtol <= old_rtol + 1e-18
            and new_basis == "decomposition_floor"
        )
        if widened or basis_changed_non_tighter:
            can_route_v = new_basis == "decomposition_floor" and not fm_raised
            entries.append(
                AmendmentEntry(
                    entry_id=f"tolerance:{tid}",
                    kind="tolerance",
                    route=ROUTE_V if can_route_v else None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"tolerance {tid!r} widened or basis changed ({old_atol}/{old_rtol} {old_basis} -> {new_atol}/{new_rtol} {new_basis})",
                    evidence={"tol_id": tid, "allowed_floor_multiple": old_fm},
                )
            )

    # Uses
    old_uses = {
        str(u["id"]): u
        for u in old_decl.get("use", ()) or ()
        if isinstance(u, Mapping) and u.get("id")
    }
    new_uses = {
        str(u["id"]): u
        for u in new_decl.get("use", ()) or ()
        if isinstance(u, Mapping) and u.get("id")
    }
    old_cell_plan = [c for c in old_decl.get("cell_plan", ()) or () if isinstance(c, Mapping)]
    new_cell_plan = [c for c in new_decl.get("cell_plan", ()) or () if isinstance(c, Mapping)]
    for uid, old_u in old_uses.items():
        new_u = new_uses.get(uid)
        if new_u is None:
            continue
        scope_cells = _cells_for_use(new_decl, uid) or _cells_for_use(old_decl, uid)
        entries.extend(
            _extract_use_diff_entries(
                use_id=uid,
                old_u=old_u,
                new_u=new_u,
                scope_cells=scope_cells,
                old_cell_plan=old_cell_plan,
                new_cell_plan=new_cell_plan,
            )
        )

    # Cell plan: deleted/de-counted/modified cells (added cells are free!)
    old_cells = {
        _cell_id_for_plan(pc): pc
        for pc in old_decl.get("cell_plan", ()) or ()
        if isinstance(pc, Mapping)
    }
    new_cells = {
        _cell_id_for_plan(pc): pc
        for pc in new_decl.get("cell_plan", ()) or ()
        if isinstance(pc, Mapping)
    }
    for cid, old_c in old_cells.items():
        new_c = new_cells.get(cid)
        if new_c is None:
            # Check if replaced only by a tier upgrade on the same (component, use, knob, axis, pairing)
            sig = (
                str(old_c.get("component_id")),
                str(old_c.get("use_id")),
                json.dumps(old_c.get("knob_setting"), sort_keys=True),
                json.dumps(old_c.get("axis_value"), sort_keys=True),
                str(old_c.get("pairing")),
            )
            upgraded = False
            for nc in new_cells.values():
                nsig = (
                    str(nc.get("component_id")),
                    str(nc.get("use_id")),
                    json.dumps(nc.get("knob_setting"), sort_keys=True),
                    json.dumps(nc.get("axis_value"), sort_keys=True),
                    str(nc.get("pairing")),
                )
                if nsig == sig and DATA_TIER_RANK.get(
                    str(nc.get("data_tier", "toy")), 0
                ) >= DATA_TIER_RANK.get(str(old_c.get("data_tier", "toy")), 0):
                    upgraded = True
                    break
            if not upgraded:
                entries.append(
                    AmendmentEntry(
                        entry_id=f"cell_removed:{cid}",
                        kind="cell_removed",
                        route=None,
                        status="uncleared",
                        from_baseline_diff=True,
                        scope_cell_ids=(cid,),
                        record_level=True,
                        detail=f"cell {cid} removed after baseline",
                        evidence={},
                    )
                )
            continue

        if not bool(old_c.get("exploratory", False)) and bool(new_c.get("exploratory", False)):
            entries.append(
                AmendmentEntry(
                    entry_id=f"cell_decoupled:{cid}",
                    kind="cell_decoupled",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(cid,),
                    record_level=True,
                    detail=f"cell {cid} flagged exploratory=true after baseline",
                    evidence={},
                )
            )
        for ckey in (
            "corpus_sha256",
            "pooling_rule",
            "reference_members",
            "input_class",
            "input_assertion",
        ):
            ov = old_c.get(ckey)
            nv = new_c.get(ckey)
            if isinstance(ov, Mapping):
                ov = dict(ov)
            if isinstance(nv, Mapping):
                nv = dict(nv)
            if ov != nv:
                entries.append(
                    AmendmentEntry(
                        entry_id=f"cell_plan:{cid}.{ckey}",
                        kind="cell_plan_changed",
                        route=None,
                        status="uncleared",
                        from_baseline_diff=True,
                        scope_cell_ids=(cid,),
                        record_level=False,
                        detail=f"cell {cid} {ckey} changed after baseline",
                        evidence={},
                    )
                )
        old_incompat = (
            old_c.get("incompatibility")
            if isinstance(old_c.get("incompatibility"), Mapping)
            else {}
        )
        new_incompat = (
            new_c.get("incompatibility")
            if isinstance(new_c.get("incompatibility"), Mapping)
            else {}
        )
        if isinstance(old_incompat.get("fallback_use"), Mapping) and isinstance(
            new_incompat.get("fallback_use"), Mapping
        ):
            entries.extend(
                _extract_use_diff_entries(
                    use_id=f"{cid}.fallback_use",
                    old_u=old_incompat["fallback_use"],
                    new_u=new_incompat["fallback_use"],
                    scope_cells=(cid,),
                    prefix="cell_fallback",
                )
            )
        old_tid = old_c.get("tolerance_id")
        new_tid = new_c.get("tolerance_id")
        if (
            old_tid != new_tid
            and old_tid
            and new_tid
            and old_tid in old_tols
            and new_tid in new_tols
        ):
            ot = old_tols[str(old_tid)]
            nt = new_tols[str(new_tid)]
            if (
                float(nt.get("atol", 0.0)) > float(ot.get("atol", 0.0)) + 1e-18
                or float(nt.get("rtol", 0.0)) > float(ot.get("rtol", 0.0)) + 1e-18
            ):
                entries.append(
                    AmendmentEntry(
                        entry_id=f"tolerance:{new_tid}",
                        kind="tolerance",
                        route=ROUTE_V if nt.get("basis") == "decomposition_floor" else None,
                        status="uncleared",
                        from_baseline_diff=True,
                        scope_cell_ids=(cid,),
                        record_level=False,
                        detail=f"cell {cid} switched to looser tolerance {new_tid!r}",
                        evidence={
                            "tol_id": str(new_tid),
                            "allowed_floor_multiple": float(
                                ot.get("floor_multiple", STANDARD_FLOOR_MULTIPLE)
                            ),
                        },
                    )
                )

    for cid, new_c in new_cells.items():
        if cid in old_cells:
            continue
        if new_c.get("input_class") is not None or new_c.get("input_assertion") is not None:
            entries.append(
                AmendmentEntry(
                    entry_id=f"cell_added_labelled:{cid}",
                    kind="cell_plan_changed",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(cid,),
                    record_level=False,
                    detail=f"cell {cid} added with input_class/input_assertion after baseline",
                    evidence={},
                )
            )

    # Waivers added
    old_waivers = {
        _waiver_key(w) for w in old_decl.get("waiver", ()) or () if isinstance(w, Mapping)
    }
    for idx, w in enumerate(new_decl.get("waiver", ()) or ()):
        if not isinstance(w, Mapping):
            continue
        wk = _waiver_key(w)
        if wk not in old_waivers:
            entries.append(
                AmendmentEntry(
                    entry_id=f"waiver:{idx}:{wk[2]}",
                    kind="waiver",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(),
                    record_level=True,
                    detail=f"waiver added after baseline ({w.get('reason_code', '')})",
                    evidence={},
                )
            )

    # Reference sources & pins
    entries.extend(_classify_reference_diff(old_decl, new_decl))

    # Components (precision_partition / precision_qualification)
    entries.extend(_extract_component_diff_entries(old_decl, new_decl))

    # [reference_settings.*] deviation guard (#7096 P1)
    old_rs = _as_mapping(old_decl.get("reference_settings"))
    new_rs = _as_mapping(new_decl.get("reference_settings"))
    for sid in sorted(set(old_rs) | set(new_rs)):
        sid_s = str(sid).strip()
        if not sid_s:
            continue
        old_row = old_rs.get(sid)
        new_row = new_rs.get(sid)
        old_can = canonical_json(old_row) if isinstance(old_row, Mapping) else None
        new_can = canonical_json(new_row) if isinstance(new_row, Mapping) else None
        if old_can != new_can:
            entries.append(
                AmendmentEntry(
                    entry_id=f"reference_settings.{sid_s}",
                    kind="reference_setting",
                    route=ROUTE_P,
                    status="uncleared",
                    from_baseline_diff=True,
                    scope_cell_ids=(),
                    record_level=True,
                    detail=f"setting_deviation_undeclared: [reference_settings.{sid_s}] modified/added/removed",
                    evidence={"setting_id": sid_s, "error_code": "setting_deviation_undeclared"},
                )
            )
    return entries


def _first_declaration_judged_entries(
    first_decl: Mapping[str, Any],
    graded_decl: Mapping[str, Any],
) -> list[AmendmentEntry]:
    """First-declaration criteria judged on a record with no registered declaration (§3.17.4)."""
    entries: list[AmendmentEntry] = []
    p_sec = _as_mapping(first_decl.get("parity"))
    bmt = str(p_sec.get("badge_min_tier", STANDARD_BADGE_MIN_TIER))
    if bmt != STANDARD_BADGE_MIN_TIER:
        entries.append(
            AmendmentEntry(
                entry_id="first:parity.badge_min_tier",
                kind="badge_min_tier",
                route=None,
                status="uncleared",
                from_baseline_diff=False,
                scope_cell_ids=(),
                record_level=True,
                detail=f"first declaration badge_min_tier={bmt!r} != standard {STANDARD_BADGE_MIN_TIER!r}",
                evidence={},
            )
        )

    reg_sec = _as_mapping(first_decl.get("registry"))
    age = reg_sec.get("drift_status_max_age_days")
    if _is_num(age) and float(age) > STANDARD_DRIFT_MAX_AGE_DAYS:
        entries.append(
            AmendmentEntry(
                entry_id="first:registry.drift_status_max_age_days",
                kind="drift_status_max_age_days",
                route=ROUTE_V,
                status="uncleared",
                from_baseline_diff=False,
                scope_cell_ids=(),
                record_level=True,
                detail=f"first declaration drift_status_max_age_days={age} > standard {STANDARD_DRIFT_MAX_AGE_DAYS}",
                evidence={},
            )
        )

    env_sec = _as_mapping(first_decl.get("environment"))
    pc = {str(x) for x in env_sec.get("pool_critical", ()) or ()}
    missing_pc = sorted(set(STANDARD_POOL_CRITICAL_1_0_0) - pc)
    if missing_pc:
        entries.append(
            AmendmentEntry(
                entry_id="first:environment.pool_critical",
                kind="pool_critical",
                route=ROUTE_V,
                status="uncleared",
                from_baseline_diff=False,
                scope_cell_ids=(),
                record_level=True,
                detail=f"first declaration pool_critical missing standard fields: {missing_pc}",
                evidence={},
            )
        )

    graded_tols = {
        str(t["id"]): t
        for t in graded_decl.get("tolerance", ()) or ()
        if isinstance(t, Mapping) and t.get("id")
    }
    for tol in first_decl.get("tolerance", ()) or ():
        if not isinstance(tol, Mapping) or not tol.get("id"):
            continue
        tid = str(tol["id"])
        g_tol = graded_tols.get(tid, tol)
        scope_cells = _cells_for_tolerance(graded_decl, tid, g_tol) or _cells_for_tolerance(
            first_decl, tid, tol
        )
        if (
            _is_num(tol.get("floor_multiple"))
            and float(tol["floor_multiple"]) > STANDARD_FLOOR_MULTIPLE + 1e-12
        ):
            entries.append(
                AmendmentEntry(
                    entry_id=f"first:tolerance:{tid}.floor_multiple",
                    kind="floor_multiple",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=False,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"first declaration tolerance {tid!r} floor_multiple={tol['floor_multiple']} > standard {STANDARD_FLOOR_MULTIPLE}",
                    evidence={},
                )
            )
        if str(tol.get("basis", "")) == "owner_stated":
            g_basis = str(g_tol.get("basis", ""))
            entries.append(
                AmendmentEntry(
                    entry_id=f"first:tolerance:{tid}",
                    kind="tolerance",
                    route=ROUTE_V if g_basis == "decomposition_floor" else None,
                    status="uncleared",
                    from_baseline_diff=False,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"first declaration tolerance {tid!r} is owner_stated",
                    evidence={"tol_id": tid, "allowed_floor_multiple": STANDARD_FLOOR_MULTIPLE},
                )
            )

    for u in first_decl.get("use", ()) or ():
        if not isinstance(u, Mapping) or not u.get("id"):
            continue
        uid = str(u["id"])
        if (
            _is_num(u.get("floor_multiple"))
            and float(u["floor_multiple"]) > STANDARD_FLOOR_MULTIPLE + 1e-12
        ):
            scope_cells = _cells_for_use(graded_decl, uid) or _cells_for_use(first_decl, uid)
            entries.append(
                AmendmentEntry(
                    entry_id=f"first:use:{uid}.floor_multiple",
                    kind="floor_multiple",
                    route=None,
                    status="uncleared",
                    from_baseline_diff=False,
                    scope_cell_ids=scope_cells,
                    record_level=not scope_cells,
                    detail=f"first declaration use {uid!r} floor_multiple={u['floor_multiple']} > standard {STANDARD_FLOOR_MULTIPLE}",
                    evidence={},
                )
            )

    for idx, w in enumerate(first_decl.get("waiver", ()) or ()):
        if not isinstance(w, Mapping):
            continue
        entries.append(
            AmendmentEntry(
                entry_id=f"first:waiver:{idx}:{w.get('reason_code', '')}",
                kind="waiver",
                route=None,
                status="uncleared",
                from_baseline_diff=False,
                scope_cell_ids=(),
                record_level=True,
                detail=f"first declaration waiver ({w.get('reason_code', '')})",
                evidence={},
            )
        )
    return entries


# ---------------------------------------------------------------------------
# Reference-only Run & Implementation File Hashes (Route V & Route P)
# ---------------------------------------------------------------------------


_GIT_TIMEOUT_S = 60


def _git_or_refuse(command: list[str], *, text: bool = False) -> subprocess.CompletedProcess:
    """Run one git command; a timeout refuses the grade and names the command that was slow."""
    try:
        return subprocess.run(
            command, capture_output=True, text=text, timeout=_GIT_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired as exc:
        from bathos.parity.grader import ParityGradeError

        raise ParityGradeError(
            f"{shlex.join(command)} did not finish within {_GIT_TIMEOUT_S} s, so the "
            "implementation's tracked files could not be listed. Run the command yourself to see "
            "why it is slow, then grade again."
        ) from exc


def _collect_impl_file_hashes(
    *,
    declaration: Mapping[str, Any],
    decl_path: Path | None,
    impl_rev: str,
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    excluded_run_ids: set[str] | None = None,
) -> set[str]:
    hashes: set[str] = set()
    impl_name = str((declaration.get("implementation") or {}).get("name", "")).strip()
    impl_pkg_norm = impl_name.replace("-", "_")

    # 1. Tracked files in implementation checkout
    if decl_path is not None:
        try:
            top = _git_or_refuse(
                ["git", "-C", str(decl_path.parent), "rev-parse", "--show-toplevel"], text=True
            )
            if top.returncode == 0 and top.stdout.strip():
                repo_root = Path(top.stdout.strip()).resolve()
                ls = _git_or_refuse(["git", "-C", str(repo_root), "ls-files", "-z"])
                if ls.returncode == 0:
                    for raw_rel in ls.stdout.split(b"\x00"):
                        if not raw_rel:
                            continue
                        rel = raw_rel.decode("utf-8", errors="ignore")
                        if not rel.endswith(".py"):
                            continue
                        fp = repo_root / rel
                        if fp.is_file():
                            hashes.add(hashlib.sha256(fp.read_bytes()).hexdigest())
        except OSError:
            pass

    # 2. Hashes from evidence runs' loaded_files and compared_calls
    skip = excluded_run_ids or set()
    for rid in runs_by_id:
        if rid in skip:
            continue
        try:
            lf = load_loaded_files(store.root, rid)
        except (ExitShimError, ValueError, OSError):
            lf = None
        if isinstance(lf, Mapping):
            for mod in lf.get("modules", ()) or ():
                if not isinstance(mod, Mapping):
                    continue
                mname = str(mod.get("module", ""))
                sha = str(mod.get("sha256", ""))
                if (
                    len(sha) == 64
                    and impl_pkg_norm
                    and (mname == impl_pkg_norm or mname.startswith(impl_pkg_norm + "."))
                ):
                    hashes.add(sha)

    for mlist in manifests_by_cell.values():
        for m in mlist:
            if str(m.get("run_id", "")) in skip:
                continue
            for cc in m.get("compared_calls", ()) or ():
                if isinstance(cc, Mapping) and cc.get("side") == "ours":
                    ent = cc.get("entry")
                    if isinstance(ent, Mapping):
                        fsha = str(ent.get("file_sha256", ""))
                        if len(fsha) == 64:
                            hashes.add(fsha)
    _ = impl_rev
    return hashes


def _collect_impl_output_shas(
    *,
    runs_by_id: Mapping[str, Run],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    excluded_run_ids: set[str] | None = None,
) -> set[str]:
    out_shas: set[str] = set()
    skip = excluded_run_ids or set()
    for mlist in manifests_by_cell.values():
        for m in mlist:
            if str(m.get("run_id", "")) in skip:
                continue
            bsha = m.get("ours_bundle_sha256")
            if isinstance(bsha, str) and len(bsha) == 64:
                out_shas.add(bsha.lower())
            oarr = m.get("ours_arrays")
            if isinstance(oarr, Mapping):
                for meta in oarr.values():
                    if isinstance(meta, Mapping) and isinstance(meta.get("canonical_digest"), str):
                        out_shas.add(meta["canonical_digest"].lower())
    for rid, run in runs_by_id.items():
        if rid in skip or run is None:
            continue
        oh = getattr(run, "output_hashes", None)
        if isinstance(oh, Mapping):
            for v in oh.values():
                if isinstance(v, str) and len(v) == 64:
                    out_shas.add(v.lower())
    return out_shas


def _is_reference_only_run(
    *,
    run: Run | None,
    store: ParityStore,
    impl_file_hashes: set[str],
    impl_output_shas: set[str],
    impl_run_ids: frozenset[str] | set[str] = frozenset(),
) -> tuple[bool, str]:
    if run is None:
        return False, "run_missing"
    if run.status != "completed":
        return False, f"run_not_completed:{run.status}"
    try:
        lf = load_loaded_files(store.root, run.id)
    except (ExitShimError, ValueError, OSError) as exc:
        return False, f"no_loaded_files:{exc}"

    if lf.get("coverage") == "none":
        return False, "loaded_files_coverage_none"
    if int(lf.get("unreadable_records") or 0) > 0:
        return False, "loaded_files_unreadable_records"
    modules = lf.get("modules")
    if not isinstance(modules, list) or not modules:
        return False, "loaded_files_empty_modules"

    for mod in modules:
        if not isinstance(mod, Mapping):
            continue
        sha = str(mod.get("sha256", "")).strip().lower()
        if sha in impl_file_hashes:
            return False, f"loaded_impl_file_hash:{mod.get('module')}:{sha[:12]}"

    # Check inputs do not come from implementation outputs
    meta = _parse_meta(getattr(run, "metadata", None))
    inp_shas = set()
    for k in ("input_sha256", "input_shas", "inputs"):
        raw = meta.get(k)
        if isinstance(raw, str) and len(raw) == 64:
            inp_shas.add(raw.lower())
        elif isinstance(raw, list):
            for x in raw:
                if isinstance(x, str) and len(x) == 64:
                    inp_shas.add(x.lower())
    if inp_shas & impl_output_shas:
        return False, "input_from_impl_output"
    parent_id = getattr(run, "parent_run_id", None)
    if parent_id and str(parent_id) in impl_run_ids:
        return False, "parent_is_impl_run"
    return True, "ok"


def _parse_meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except (ValueError, TypeError):
            return {}
    return {}


def _lookup_run(
    run_id: str,
    *,
    all_runs_by_id: Mapping[str, Run],
    catalog_dir: Path | None,
) -> Run | None:
    if run_id in all_runs_by_id:
        return all_runs_by_id[run_id]
    if catalog_dir is not None and catalog_dir.exists():
        try:
            from bathos.query import get_run

            return get_run(
                run_id, catalog_dir=catalog_dir, allow_cool_fallback=True, include_superseded=True
            )
        except Exception:
            return None
    return None


def _entry_anchor_time(
    entry_id: str,
    *,
    grade_context: GradeContext,
    baseline_sha: str | None,
    baseline_decl: Mapping[str, Any] | None,
    decl_sha: str,
    store: ParityStore,
) -> datetime | None:
    """Earliest ledger declaration timestamp where *entry_id* appeared."""
    decl_entries = [
        e
        for e in grade_context.ledger_entries
        if e.kind == KIND_DECLARATION and e.record_id == grade_context.record_id
    ]
    if not decl_entries:
        return None
    if entry_id.startswith("first:"):
        if baseline_sha is not None:
            for e in decl_entries:
                if e.declaration_sha256 == baseline_sha:
                    return _aware(e.appended_at)
        return _aware(decl_entries[0].appended_at)
    seen_baseline = baseline_sha is None
    for e in decl_entries:
        if e.declaration_sha256 == baseline_sha:
            seen_baseline = True
            continue
        if not seen_baseline:
            continue
        if e.declaration_sha256 == decl_sha:
            return _aware(e.appended_at)
        if baseline_decl is not None and store.has(e.declaration_sha256):
            try:
                d_obj = tomllib.loads(store.get_bytes(e.declaration_sha256).decode("utf-8"))
                if any(
                    ent.entry_id == entry_id
                    for ent in classify_declaration_diff(baseline_decl, d_obj)
                ):
                    return _aware(e.appended_at)
            except Exception:
                return _aware(e.appended_at)
    return _aware(decl_entries[-1].appended_at)


# ---------------------------------------------------------------------------
# Route V Evaluators
# ---------------------------------------------------------------------------


def _evaluate_route_v_tolerance(
    entry: AmendmentEntry,
    *,
    declaration: Mapping[str, Any],
    registered_decl: Mapping[str, Any] | None,
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    catalog_dir: Path | None,
    impl_file_hashes: set[str],
    impl_output_shas: set[str],
    impl_run_ids: frozenset[str],
    entry_ts: datetime | None,
) -> AmendmentEntry:
    tol_id = str(entry.evidence.get("tol_id") or "")
    tol = next(
        (
            t
            for t in declaration.get("tolerance", ()) or ()
            if isinstance(t, Mapping) and str(t.get("id", "")) == tol_id
        ),
        None,
    )
    if tol is None or str(tol.get("basis", "")) != "decomposition_floor":
        return entry

    # Determine base allowed floor_multiple: registered value or standard 4.0
    base_allowed_fm = STANDARD_FLOOR_MULTIPLE
    if registered_decl is not None:
        reg_tol = next(
            (
                t
                for t in registered_decl.get("tolerance", ()) or ()
                if isinstance(t, Mapping) and str(t.get("id", "")) == tol_id
            ),
            None,
        )
        if reg_tol is not None and _is_num(reg_tol.get("floor_multiple")):
            base_allowed_fm = float(reg_tol["floor_multiple"])

    tol_fm = (
        float(tol["floor_multiple"])
        if _is_num(tol.get("floor_multiple"))
        else STANDARD_FLOOR_MULTIPLE
    )
    # Check per-use floor_multiple per scope cell; never allow removing registered use.floor_multiple
    # or mismatching across multiple uses in scope (P2-2).
    eff_fm = tol_fm
    violated_fm: tuple[float, float] | None = None
    for cid in entry.scope_cell_ids:
        pc = next(
            (
                p
                for p in declaration.get("cell_plan", ()) or ()
                if isinstance(p, Mapping) and _cell_id_for_plan(p) == cid
            ),
            None,
        )
        if pc is None:
            continue
        use_id_s = str(pc.get("use_id", ""))
        u = next(
            (
                uu
                for uu in declaration.get("use", ()) or ()
                if isinstance(uu, Mapping) and str(uu.get("id", "")) == use_id_s
            ),
            None,
        )
        cell_eff_fm = (
            max(tol_fm, float(u["floor_multiple"]))
            if u is not None and _is_num(u.get("floor_multiple"))
            else tol_fm
        )
        eff_fm = max(eff_fm, cell_eff_fm)
        cell_allowed_fm = base_allowed_fm
        if registered_decl is not None:
            reg_u = next(
                (
                    ru
                    for ru in registered_decl.get("use", ()) or ()
                    if isinstance(ru, Mapping) and str(ru.get("id", "")) == use_id_s
                ),
                None,
            )
            if reg_u is not None and _is_num(reg_u.get("floor_multiple")):
                cell_allowed_fm = float(reg_u["floor_multiple"])
        if cell_eff_fm > cell_allowed_fm + 1e-12:
            violated_fm = (cell_eff_fm, cell_allowed_fm)
            break

    if violated_fm is None and eff_fm > base_allowed_fm + 1e-12:
        violated_fm = (eff_fm, base_allowed_fm)

    if violated_fm is not None:
        bad_eff, bad_allowed = violated_fm
        return AmendmentEntry(
            entry_id=entry.entry_id,
            kind=entry.kind,
            route=None,
            status="uncleared",
            from_baseline_diff=entry.from_baseline_diff,
            scope_cell_ids=entry.scope_cell_ids,
            record_level=entry.record_level,
            detail=f"{entry.detail}; floor_multiple {bad_eff} exceeds allowed {bad_allowed}",
            evidence={
                **entry.evidence,
                "floor_multiple": bad_eff,
                "allowed_floor_multiple": bad_allowed,
            },
        )

    be = tol.get("basis_evidence")
    if not isinstance(be, Mapping):
        return entry
    dump_sha = str(be.get("dump_sha256") or "").strip().lower()
    if not dump_sha:
        return entry

    basis_rid = str(be.get("run_id") or "").strip()
    if basis_rid:
        b_run = _lookup_run(basis_rid, all_runs_by_id=all_runs_by_id, catalog_dir=catalog_dir)
        if b_run is None or b_run.status != "completed":
            return entry
        if entry_ts is not None and not started_after(b_run, entry_ts):
            return entry
        ok_ref, ref_reason = _is_reference_only_run(
            run=b_run,
            store=store,
            impl_file_hashes=impl_file_hashes,
            impl_output_shas=impl_output_shas,
            impl_run_ids=impl_run_ids,
        )
        if not ok_ref:
            return AmendmentEntry(
                entry_id=entry.entry_id,
                kind=entry.kind,
                route=entry.route,
                status="uncleared",
                from_baseline_diff=entry.from_baseline_diff,
                scope_cell_ids=entry.scope_cell_ids,
                record_level=entry.record_level,
                detail=f"{entry.detail}; basis run not reference-only ({ref_reason})",
                evidence=entry.evidence,
            )

    case_arg = (
        str(be["case"]).strip() if isinstance(be.get("case"), str) and be["case"].strip() else None
    )
    raw_sp = be.get("stem_pairs")
    stem_pairs = (
        [(str(p[0]), str(p[1])) for p in raw_sp if isinstance(p, Sequence) and len(p) == 2]
        if isinstance(raw_sp, Sequence) and not isinstance(raw_sp, (str, bytes))
        else None
    )
    try:
        floor = compute_sealed_dump_floor(store, dump_sha, case=case_arg, stem_pairs=stem_pairs)
    except SealedDumpError:
        return entry

    dtype_raw = str(tol.get("dtype", "float32")).strip().lower()
    eps_dtype = _FLOAT_EPS.get(dtype_raw, 2.0**-23)
    floor_atol = float(floor["floor_atol"])
    floor_rtol = float(floor["floor_rtol"])
    max_atol = eff_fm * max(floor_atol, eps_dtype)
    max_rtol = eff_fm * max(floor_rtol, eps_dtype)
    atol = float(tol.get("atol", 0.0))
    rtol = float(tol.get("rtol", 0.0))
    if atol <= max_atol + 1e-18 and rtol <= max_rtol + 1e-18:
        return AmendmentEntry(
            entry_id=entry.entry_id,
            kind=entry.kind,
            route=ROUTE_V,
            status="cleared",
            from_baseline_diff=entry.from_baseline_diff,
            scope_cell_ids=entry.scope_cell_ids,
            record_level=entry.record_level,
            detail=f"re-derived by decomposition_floor at floor_multiple={eff_fm}",
            evidence={
                "procedure": "decomposition_floor",
                "dump_sha256": dump_sha,
                "floor_atol": floor_atol,
                "floor_rtol": floor_rtol,
                "floor_multiple": eff_fm,
            },
        )
    return entry


def _evaluate_route_v_repro_floor(
    entry: AmendmentEntry,
    *,
    declaration: Mapping[str, Any],
    registered_decl: Mapping[str, Any] | None,
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    catalog_dir: Path | None,
    impl_file_hashes: set[str],
    impl_output_shas: set[str],
    impl_run_ids: frozenset[str],
    decl_path: Path | None = None,
    prefer_cas_metrics: bool = False,
) -> AmendmentEntry:
    """Recompute ``reference_repro_floor`` between two independent reference-only runs on registered inputs."""
    use_id = str(entry.evidence.get("use_id") or "")
    use_obj = next(
        (
            u
            for u in declaration.get("use", ()) or ()
            if isinstance(u, Mapping) and str(u.get("id", "")) == use_id
        ),
        None,
    )
    if use_obj is None:
        return entry

    repro_cfg = use_obj.get("reference_repro_floor")
    if not isinstance(repro_cfg, Mapping):
        repro_cfg = (
            use_obj.get("basis_evidence")
            if isinstance(use_obj.get("basis_evidence"), Mapping)
            else None
        )
    if not isinstance(repro_cfg, Mapping):
        return entry
    run_ids = repro_cfg.get("run_ids")
    if not isinstance(run_ids, Sequence) or isinstance(run_ids, (str, bytes)) or len(run_ids) != 2:
        return entry
    rid_a, rid_b = str(run_ids[0]).strip(), str(run_ids[1]).strip()
    if not rid_a or not rid_b or rid_a == rid_b:
        return entry

    for rid in (rid_a, rid_b):
        r_obj = _lookup_run(rid, all_runs_by_id=all_runs_by_id, catalog_dir=catalog_dir)
        ok_ref, _reason = _is_reference_only_run(
            run=r_obj,
            store=store,
            impl_file_hashes=impl_file_hashes,
            impl_output_shas=impl_output_shas,
            impl_run_ids=impl_run_ids,
        )
        if not ok_ref:
            return entry

    # Load cell manifests for rid_a and rid_b on the registered corpus/inputs
    from bathos.parity.evidence import load_cell_evidence_for_record

    record_id = str((declaration.get("parity") or {}).get("record_id", ""))
    all_manifests = load_cell_evidence_for_record(store, record_id)
    man_a = [
        m
        for m in all_manifests
        if str(m.get("run_id", "")) == rid_a and str(m.get("cell_id", "")) in entry.scope_cell_ids
    ]
    man_b = [
        m
        for m in all_manifests
        if str(m.get("run_id", "")) == rid_b and str(m.get("cell_id", "")) in entry.scope_cell_ids
    ]
    if not man_a or not man_b:
        return entry

    # Verify runs ran on registered inputs (not held-out inputs!)
    holdout_pool = set(
        str(x) for x in ((registered_decl or {}).get("holdout") or {}).get("pool", ()) or ()
    )
    dec_fn = resolve_decision_fn(
        use_obj.get("decision_function") or use_obj.get("decision_fn"),
        record_root=(decl_path.parent if decl_path is not None else None),
        store=store,
        prefer_cas_metrics=prefer_cas_metrics,
    )

    def _decode_manifest_refs(mans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for m in mans:
            raw_pi = m.get("per_input")
            if not isinstance(raw_pi, Mapping):
                continue
            npz_map: dict[str, np.ndarray] = {}
            bundle_sha = m.get("reference_bundle_sha256")
            if isinstance(bundle_sha, str) and bundle_sha.strip():
                with np.load(
                    io.BytesIO(store.get_bytes(bundle_sha.strip())), allow_pickle=False
                ) as z:
                    npz_map = {k: np.asarray(z[k]) for k in sorted(z.files)}
            for inp_k, rec in raw_pi.items():
                if not isinstance(rec, Mapping):
                    out[str(inp_k)] = rec
                    continue
                ref_side = rec.get("reference")
                if (
                    isinstance(ref_side, Mapping)
                    and isinstance(ref_side.get("arrays"), Mapping)
                    and npz_map
                ):
                    arr_meta = ref_side["arrays"]
                    extracted: dict[str, Any] = {}
                    for aname, meta in arr_meta.items():
                        mname = str((meta or {}).get("member_name") or "").strip()
                        mkey = mname[:-4] if mname.endswith(".npy") else mname
                        if mkey and mkey in npz_map:
                            extracted[str(aname)] = npz_map[mkey]
                    if extracted:
                        out[str(inp_k)] = (
                            extracted[next(iter(extracted))] if len(extracted) == 1 else extracted
                        )
                        continue
                if ref_side is not None:
                    out[str(inp_k)] = ref_side
        return out

    pi_a = _decode_manifest_refs(man_a)
    pi_b = _decode_manifest_refs(man_b)
    common_inputs = sorted(set(pi_a) & set(pi_b))
    if not common_inputs or (holdout_pool and (set(common_inputs) & holdout_pool)):
        return entry

    if str(use_obj.get("parity_kind")) == "behavioural" and _is_num(use_obj.get("threshold")):
        agree = 0
        df_spec = use_obj.get("decision_function") or use_obj.get("decision_fn")
        try:
            if df_spec is not None and dec_fn is None:
                raise DecisionFunctionResolutionError(
                    f"decision_function {df_spec!r} is unresolvable"
                )
            for inp in common_inputs:
                val_a = pi_a[inp]
                val_b = pi_b[inp]
                if dec_fn is None:
                    return entry
                try:
                    if decisions_equal(dec_fn(val_a), dec_fn(val_b)):
                        agree += 1
                except DecisionFunctionResolutionError:
                    raise
                except Exception as exc:
                    raise DecisionFunctionResolutionError(
                        f"decision_function {df_spec!r} raised during evaluation"
                    ) from exc
        except DecisionFunctionResolutionError:
            return entry
        repro_rate = agree / len(common_inputs)
        new_thr = float(use_obj["threshold"])
        if new_thr >= repro_rate - 1e-12:
            return AmendmentEntry(
                entry_id=entry.entry_id,
                kind=entry.kind,
                route=ROUTE_V,
                status="cleared",
                from_baseline_diff=entry.from_baseline_diff,
                scope_cell_ids=entry.scope_cell_ids,
                record_level=entry.record_level,
                detail=f"re-derived by reference_repro_floor (repro_rate={repro_rate:.4f})",
                evidence={
                    "procedure": "reference_repro_floor",
                    "run_ids": [rid_a, rid_b],
                    "repro_rate": repro_rate,
                },
            )
    return entry


# ---------------------------------------------------------------------------
# Route P Evaluator
# ---------------------------------------------------------------------------


def _bears_on_matches(bears_on: Sequence[Any], candidates: set[str]) -> bool:
    return any(isinstance(b, str) and b.strip() in candidates for b in bears_on)


def _meta_pool_inputs(meta: Mapping[str, Any], pool_set: set[str]) -> set[str]:
    """Return all held-out pool item digests present in *meta*."""
    found: set[str] = set()
    for key in ("heldout_inputs", "input_sha256", "inputs"):
        raw = meta.get(key)
        if isinstance(raw, list):
            for x in raw:
                if str(x) in pool_set:
                    found.add(str(x))
        elif isinstance(raw, str) and raw in pool_set:
            found.add(raw)
    return found


def _evaluate_route_p_entry(
    entry: AmendmentEntry,
    *,
    candidates: set[str],
    entry_ts: datetime | None,
    declaration: Mapping[str, Any],
    anchor_decl: Mapping[str, Any] | None,
    evaluated_cells: Sequence[Mapping[str, Any]],
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    unfiltered_manifest_run_ids: frozenset[str],
    registered_exploratory_cell_ids: frozenset[str] | None,
    expected_slug_norm: str,
    catalog_dir: Path | None,
    judgement_mark: str | None,
    impl_file_hashes: set[str],
    impl_output_shas: set[str],
    impl_run_ids: frozenset[str],
    evidence_run_ids: Sequence[str] | None,
    nc_run_ids_by_control: Mapping[str, str],
    portable_context: Any = None,
    stored_result: Mapping[str, Any] | None = None,
    replay: bool = False,
) -> tuple[AmendmentEntry, dict[str, str], dict[str, str], str | None]:
    """Evaluate Route P for one entry (§3.17.5).

    Returns ``(updated_entry, obs_states, ref_reexec_states, union_error)``.
    """
    obs_states: dict[str, str] = {}
    reexec_states: dict[str, str] = {}
    if str((declaration.get("parity") or {}).get("mode", "")) != "confirmatory":
        return entry, obs_states, reexec_states, None

    am = declaration.get("amendment")
    if (
        not isinstance(am, Mapping)
        or not str(am.get("judgement_id", "")).strip()
        or judgement_mark is None
    ):
        return entry, obs_states, reexec_states, None
    am_jid = str(am["judgement_id"]).strip()
    try:
        am_rec = validate_recorded_judgement_without_actor_check(
            store.root, am_jid, "amend", up_to=judgement_mark
        )
    except JudgementError:
        return entry, obs_states, reexec_states, None

    # 1. Bound reference-only observation(s) in amend.evidence
    ev_items = am_rec.amend.get("evidence", ()) or ()
    matched_obs_ids: list[str] = []
    for item in ev_items:
        if not isinstance(item, Mapping):
            continue
        bo = item.get("bears_on")
        if (
            isinstance(bo, Sequence)
            and not isinstance(bo, (str, bytes))
            and _bears_on_matches(bo, candidates)
        ):
            oid = str(item.get("observation_id", "")).strip()
            if oid:
                matched_obs_ids.append(oid)
    if not matched_obs_ids:
        return entry, obs_states, reexec_states, None

    valid_obs_runs: dict[str, str] = {}
    replay_obs_valid = False
    for oid in matched_obs_ids:
        obs = None
        if catalog_dir is not None:
            try:
                obs = get_observation(oid, catalog_dir=catalog_dir)
            except Exception:
                obs = None
        elif replay and portable_context is not None and isinstance(stored_result, Mapping):
            saved_states = (stored_result.get("grade_inputs") or {}).get(
                "route_p_observation_states", {}
            )
            if isinstance(saved_states, Mapping) and oid in saved_states:
                st = str(saved_states[oid])
                obs_states[oid] = st
                if st != "refuted":
                    replay_obs_valid = True
                continue
        if obs is None:
            obs_states[oid] = "missing"
            continue
        obs_states[oid] = obs.status
        if obs.status == "refuted":
            continue
        # Reject run-less / locator-only observation (NC8)
        if not obs.run_id:
            continue
        obs_run = _lookup_run(obs.run_id, all_runs_by_id=all_runs_by_id, catalog_dir=catalog_dir)
        ok_ref, _why = _is_reference_only_run(
            run=obs_run,
            store=store,
            impl_file_hashes=impl_file_hashes,
            impl_output_shas=impl_output_shas,
            impl_run_ids=impl_run_ids,
        )
        if ok_ref:
            valid_obs_runs[oid] = obs.run_id

    if not valid_obs_runs and not replay_obs_valid:
        return entry, obs_states, reexec_states, None

    # 2. Anchored [holdout] block (NC10b)
    holdout = (anchor_decl or {}).get("holdout")
    if not isinstance(holdout, Mapping):
        return entry, obs_states, reexec_states, None
    pool = holdout.get("pool")
    permutation = holdout.get("permutation")
    floor = holdout.get("floor")
    if (
        not isinstance(pool, Sequence)
        or isinstance(pool, (str, bytes))
        or not pool
        or not (isinstance(permutation, (str, Sequence)) and permutation)
        or isinstance(floor, bool)
        or not isinstance(floor, int)
        or floor < 1
    ):
        return entry, obs_states, reexec_states, None
    pool_set = {str(x) for x in pool}

    # 3. Confirmation runs & reference-only held-out re-executions (NC10, §3.17.5 bullet 4)
    in_scope_cells = [
        c for c in evaluated_cells if str(c.get("cell_id", "")) in entry.scope_cell_ids
    ]
    if not in_scope_cells:
        in_scope_cells = [c for c in evaluated_cells]
    is_bitwise_only = bool(in_scope_cells) and all(
        c.get("declared_kind") == "bitwise" for c in in_scope_cells
    )
    min_floor = max(1, floor) if is_bitwise_only else max(2, floor)

    candidate_runs: dict[str, Run] = {}
    for src_map in (clock_runs_by_id, all_runs_by_id):
        for rid_k, r_obj in src_map.items():
            if r_obj is not None:
                candidate_runs[str(rid_k)] = r_obj
    if catalog_dir is not None and catalog_dir.exists():
        try:
            from bathos.query import list_runs

            for r_obj in list_runs(
                catalog_dir, project=expected_slug_norm, status="completed", limit=10_000
            ):
                if r_obj is not None and r_obj.id not in candidate_runs:
                    candidate_runs[r_obj.id] = r_obj
        except Exception as exc:
            _LOG.debug("Failed to list runs from catalog %s: %s", catalog_dir, exc)

    conf_runs: list[Run] = []
    ref_reexec_rids: set[str] = set()
    unknown_order_rids: set[str] = set()
    valid_ref_reexec = False
    for run in candidate_runs.values():
        if run.project_slug.strip().lower() != expected_slug_norm or run.status != "completed":
            continue
        meta = _parse_meta(getattr(run, "metadata", None))
        conf_of = str(meta.get("confirmation_of", "")).strip()
        repro_obs = str(meta.get("reproduces_observation", "")).strip()
        # Only a tagged run is asked: asking reports an order that cannot be established.
        tagged = conf_of in candidates or repro_obs in valid_obs_runs
        is_post_entry = tagged and (entry_ts is None or started_after(run, entry_ts))
        if is_post_entry is None:
            # Neither confirmation nor an outside use of held-out inputs: the note holds it.
            unknown_order_rids.add(run.id)
        if conf_of in candidates and is_post_entry and "reproduced" not in meta and not repro_obs:
            conf_runs.append(run)

        if (
            is_post_entry
            and (repro_obs in valid_obs_runs or conf_of in candidates)
            and ("reproduced" in meta or repro_obs in valid_obs_runs)
        ):
            ok_reexec_ref, why_re = _is_reference_only_run(
                run=run,
                store=store,
                impl_file_hashes=impl_file_hashes,
                impl_output_shas=impl_output_shas,
                impl_run_ids=impl_run_ids,
            )
            if not ok_reexec_ref:
                if repro_obs in valid_obs_runs:
                    reexec_states[run.id] = f"invalid_ref:{why_re}"
                continue
            src_obs_rid = valid_obs_runs.get(repro_obs)
            if src_obs_rid and run.id == src_obs_rid:
                reexec_states[run.id] = "same_run_as_observation"
                continue
            ref_reexec_rids.add(run.id)
            rr_pool = _meta_pool_inputs(meta, pool_set)
            if meta.get("reproduced") is True and len(rr_pool) >= min_floor:
                reexec_states[run.id] = "reproduced"
                valid_ref_reexec = True
            elif meta.get("reproduced") is False:
                reexec_states[run.id] = "not_reproduced"
            elif len(rr_pool) < min_floor:
                reexec_states[run.id] = "insufficient_heldout_inputs"
            else:
                reexec_states[run.id] = "reproduced_unverified"

    if replay and portable_context is not None and isinstance(stored_result, Mapping):
        saved_reexec = (stored_result.get("grade_inputs") or {}).get(
            "route_p_ref_reexec_states", {}
        )
        if isinstance(saved_reexec, Mapping):
            for rr_id, rr_st in saved_reexec.items():
                reexec_states[str(rr_id)] = str(rr_st)
                if str(rr_st) == "reproduced":
                    valid_ref_reexec = True

    conf_rids = {r.id for r in conf_runs}
    exempt_pool_rids = conf_rids | ref_reexec_rids | unknown_order_rids

    # Verify no pool input appeared among any non-confirmation recorded run
    for cid_m, mlist in manifests_by_cell.items():
        _ = cid_m
        for m in mlist:
            m_rid = str(m.get("run_id", ""))
            if m_rid in exempt_pool_rids:
                continue
            inp = m.get("input_sha256")
            if isinstance(inp, Mapping):
                for side in ("ours", "reference"):
                    for s in inp.get(side, ()) or ():
                        if str(s) in pool_set:
                            return entry, obs_states, reexec_states, None
    for run in clock_runs_by_id.values():
        if run is None or run.id in exempt_pool_rids:
            continue
        rmeta = _parse_meta(getattr(run, "metadata", None))
        if _meta_pool_inputs(rmeta, pool_set):
            return entry, obs_states, reexec_states, None

    if unknown_order_rids:
        # Whether this entry is cleared cannot be told: see the cells below.
        evidence = {**entry.evidence, "order_unknown_runs": sorted(unknown_order_rids)}
        entry = dataclasses.replace(entry, evidence=evidence)

    if not conf_runs:
        return entry, obs_states, reexec_states, None

    # 4. Union check (NC11): confirmation cannot be graded on held-out inputs only!
    if evidence_run_ids is not None:
        ev_set = {str(r) for r in evidence_run_ids}
        has_conf_in_filter = bool(ev_set & conf_rids)
        non_conf_in_filter = ev_set - conf_rids
        if has_conf_in_filter:
            # Check unfiltered manifest runs so single-cell confirmation-only filters fail loudly (P1-1)
            filtered_manifest_rids = {
                str(m.get("run_id", "")) for mlist in manifests_by_cell.values() for m in mlist
            }
            all_manifest_rids = unfiltered_manifest_run_ids or filtered_manifest_rids
            existing_non_conf = all_manifest_rids - conf_rids
            if not non_conf_in_filter and existing_non_conf:
                return (
                    entry,
                    obs_states,
                    reexec_states,
                    "Route P confirmation cannot be graded on held-out inputs only: union of registered and held-out inputs is required",
                )
            for c in evaluated_cells:
                if c.get("verdict") == "not_run":
                    return (
                        entry,
                        obs_states,
                        reexec_states,
                        "Route P confirmation cannot be graded on held-out inputs only: union of registered and held-out inputs is required",
                    )

    if not valid_ref_reexec:
        return entry, obs_states, reexec_states, None

    # Every in-scope counted cell must have confirmation manifests run & >= min_floor held-out inputs
    badge_min = str(
        (declaration.get("parity") or {}).get("badge_min_tier", STANDARD_BADGE_MIN_TIER)
    )
    min_rank = DATA_TIER_RANK.get(badge_min, 2)
    counted_cells = [
        c
        for c in evaluated_cells
        if DATA_TIER_RANK.get(str(c.get("data_tier", "toy")), 0) >= min_rank
        and not (
            (str(c.get("cell_id", "")) in registered_exploratory_cell_ids)
            if registered_exploratory_cell_ids is not None
            else (bool(c.get("exploratory", False)) and anchor_decl is not None)
        )
    ]
    if any(
        c.get("verdict") in ("fail", "not_run", "inconclusive", "contested")
        for c in counted_cells
        if str(c.get("cell_id")) not in entry.scope_cell_ids
    ):
        return entry, obs_states, reexec_states, None

    for sc in in_scope_cells:
        sc_cid = str(sc.get("cell_id", ""))
        sc_use = str(sc.get("use_id", ""))
        same_use_cids = {
            str(c.get("cell_id", "")) for c in evaluated_cells if str(c.get("use_id", "")) == sc_use
        }
        sc_manifests = [
            m for m in manifests_by_cell.get(sc_cid, ()) if str(m.get("run_id", "")) in conf_rids
        ]
        if not sc_manifests and sc.get("pooling_rule") == "per_input":
            # Corpus cell: held-out inputs form a separate confirmation cell of the same use (§3.4, §3.17.5)
            sc_manifests = [
                m
                for alt_cid in same_use_cids
                for m in manifests_by_cell.get(alt_cid, ())
                if str(m.get("run_id", "")) in conf_rids
            ]
        if not sc_manifests:
            return entry, obs_states, reexec_states, None
        # Count distinct verified held-out pool inputs actually run in confirmation manifests / metadata (P1-3a)
        run_pool_items: set[str] = set()
        for m in sc_manifests:
            m_rid = str(m.get("run_id", ""))
            r_obj = candidate_runs.get(m_rid)
            rmeta = _parse_meta(getattr(r_obj, "metadata", None)) if r_obj is not None else {}
            hi_list = rmeta.get("heldout_inputs")
            if isinstance(hi_list, list) and hi_list:
                for x in hi_list:
                    if str(x) in pool_set:
                        run_pool_items.add(str(x))
            else:
                inp = m.get("input_sha256")
                if isinstance(inp, Mapping):
                    for side in ("ours", "reference"):
                        for s in inp.get(side, ()) or ():
                            if str(s) in pool_set:
                                run_pool_items.add(str(s))
                pi_map = m.get("per_input")
                if isinstance(pi_map, Mapping):
                    for pk in pi_map:
                        if str(pk) in pool_set:
                            run_pool_items.add(str(pk))
        if len(run_pool_items) < min_floor:
            return entry, obs_states, reexec_states, None
        # Also verify non-confirmation failure didn't occur on an unrelated flaw (unless it's a deviation cell whose only fail flag is deviation_declared_after_results, or a diagnostic bug_compatible cell)
        flags = set(sc.get("flags", ()))
        bad_flags = flags - {"deviation_declared_after_results", "ordering_other_version"}
        if entry.kind == "deviation":
            bad_flags.discard("kind_shortfall")
        is_diag_repro = bool(sc.get("reproduces_defect")) and sc.get("verdict") == "fail"
        if (
            sc.get("verdict") in ("inconclusive", "contested", "not_run")
            or (
                sc.get("verdict") == "fail"
                and "deviation_declared_after_results" not in flags
                and not is_diag_repro
            )
            or (
                bad_flags
                & {"digest_mismatch", "fixture_mismatch", "invariant_fail", "kind_shortfall"}
            )
        ):
            return entry, obs_states, reexec_states, None

    if entry.kind == "negative_control":
        nc_ok, _nc_rids = _verify_nc_rerun_after_ts(
            entry=entry,
            declaration=declaration,
            evaluated_cells=evaluated_cells,
            store=store,
            all_runs_by_id=all_runs_by_id,
            clock_runs_by_id=clock_runs_by_id,
            catalog_dir=catalog_dir,
            entry_ts=entry_ts,
            record_id=str((declaration.get("parity") or {}).get("record_id", "")),
            amend_actor=None,
            nc_run_ids_by_control=nc_run_ids_by_control,
        )
        if not nc_ok:
            return entry, obs_states, reexec_states, None

    return (
        AmendmentEntry(
            entry_id=entry.entry_id,
            kind=entry.kind,
            route=ROUTE_P,
            status="cleared",
            from_baseline_diff=entry.from_baseline_diff,
            scope_cell_ids=entry.scope_cell_ids,
            record_level=entry.record_level,
            detail=f"confirmed on held-out inputs with reference-only observation(s) {sorted(obs_states)}",
            evidence={
                "observation_ids": sorted(obs_states),
                "confirmation_run_ids": sorted(conf_rids),
                "ref_reexec_run_ids": sorted(
                    k for k, v in reexec_states.items() if v == "reproduced"
                ),
            },
        ),
        obs_states,
        reexec_states,
        None,
    )


# ---------------------------------------------------------------------------
# Route R Evaluator
# ---------------------------------------------------------------------------


def _evaluate_route_r_entry(
    entry: AmendmentEntry,
    *,
    has_other_post_baseline_changes: bool,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    runs_by_id: Mapping[str, Run],
    entry_ts: datetime | None,
) -> AmendmentEntry:
    if has_other_post_baseline_changes:
        return entry

    badge_min = str(
        (declaration.get("parity") or {}).get("badge_min_tier", STANDARD_BADGE_MIN_TIER)
    )
    min_rank = DATA_TIER_RANK.get(badge_min, 2)
    counted = [
        c
        for c in evaluated_cells
        if DATA_TIER_RANK.get(str(c.get("data_tier", "toy")), 0) >= min_rank
        and not bool(c.get("exploratory", False))
    ]
    if not counted:
        return entry

    for c in counted:
        v = c.get("verdict")
        if v in ("waived", "not_covered"):
            continue
        if v not in ("pass", "declared_deviation"):
            return entry
        if any(str(ov).startswith("stale(reference") for ov in c.get("overlays", ())):
            return entry
        sup = {str(x) for x in c.get("superseded_run_ids", ()) or ()}
        ev_rids = [str(r) for r in c.get("evidence_run_ids", ()) or () if str(r) not in sup]
        if not ev_rids:
            return entry
        # Every in-scope cell needs at least one evidence run started at or after the pin change
        has_post_change = False
        for rid in ev_rids:
            r_obj = runs_by_id.get(rid)
            if (
                r_obj is not None
                and r_obj.status == "completed"
                and (entry_ts is None or started_after(r_obj, entry_ts))
            ):
                has_post_change = True
                break
        if not has_post_change:
            return entry

    return AmendmentEntry(
        entry_id=entry.entry_id,
        kind=entry.kind,
        route=ROUTE_R,
        status="cleared",
        from_baseline_diff=entry.from_baseline_diff,
        scope_cell_ids=entry.scope_cell_ids,
        record_level=entry.record_level,
        detail="re-run under unchanged criteria citing new reference pin",
        evidence=entry.evidence,
    )


# ---------------------------------------------------------------------------
# Main G26 Evaluator
# ---------------------------------------------------------------------------


def _post_results_discrepancies(
    *,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    discrepancy_doc: Mapping[str, Any] | None,
    grade_context: GradeContext,
    clock_runs_by_id: Mapping[str, Run],
    results_start: datetime | None,
    first_has_prior_runs: bool,
    store: ParityStore | None = None,
) -> list[tuple[str, str, datetime | None, tuple[str, ...]]]:
    """Return ``(disc_id, created_id, created_at, scope_cell_ids)`` for post-results discrepancies cited by cells."""
    if not isinstance(discrepancy_doc, Mapping):
        return []
    disc_by_id = {
        str(e.get("id", "")).strip(): e
        for e in discrepancy_doc.get("discrepancy", ()) or ()
        if isinstance(e, Mapping) and str(e.get("id", "")).strip()
    }
    ledger_by_id = {
        e.entry_id: e
        for e in grade_context.ledger_entries
        if e.kind == KIND_DISCREPANCY and e.record_id == grade_context.record_id
    }
    cells_by_disc: dict[str, set[str]] = {}
    for pc in declaration.get("cell_plan", ()) or ():
        if not isinstance(pc, Mapping):
            continue
        cid = _cell_id_for_plan(pc)
        dids: list[str] = []
        incompat = pc.get("incompatibility")
        if isinstance(incompat, Mapping) and incompat.get("class") == "reference_defect":
            raw_id = incompat.get("discrepancy_id")
            if isinstance(raw_id, str) and raw_id.strip():
                dids.append(raw_id.strip())
        if isinstance(pc.get("discrepancy_id"), str) and pc["discrepancy_id"].strip():
            dids.append(pc["discrepancy_id"].strip())
        if isinstance(pc.get("discrepancy_ids"), Sequence) and not isinstance(
            pc.get("discrepancy_ids"), (str, bytes)
        ):
            for x in pc["discrepancy_ids"]:
                if isinstance(x, str) and x.strip():
                    dids.append(x.strip())
        for did in dids:
            cells_by_disc.setdefault(did, set()).add(cid)

    cells_map = {str(c.get("cell_id", "")): c for c in evaluated_cells}
    out: list[tuple[str, str, datetime | None, tuple[str, ...]]] = []
    for did, scope_cids in sorted(cells_by_disc.items()):
        d_entry = disc_by_id.get(did)
        if d_entry is None:
            continue
        created_id = str(d_entry.get("created", "")).strip()
        led = ledger_by_id.get(created_id)
        created_at = _aware(led.appended_at) if led is not None else None
        cell_starts = [
            _aware(clock_runs_by_id[str(rid)].timestamp)
            for cid in scope_cids
            for rid in (cells_map.get(cid, {}).get("evidence_run_ids") or ())
            if str(rid) in clock_runs_by_id
        ]
        cell_first_start = min(cell_starts, default=None)
        known_from_ok = False
        if (
            first_has_prior_runs
            and d_entry.get("known_from") is not None
            and str(d_entry.get("prediction_basis") or "").strip() != "post_hoc"
        ):
            from bathos.parity.g21 import verify_known_code_defect_from_other_record

            eff_store = store if store is not None else ParityStore(grade_context.store_root)
            kf_res = verify_known_code_defect_from_other_record(
                entry=d_entry,
                record_id=grade_context.record_id,
                ledger_entries=grade_context.ledger_entries,
                store=eff_store,
                results_start=results_start,
                ledger_high_water_mark=grade_context.ledger_high_water_mark,
            )
            known_from_ok = bool(kf_res.get("ok"))
        anchored_pre_results = (
            created_at is not None
            and (not first_has_prior_runs or known_from_ok)
            and precedes_results(created_at, results_start) is not False
            and (
                cell_first_start is None
                or precedes_runs(
                    created_at,
                    [
                        clock_runs_by_id[str(rid)]
                        for cid in scope_cids
                        for rid in (cells_map.get(cid, {}).get("evidence_run_ids") or ())
                        if str(rid) in clock_runs_by_id
                    ],
                )
                is not False
            )
        )
        # Diagnostic bug_compatible (reproduces_defect) cells keeping verdict == 'fail'
        # backed by pre_ablation + [[attribution]] are NOT post-results deviation conversions (§4.2).
        raw_attrs = (
            discrepancy_doc.get("attribution") if isinstance(discrepancy_doc, Mapping) else ()
        )
        has_linked_attr = (
            isinstance(raw_attrs, Sequence)
            and not isinstance(raw_attrs, (str, bytes))
            and any(
                isinstance(a, Mapping)
                and (
                    did in {str(c) for c in (a.get("causes") or ())}
                    or str(a.get("discrepancy_id", "")) == did
                )
                for a in raw_attrs
            )
        )
        all_diag_repro = bool(scope_cids) and all(
            cells_map.get(cid, {}).get("reproduces_defect") == did
            and cells_map.get(cid, {}).get("verdict") == "fail"
            and "discrepancy_basis_mismatch" not in (cells_map.get(cid, {}).get("flags") or ())
            for cid in scope_cids
        )
        if (
            all_diag_repro
            and str(d_entry.get("prediction_basis", "")).strip() == "pre_ablation"
            and has_linked_attr
        ):
            continue
        if not anchored_pre_results:
            out.append((did, created_id, created_at, tuple(sorted(scope_cids))))
    return out


def _extract_use_id_from_nc_entry(entry: AmendmentEntry) -> str:
    ev_uid = str((entry.evidence or {}).get("use_id") or "").strip()
    if ev_uid:
        return ev_uid
    eid = entry.entry_id
    if eid.startswith("use:") and eid.endswith(".negative_control"):
        return eid[len("use:") : -len(".negative_control")]
    return ""


def _verify_nc_rerun_after_ts(
    *,
    entry: AmendmentEntry,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    catalog_dir: Path | None,
    entry_ts: datetime | None,
    record_id: str,
    amend_actor: Any | None,
    nc_run_ids_by_control: Mapping[str, str],
) -> tuple[bool, list[str]]:
    use_id = _extract_use_id_from_nc_entry(entry)
    if not use_id or not record_id:
        return False, []
    use_obj = next(
        (
            u
            for u in declaration.get("use", ()) or ()
            if isinstance(u, Mapping) and str(u.get("id", "")) == use_id
        ),
        None,
    )
    if not isinstance(use_obj, Mapping):
        return False, []

    for c in evaluated_cells:
        if str(c.get("use_id", "")) == use_id:
            flags = set(c.get("flags", ()) or ())
            if "use_not_discriminated" in flags or any(f.startswith("nc_") for f in flags):
                return False, []

    neg_list = use_obj.get("negative_controls")
    if isinstance(neg_list, Sequence) and not isinstance(neg_list, (str, bytes)):
        nc_ids: list[str | None] = [
            str(item["id"]).strip()
            for item in neg_list
            if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
        ]
        if not nc_ids or len(nc_ids) != len(neg_list):
            return False, []
    else:
        nc_ids = [None]

    nc_rids: list[str] = []
    for nc_id in nc_ids:
        try:
            json_p, _ = _nc_path(store, record_id, use_id, nc_id=nc_id)
            # The one the grade uses, which need not be the one recorded last.
            chosen = nc_run_ids_by_control.get(json_p.stem, "")
            if chosen and control_run_id(json_p) != chosen:
                json_p, _ = _nc_path(store, record_id, use_id, nc_id=nc_id, nc_run_id=chosen)
        except ValueError:
            return False, []
        if not json_p.is_file():
            return False, []
        try:
            nc_obj = json.loads(json_p.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError, OSError):
            return False, []
        if not isinstance(nc_obj, Mapping):
            return False, []
        nc_rid = str(nc_obj.get("nc_run_id") or nc_obj.get("run_id") or "").strip()
        if not nc_rid:
            return False, []
        if amend_actor is not None:
            try:
                nc_actor = parse_actor(nc_obj.get("actor"))
            except JudgementError:
                return False, []
            if independence_problem(amend_actor, nc_actor):
                return False, []
        run_obj = _lookup_run(
            nc_rid, all_runs_by_id={**clock_runs_by_id, **all_runs_by_id}, catalog_dir=catalog_dir
        )
        if run_obj is None or run_obj.status != "completed":
            return False, []
        if entry_ts is not None and not started_after(run_obj, entry_ts):
            return False, []
        nc_rids.append(nc_rid)
    return True, nc_rids


def _evaluate_route_nc_tighten_entry(
    entry: AmendmentEntry,
    *,
    entry_ts: datetime | None,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    catalog_dir: Path | None,
    judgement_mark: str | None,
    record_id: str,
    nc_run_ids_by_control: Mapping[str, str],
) -> AmendmentEntry:
    if str((declaration.get("parity") or {}).get("mode", "")) != "confirmatory":
        return entry
    am = declaration.get("amendment")
    if (
        not isinstance(am, Mapping)
        or not str(am.get("judgement_id", "")).strip()
        or judgement_mark is None
    ):
        return entry
    am_jid = str(am["judgement_id"]).strip()
    try:
        am_rec = validate_recorded_judgement_without_actor_check(
            store.root, am_jid, "amend", up_to=judgement_mark
        )
    except JudgementError:
        return entry
    nc_ok, nc_rids = _verify_nc_rerun_after_ts(
        entry=entry,
        declaration=declaration,
        evaluated_cells=evaluated_cells,
        store=store,
        all_runs_by_id=all_runs_by_id,
        clock_runs_by_id=clock_runs_by_id,
        catalog_dir=catalog_dir,
        entry_ts=entry_ts,
        record_id=record_id,
        amend_actor=am_rec.actor,
        nc_run_ids_by_control=nc_run_ids_by_control,
    )
    if not nc_ok:
        return entry
    return AmendmentEntry(
        entry_id=entry.entry_id,
        kind=entry.kind,
        route=ROUTE_NC_TIGHTEN,
        status="cleared",
        from_baseline_diff=entry.from_baseline_diff,
        scope_cell_ids=entry.scope_cell_ids,
        record_level=entry.record_level,
        detail=f"NC tightening verified with amend judgement {am_jid!r} and NC re-run(s) {nc_rids}",
        evidence={
            **(dict(entry.evidence) if entry.evidence else {}),
            "judgement_id": am_jid,
            "nc_run_ids": nc_rids,
        },
    )


def _evaluate_reference_setting_entry(
    entry: AmendmentEntry,
    *,
    discrepancy_doc: Mapping[str, Any] | None,
) -> AmendmentEntry:
    """Clear a ``[reference_settings.*]`` edit iff a linked discrepancy cites ``setting_id`` (#7096 P1)."""
    sid = str(entry.evidence.get("setting_id") or "").strip()
    if not sid or not isinstance(discrepancy_doc, Mapping):
        return entry
    for disc in discrepancy_doc.get("discrepancy") or ():
        if not isinstance(disc, Mapping):
            continue
        if str(disc.get("kind") or "").strip() not in ("policy_difference", "code_defect"):
            continue
        if str(disc.get("setting_id") or "").strip() == sid:
            did = str(disc.get("id") or "").strip()
            return AmendmentEntry(
                entry_id=entry.entry_id,
                kind=entry.kind,
                route=ROUTE_P,
                status="cleared",
                from_baseline_diff=entry.from_baseline_diff,
                scope_cell_ids=entry.scope_cell_ids,
                record_level=entry.record_level,
                detail=f"[reference_settings.{sid}] deviation linked to discrepancy {did!r}",
                evidence={**entry.evidence, "discrepancy_id": did},
            )
    return entry


def _evaluate_node_graph_entry(
    entry: AmendmentEntry,
    *,
    discrepancy_doc: Mapping[str, Any] | None,
    declaration: Mapping[str, Any],
    store: ParityStore,
    runs_by_id: Mapping[str, Run],
    judgement_mark: str | None,
    record_id: str,
) -> AmendmentEntry:
    """Clear ``NODE_GRAPH_CHANGED`` via linked ``[[discrepancy]]`` or clean-refactor ``amend`` judgement (#7096 P4)."""
    comp_id = str(entry.evidence.get("component_id") or "").strip()
    if isinstance(discrepancy_doc, Mapping) and comp_id:
        ref_setting_ids = {
            str(k).strip() for k in (declaration.get("reference_settings") or ()) if str(k).strip()
        }
        for disc in discrepancy_doc.get("discrepancy") or ():
            if not isinstance(disc, Mapping):
                continue
            d_comp = str(disc.get("component_id") or "").strip()
            d_sid = str(disc.get("setting_id") or "").strip()
            if d_comp == comp_id or (d_sid and d_sid in ref_setting_ids):
                did = str(disc.get("id") or "").strip()
                return AmendmentEntry(
                    entry_id=entry.entry_id,
                    kind=entry.kind,
                    route=ROUTE_P,
                    status="cleared",
                    from_baseline_diff=entry.from_baseline_diff,
                    scope_cell_ids=entry.scope_cell_ids,
                    record_level=entry.record_level,
                    detail=f"node_graph drift on component {comp_id!r} cleared by discrepancy {did!r}",
                    evidence={**entry.evidence, "discrepancy_id": did},
                )

    if comp_id:
        impl_actors = []
        for r in runs_by_id.values():
            meta = _parse_meta(getattr(r, "metadata", None))
            raw_act = meta.get("actor") if isinstance(meta.get("actor"), Mapping) else meta
            if isinstance(raw_act, Mapping):
                with contextlib.suppress(JudgementError):
                    impl_actors.append(parse_actor(raw_act))
        subjects = {
            f"component:{comp_id}",
            f"record:{record_id}/component:{comp_id}",
            f"node_graph:{comp_id}",
            f"record:{record_id}",
        }
        from bathos.parity.judgement import read_judgements

        try:
            all_jdgs = read_judgements(store.root, up_to=judgement_mark)
        except Exception:
            all_jdgs = []
        for jdg in reversed(all_jdgs):
            if jdg.step != "amend" or jdg.subject not in subjects:
                continue
            jid = jdg.id.strip()
            if not jid:
                continue
            try:
                validate_recorded_judgement_without_actor_check(
                    store.root,
                    jid,
                    "amend",
                    up_to=judgement_mark,
                )
            except JudgementError:
                continue
            if any(independence_problem(jdg.actor, ia) for ia in impl_actors):
                continue
            return AmendmentEntry(
                entry_id=entry.entry_id,
                kind=entry.kind,
                route=ROUTE_P,
                status="cleared",
                from_baseline_diff=entry.from_baseline_diff,
                scope_cell_ids=entry.scope_cell_ids,
                record_level=entry.record_level,
                detail=f"node_graph clean-refactor cleared by amend judgement {jid!r}",
                evidence={**entry.evidence, "judgement_id": jid},
            )
    return entry


def hold_unknown_deviation(cell: dict[str, Any]) -> None:
    """A deviation neither confirmed nor refuted: no "after results" label, and no verdict
    unless the cell fails for something else too."""
    flags = [f for f in cell.get("flags", ()) if f != "deviation_declared_after_results"]
    cell["flags"] = flags
    from_the_deviation = {
        "ordering_other_version",
        "order_unknown",
        "kind_shortfall",
        "deviation_unevidenced",
    }
    if cell.get("verdict") != "fail" or not set(flags) - from_the_deviation:
        cell["verdict"] = "inconclusive"
        cell["achieved_kinds"] = []


@order_context
def evaluate_g26_record(
    *,
    declaration: Mapping[str, Any],
    decl_sha: str,
    first_decl: Mapping[str, Any] | None,
    baseline_sha: str | None,
    registered_sha: str | None,
    registered_decl: Mapping[str, Any] | None,
    evaluated_cells: list[dict[str, Any]],
    discrepancy_doc: Mapping[str, Any] | None,
    store: ParityStore,
    grade_context: GradeContext,
    runs_by_id: Mapping[str, Run],
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    unfiltered_manifest_run_ids: frozenset[str] = frozenset(),
    registered_exploratory_cell_ids: frozenset[str] | None = None,
    expected_project_slug: str,
    catalog_dir: Path | None,
    judgement_mark: str | None,
    results_start: datetime | None,
    first_has_prior_runs: bool,
    evidence_run_ids: Sequence[str] | None,
    decl_path: Path | None,
    impl_rev: str,
    force_amended: bool = False,
    portable_context: Any = None,
    stored_result: Mapping[str, Any] | None = None,
    replay: bool = False,
) -> G26Evaluation:
    """Evaluate §3.17.3–§3.17.6 amendments, M, and clearing routes V/P/R for G26."""
    mode = str((declaration.get("parity") or {}).get("mode", "confirmatory")).strip()
    eff_base_sha = registered_sha if registered_sha is not None else baseline_sha
    eff_base_decl = registered_decl if registered_sha is not None else first_decl
    has_registered = registered_sha is not None

    # Exploratory mode amends freely with M empty (§3.17.2, §9.3.1), but differences from baseline are unaccounted (§9.3.2)
    if mode == "exploratory":
        differs = bool(force_amended or (eff_base_sha and decl_sha != eff_base_sha))
        return G26Evaluation(
            mode=mode,
            entries=(),
            uncleared_entries=(),
            cleared_v=(),
            cleared_p=(),
            cleared_r=(),
            route_r_cleared_pins={},
            unaccounted_cell_ids=frozenset(),
            record_level_unaccounted=differs,
            accounted_differences=not differs,
            withdrawn_deviations=frozenset(),
            cleared_deviations=frozenset(),
            route_p_observation_states={},
        )

    # Confirmatory mode
    raw_entries: dict[str, AmendmentEntry] = {}

    # 1. First-declaration judged criteria when no registered declaration exists (§3.17.4)
    if not has_registered and first_decl is not None:
        for ent in _first_declaration_judged_entries(first_decl, declaration):
            raw_entries[ent.entry_id] = ent

    # 2. Sticky-M walk over intermediate ledger versions between eff_base_sha and decl_sha (§3.17.4, NC7)
    if eff_base_decl is not None and eff_base_sha is not None:
        decl_chain = [
            e
            for e in grade_context.ledger_entries
            if e.kind == KIND_DECLARATION and e.record_id == grade_context.record_id
        ]
        after_base = False
        for e in decl_chain:
            if e.declaration_sha256 == eff_base_sha:
                after_base = True
                continue
            if not after_base:
                continue
            if e.declaration_sha256 == decl_sha:
                break
            # Only versions after results exist can add judged post-results entries
            if (
                not first_has_prior_runs
                and results_start is not None
                and precedes_results(_aware(e.appended_at), results_start) is not False
            ):
                continue
            if store.has(e.declaration_sha256):
                try:
                    mid_decl = tomllib.loads(store.get_bytes(e.declaration_sha256).decode("utf-8"))
                except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValueError):
                    continue
                for mid_ent in classify_declaration_diff(eff_base_decl, mid_decl):
                    # Later tightening never removes an entry that entered M
                    if mid_ent.entry_id not in raw_entries:
                        raw_entries[mid_ent.entry_id] = mid_ent

        # Diff between eff_base_decl and graded declaration (overrides sticky detail/route if still loosened/modified)
        if decl_sha != eff_base_sha:
            for diff_ent in classify_declaration_diff(eff_base_decl, declaration):
                raw_entries[diff_ent.entry_id] = diff_ent

    # Deduplicate first-declaration entries superseded by a post-baseline diff entry on the same criterion
    for eid in list(raw_entries):
        if eid.startswith("first:") and eid[len("first:") :] in raw_entries:
            del raw_entries[eid]

    # 3. Post-results discrepancies (§3.17.6)
    post_discs = _post_results_discrepancies(
        declaration=declaration,
        evaluated_cells=evaluated_cells,
        discrepancy_doc=discrepancy_doc,
        grade_context=grade_context,
        clock_runs_by_id=clock_runs_by_id,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
        store=store,
    )
    disc_meta: dict[str, tuple[str, datetime | None, tuple[str, ...]]] = {}
    for did, created_id, created_at, scope_cids in post_discs:
        eid = f"discrepancy:{did}"
        disc_meta[eid] = (created_id, created_at, scope_cids)
        raw_entries[eid] = AmendmentEntry(
            entry_id=eid,
            kind="deviation",
            route=ROUTE_P,
            status="uncleared",
            from_baseline_diff=True,
            scope_cell_ids=scope_cids,
            record_level=False,
            detail=f"discrepancy {did!r} declared after results",
            evidence={"discrepancy_id": did, "created_id": created_id},
        )

    # 4. Node-graph pin drift vs baseline ParityResult.pin_sets (#7096 P4)
    if isinstance(stored_result, Mapping):
        base_pin_sets = stored_result.get("pin_sets")
        base_ng_map = (
            base_pin_sets.get("component_node_graph_pins")
            if isinstance(base_pin_sets, Mapping)
            else None
        )
        if isinstance(base_ng_map, Mapping):
            cur_ng_by_comp: dict[str, Any] = {}
            cells_by_comp: dict[str, list[str]] = {}
            for c_row in evaluated_cells:
                cid_s = str(c_row.get("cell_id") or "")
                comp_s = str(c_row.get("component_id") or "").strip()
                if not comp_s:
                    continue
                cells_by_comp.setdefault(comp_s, []).append(cid_s)
                pset = c_row.get("pin_set")
                if (
                    isinstance(pset, Mapping)
                    and "node_graph_pins" in pset
                    and comp_s not in cur_ng_by_comp
                ):
                    cur_ng_by_comp[comp_s] = pset["node_graph_pins"]
            for comp_s, base_pins in sorted(base_ng_map.items()):
                comp_k = str(comp_s).strip()
                if comp_k in cur_ng_by_comp and cur_ng_by_comp[comp_k] != base_pins:
                    eid = f"node_graph.{comp_k}"
                    raw_entries[eid] = AmendmentEntry(
                        entry_id=eid,
                        kind="node_graph",
                        route=ROUTE_P,
                        status="uncleared",
                        from_baseline_diff=True,
                        scope_cell_ids=tuple(sorted(cells_by_comp.get(comp_k, ()))),
                        record_level=not bool(cells_by_comp.get(comp_k)),
                        detail=f"node_graph_changed: component {comp_k!r} compared_calls node graph pins drifted from baseline",
                        evidence={"component_id": comp_k, "error_code": "node_graph_changed"},
                    )

    if not raw_entries:
        return G26Evaluation(
            mode=mode,
            entries=(),
            uncleared_entries=(),
            cleared_v=(),
            cleared_p=(),
            cleared_r=(),
            route_r_cleared_pins={},
            unaccounted_cell_ids=frozenset(),
            record_level_unaccounted=bool(force_amended),
            accounted_differences=not force_amended,
            withdrawn_deviations=frozenset(),
            cleared_deviations=frozenset(),
            route_p_observation_states={},
        )

    # Identify confirmation run ids so their loaded files / outputs don't pollute impl_file_hashes
    conf_run_ids: set[str] = set()
    for r in all_runs_by_id.values():
        if r is None:
            continue
        meta = _parse_meta(getattr(r, "metadata", None))
        if meta.get("confirmation_of"):
            conf_run_ids.add(r.id)

    impl_run_ids: frozenset[str] = frozenset(
        rid
        for rid, r in {**clock_runs_by_id, **all_runs_by_id}.items()
        if r is not None and rid not in conf_run_ids and r.epistemic_class == "confirmatory"
    ) | frozenset(rid for rid in runs_by_id if rid not in conf_run_ids)

    impl_file_hashes = _collect_impl_file_hashes(
        declaration=declaration,
        decl_path=decl_path,
        impl_rev=impl_rev,
        store=store,
        runs_by_id=runs_by_id,
        manifests_by_cell=manifests_by_cell,
        excluded_run_ids=conf_run_ids,
    )
    impl_output_shas = _collect_impl_output_shas(
        runs_by_id=runs_by_id,
        manifests_by_cell=manifests_by_cell,
        excluded_run_ids=conf_run_ids,
    )
    expected_slug_norm = expected_project_slug.strip().lower()
    anchor_decl = registered_decl if registered_decl is not None else first_decl
    obs_states_all: dict[str, str] = {}
    reexec_states_all: dict[str, str] = {}
    union_error: str | None = None

    evaluated_entries: list[AmendmentEntry] = []
    # First pass: evaluate V and P entries (so Route R knows whether any non-R post-baseline diff remains uncleared)
    for eid in sorted(raw_entries):
        ent = raw_entries[eid]
        if ent.route == ROUTE_V:
            e_ts = _entry_anchor_time(
                eid,
                grade_context=grade_context,
                baseline_sha=eff_base_sha,
                baseline_decl=eff_base_decl,
                decl_sha=decl_sha,
                store=store,
            )
            if ent.kind == "tolerance":
                ent = _evaluate_route_v_tolerance(
                    ent,
                    declaration=declaration,
                    registered_decl=registered_decl,
                    store=store,
                    all_runs_by_id=all_runs_by_id,
                    catalog_dir=catalog_dir,
                    impl_file_hashes=impl_file_hashes,
                    impl_output_shas=impl_output_shas,
                    impl_run_ids=impl_run_ids,
                    entry_ts=e_ts,
                )
            elif ent.kind == "threshold":
                ent = _evaluate_route_v_repro_floor(
                    ent,
                    declaration=declaration,
                    registered_decl=registered_decl,
                    store=store,
                    all_runs_by_id=all_runs_by_id,
                    catalog_dir=catalog_dir,
                    impl_file_hashes=impl_file_hashes,
                    impl_output_shas=impl_output_shas,
                    impl_run_ids=impl_run_ids,
                    decl_path=decl_path,
                    prefer_cas_metrics=bool(replay or portable_context is not None),
                )
        elif ent.kind == "reference_setting":
            ent = _evaluate_reference_setting_entry(ent, discrepancy_doc=discrepancy_doc)
        elif ent.kind == "node_graph":
            ent = _evaluate_node_graph_entry(
                ent,
                discrepancy_doc=discrepancy_doc,
                declaration=declaration,
                store=store,
                runs_by_id=all_runs_by_id,
                judgement_mark=judgement_mark,
                record_id=grade_context.record_id,
            )
        elif ent.route == ROUTE_P:
            if eid in disc_meta:
                created_id, created_at, _ = disc_meta[eid]
                bare_id = eid.split(":", 1)[1]
                cands = {eid, bare_id, f"deviation:{bare_id}", created_id}
                e_ts = created_at
            else:
                bare_id = eid.split(".", 1)[0]
                cands = {eid, bare_id}
                e_ts = _entry_anchor_time(
                    eid,
                    grade_context=grade_context,
                    baseline_sha=eff_base_sha,
                    baseline_decl=eff_base_decl,
                    decl_sha=decl_sha,
                    store=store,
                )
            ent, obs_st, rx_st, u_err = _evaluate_route_p_entry(
                ent,
                candidates=cands,
                entry_ts=e_ts,
                declaration=declaration,
                anchor_decl=anchor_decl,
                evaluated_cells=evaluated_cells,
                store=store,
                all_runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                manifests_by_cell=manifests_by_cell,
                unfiltered_manifest_run_ids=unfiltered_manifest_run_ids,
                registered_exploratory_cell_ids=registered_exploratory_cell_ids,
                expected_slug_norm=expected_slug_norm,
                catalog_dir=catalog_dir,
                judgement_mark=judgement_mark,
                impl_file_hashes=impl_file_hashes,
                impl_output_shas=impl_output_shas,
                impl_run_ids=impl_run_ids,
                evidence_run_ids=evidence_run_ids,
                nc_run_ids_by_control=grade_context.nc_run_ids_by_control,
                portable_context=portable_context,
                stored_result=stored_result,
                replay=replay,
            )
            obs_states_all.update(obs_st)
            reexec_states_all.update(rx_st)
            if u_err is not None and union_error is None:
                union_error = u_err
        elif ent.route == ROUTE_NC_TIGHTEN:
            e_ts = _entry_anchor_time(
                eid,
                grade_context=grade_context,
                baseline_sha=eff_base_sha,
                baseline_decl=eff_base_decl,
                decl_sha=decl_sha,
                store=store,
            )
            ent = _evaluate_route_nc_tighten_entry(
                ent,
                entry_ts=e_ts,
                declaration=declaration,
                evaluated_cells=evaluated_cells,
                store=store,
                all_runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                catalog_dir=catalog_dir,
                judgement_mark=judgement_mark,
                record_id=grade_context.record_id,
                nc_run_ids_by_control=grade_context.nc_run_ids_by_control,
            )
        evaluated_entries.append(ent)

    # Check if any non-R post-baseline diff entry is uncleared (blocks Route R's "unchanged criteria")
    has_other_post_baseline = (
        any(
            e.from_baseline_diff and e.route != ROUTE_R and e.status != "cleared"
            for e in evaluated_entries
        )
        or force_amended
    )

    # Second pass: evaluate Route R entries
    final_entries: list[AmendmentEntry] = []
    route_r_pins: dict[str, dict[str, Any]] = {}
    for ent in evaluated_entries:
        if ent.route == ROUTE_R and ent.status != "cleared":
            e_ts = _entry_anchor_time(
                ent.entry_id,
                grade_context=grade_context,
                baseline_sha=eff_base_sha,
                baseline_decl=eff_base_decl,
                decl_sha=decl_sha,
                store=store,
            )
            ent = _evaluate_route_r_entry(
                ent,
                has_other_post_baseline_changes=has_other_post_baseline,
                declaration=declaration,
                evaluated_cells=evaluated_cells,
                runs_by_id=runs_by_id,
                entry_ts=e_ts,
            )
            if ent.status == "cleared" and isinstance(ent.evidence.get("new_reference"), Mapping):
                ref_id = str(ent.evidence.get("ref_id") or "")
                if ref_id:
                    route_r_pins[ref_id] = dict(ent.evidence["new_reference"])
        final_entries.append(ent)

    withdrawn_devs: set[str] = set()
    cleared_devs: set[str] = set()
    unknown_devs: set[str] = set()
    for ent in final_entries:
        if ent.kind == "deviation" and ent.entry_id.startswith("discrepancy:"):
            did = ent.entry_id.split(":", 1)[1]
            if ent.status == "cleared":
                cleared_devs.add(did)
            elif ent.evidence.get("order_unknown_runs"):
                unknown_devs.add(did)
            else:
                withdrawn_devs.add(did)

    # Enforce withdrawn/cleared deviation verdicts on evaluated_cells
    for cell in evaluated_cells:
        dids = [str(x) for x in cell.get("discrepancy_ids", ()) or ()]
        if not dids:
            continue
        if any(did in withdrawn_devs for did in dids):
            cell["verdict"] = "fail"
            flags = cell.setdefault("flags", [])
            if isinstance(flags, list) and "deviation_declared_after_results" not in flags:
                flags.append("deviation_declared_after_results")
        elif any(did in unknown_devs for did in dids):
            hold_unknown_deviation(cell)
        elif all(did in cleared_devs for did in dids):
            flags = cell.get("flags")
            if (
                cell.get("verdict") == "fail"
                and isinstance(flags, list)
                and "deviation_declared_after_results" in flags
            ):
                flags[:] = [
                    f
                    for f in flags
                    if f not in ("deviation_declared_after_results", "kind_shortfall")
                ]
                non_diag = [f for f in flags if f != "ordering_other_version"]
                if not non_diag:
                    cell["verdict"] = "declared_deviation"

    # Enforce uncleared [reference_settings.*] / node_graph drift on evaluated_cells (#7096 P1/P4)
    uncleared_ref_setting = any(
        e.kind == "reference_setting" and e.status != "cleared" for e in final_entries
    )
    uncleared_ng_cids: set[str] = set()
    uncleared_ng_rec = False
    for e in final_entries:
        if e.kind == "node_graph" and e.status != "cleared":
            if e.scope_cell_ids:
                uncleared_ng_cids.update(e.scope_cell_ids)
            else:
                uncleared_ng_rec = True
    if uncleared_ref_setting or uncleared_ng_cids or uncleared_ng_rec:
        for cell in evaluated_cells:
            if cell.get("verdict") in ("waived", "not_covered") or (
                cell.get("verdict") == "not_run" and not cell.get("evidence_run_ids")
            ):
                continue
            cid_s = str(cell.get("cell_id") or "")
            flags = cell.setdefault("flags", [])
            if uncleared_ref_setting:
                if isinstance(flags, list) and "setting_deviation_undeclared" not in flags:
                    flags.append("setting_deviation_undeclared")
                cell["verdict"] = "fail"
            if uncleared_ng_rec or cid_s in uncleared_ng_cids:
                if isinstance(flags, list) and "node_graph_changed" not in flags:
                    flags.append("node_graph_changed")
                cell["verdict"] = "fail"

    uncleared = tuple(e for e in final_entries if e.status != "cleared")
    cleared_v = tuple(e for e in final_entries if e.status == "cleared" and e.route == ROUTE_V)
    cleared_p = tuple(e for e in final_entries if e.status == "cleared" and e.route == ROUTE_P)
    cleared_r = tuple(e for e in final_entries if e.status == "cleared" and e.route == ROUTE_R)

    unaccounted_cids: set[str] = set()
    record_level_unacc = bool(force_amended)
    for e in uncleared:
        if not e.from_baseline_diff:
            continue
        if e.record_level:
            record_level_unacc = True
        unaccounted_cids.update(e.scope_cell_ids)

    accounted_diff = not record_level_unacc and not unaccounted_cids
    return G26Evaluation(
        mode=mode,
        entries=tuple(final_entries),
        uncleared_entries=uncleared,
        cleared_v=cleared_v,
        cleared_p=cleared_p,
        cleared_r=cleared_r,
        route_r_cleared_pins=route_r_pins,
        unaccounted_cell_ids=frozenset(unaccounted_cids),
        record_level_unaccounted=record_level_unacc,
        accounted_differences=accounted_diff,
        withdrawn_deviations=frozenset(withdrawn_devs),
        cleared_deviations=frozenset(cleared_devs),
        route_p_observation_states=obs_states_all,
        route_p_ref_reexec_states=reexec_states_all,
        union_violation_reason=union_error,
    )
