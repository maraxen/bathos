"""Fractional margin-burn ratchets for continuous value/limit headroom tracking (#4023).

Computes continuous fractional utilization ``u_g(x)``, signed feasible-region distance
``d_g(x)``, limit-span burn ``Delta u_g``, baseline-relative remaining-headroom burn
``Delta u_{rem,g}``, and Pareto objective-vs-burn classification across upper, lower, and
two-sided gates without modifying SQL catalog schemas.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.config import RatchetConfig, load_ratchet_config
from bathos.direction import is_placeholder_owner, is_placeholder_waiver
from bathos.sidecar import (
    RatchetBlock,
    RatchetGateSpec,
    Sidecar,
    SidecarKind,
    _finite_number,
    _infer_benchmark_objective_direction,
    expand_breakdown_aggregates,
)

STATUS_PRECEDENCE: tuple[str, ...] = (
    "headroom_breach",
    "metric_missing",
    "baseline_invalid",
    "gate_exceeded",
    "warn",
    "baseline_deferred",
    "clean",
)

UNATTESTED_RATCHET_STATUSES: frozenset[str] = frozenset(
    {
        "gate_exceeded",
        "headroom_breach",
        "metric_missing",
        "baseline_invalid",
        "baseline_deferred",
    }
)

_BURNED_GATE_STATUSES: frozenset[str] = frozenset(
    {"warn", "gate_exceeded", "headroom_breach", "metric_missing"}
)


@dataclass(frozen=True)
class RatchetGateResult:
    """Evaluated metrics and status for a single ratchet gate."""

    metric: str
    op: str
    span_mode: str
    gate_status: str
    candidate_value: float | None = None
    baseline_value: float | None = None
    limit: float | None = None
    lower: float | None = None
    upper: float | None = None
    safe_origin: float | None = None
    headroom_distance: float | None = None
    baseline_headroom_distance: float | None = None
    utilization: float | None = None
    baseline_utilization: float | None = None
    margin_burn: float | None = None
    remaining_headroom_burn: float | None = None
    baseline_headroom_zero: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "op": self.op,
            "span_mode": self.span_mode,
            "gate_status": self.gate_status,
            "candidate_value": _clean_float(self.candidate_value),
            "baseline_value": _clean_float(self.baseline_value),
            "limit": _clean_float(self.limit),
            "lower": _clean_float(self.lower),
            "upper": _clean_float(self.upper),
            "safe_origin": _clean_float(self.safe_origin),
            "headroom_distance": _clean_float(self.headroom_distance),
            "baseline_headroom_distance": _clean_float(self.baseline_headroom_distance),
            "utilization": _clean_float(self.utilization),
            "baseline_utilization": _clean_float(self.baseline_utilization),
            "margin_burn": _clean_float(self.margin_burn),
            "remaining_headroom_burn": _clean_float(self.remaining_headroom_burn),
            "baseline_headroom_zero": bool(self.baseline_headroom_zero),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RatchetEvaluation:
    """Complete JSON-safe ratchet evaluation for a run."""

    status: str
    pareto_quadrant: str
    baseline_ref: str = ""
    baseline_run_id: str = ""
    baseline_status: str = "none"  # "none" | "ok" | "deferred" | "invalid"
    baseline_reason: str = ""
    objective: str = ""
    objective_direction: str = ""
    candidate_objective: float | None = None
    baseline_objective: float | None = None
    objective_delta: float | None = None
    objective_rel_gain: float | None = None
    max_margin_burn: float | None = None
    max_remaining_headroom_burn: float | None = None
    zero_headroom_breach_count: int = 0
    max_utilization: float | None = None
    justified: bool = False
    justification: str = ""
    justification_owner: str = ""
    missing_gates: tuple[str, ...] = ()
    gates: tuple[RatchetGateResult, ...] = ()
    burned_gates: tuple[dict[str, Any], ...] = ()
    thresholds: dict[str, float | None] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "pareto_quadrant": self.pareto_quadrant,
            "baseline_ref": self.baseline_ref,
            "baseline_run_id": self.baseline_run_id,
            "baseline_status": self.baseline_status,
            "baseline_reason": self.baseline_reason,
            "objective": self.objective,
            "objective_direction": self.objective_direction,
            "candidate_objective": _clean_float(self.candidate_objective),
            "baseline_objective": _clean_float(self.baseline_objective),
            "objective_delta": _clean_float(self.objective_delta),
            "objective_rel_gain": _clean_float(self.objective_rel_gain),
            "max_margin_burn": _clean_float(self.max_margin_burn),
            "max_remaining_headroom_burn": _clean_float(self.max_remaining_headroom_burn),
            "zero_headroom_breach_count": int(self.zero_headroom_breach_count),
            "max_utilization": _clean_float(self.max_utilization),
            "justified": bool(self.justified),
            "justification": self.justification,
            "justification_owner": self.justification_owner,
            "missing_gates": list(self.missing_gates),
            "gates": [g.to_dict() for g in self.gates],
            "burned_gates": [dict(bg) for bg in self.burned_gates],
            "thresholds": {k: _clean_float(v) for k, v in self.thresholds.items()},
        }
        return _sanitize_json(payload)


def _clean_float(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def _min_opt(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def has_valid_ratchet_justification(block: RatchetBlock | None) -> bool:
    """Return True iff both justification and human justification_owner are non-placeholder."""
    if block is None:
        return False
    return bool(
        block.justification.strip()
        and block.justification_owner.strip()
        and not is_placeholder_waiver(block.justification)
        and not is_placeholder_owner(block.justification_owner)
    )


def resolve_ratchet_gates(
    sidecar: Sidecar,
) -> tuple[dict[str, RatchetGateSpec], list[tuple[str, str]]]:
    """Harvest `[breakdown.aggregates.*]` bounds and merge with `[ratchet.gates.*]`.

    Returns ``(resolved_gates_by_metric, conflicts)`` where ``conflicts`` lists
    ``(field, message)`` pairs for polarity mismatches between ``[breakdown]`` and
    ``[ratchet.gates]``. Matching-polarity collisions keep ``safe_origin`` from
    ``[ratchet.gates]`` and enforce the stricter bound.
    """
    expanded, _ = expand_breakdown_aggregates(sidecar)
    harvested: dict[str, RatchetGateSpec] = {}
    for col, agg in expanded.items():
        if agg.bound is None:
            continue
        op = "upper" if agg.direction == "max" else "lower" if agg.direction == "min" else ""
        if op:
            harvested[col] = RatchetGateSpec(metric=col, op=op, limit=float(agg.bound))

    merged: dict[str, RatchetGateSpec] = {}
    conflicts: list[tuple[str, str]] = []
    explicit_gates = sidecar.ratchet.gates if sidecar.ratchet is not None else {}

    for g_key, g_spec in explicit_gates.items():
        col = g_spec.metric or g_key
        if col in harvested:
            h_spec = harvested[col]
            if h_spec.op != g_spec.op:
                conflicts.append(
                    (
                        f"ratchet.gates.{g_key}",
                        f"polarity mismatch with [breakdown.aggregates.{col}] "
                        f"(breakdown implies {h_spec.op!r}, ratchet declares {g_spec.op!r})",
                    )
                )
                continue
            h_lim = _finite_number(h_spec.limit)
            g_lim = _finite_number(g_spec.limit)
            if h_lim is not None and g_lim is not None:
                eff_lim = min(h_lim, g_lim) if g_spec.op == "upper" else max(h_lim, g_lim)
            else:
                eff_lim = g_lim if g_lim is not None else h_lim
            merged[col] = RatchetGateSpec(
                metric=col,
                op=g_spec.op,
                limit=eff_lim,
                safe_origin=g_spec.safe_origin,
            )
        else:
            merged[col] = RatchetGateSpec(
                metric=col,
                op=g_spec.op,
                limit=g_spec.limit,
                lower=g_spec.lower,
                upper=g_spec.upper,
                safe_origin=g_spec.safe_origin,
            )

    for col, h_spec in harvested.items():
        if col not in merged:
            merged[col] = h_spec

    return merged, conflicts


def effective_ratchet_block(
    sidecar: Sidecar | None,
    project_cfg: RatchetConfig | None = None,
) -> RatchetBlock | None:
    """Resolve effective `[ratchet]` configuration applying benchmark defaults and `min(project, sidecar)` ceilings."""
    if sidecar is None:
        return None
    gates, _ = resolve_ratchet_gates(sidecar)
    rb = sidecar.ratchet
    if rb is None:
        if project_cfg is None or not project_cfg.enabled or not gates:
            return None
        baseline_ref = sidecar.baseline_ref.strip() if sidecar.kind == SidecarKind.BENCHMARK else ""
        objective = sidecar.metric.strip() if sidecar.kind == SidecarKind.BENCHMARK else ""
        obj_dir = (
            _infer_benchmark_objective_direction(sidecar.target)
            if sidecar.kind == SidecarKind.BENCHMARK
            else ""
        )
        return RatchetBlock(
            baseline_ref=baseline_ref,
            objective=objective,
            objective_direction=obj_dir,
            max_margin_burn_warn=project_cfg.max_margin_burn_warn,
            max_margin_burn_gate=project_cfg.max_margin_burn_gate,
            max_utilization_warn=project_cfg.max_utilization_warn,
            max_utilization_gate=project_cfg.max_utilization_gate,
            max_remaining_burn_warn=project_cfg.max_remaining_burn_warn,
            max_remaining_burn_gate=project_cfg.max_remaining_burn_gate,
            gates=gates,
        )

    baseline_ref = rb.baseline_ref.strip()
    objective = rb.objective.strip()
    objective_direction = rb.objective_direction.strip()
    if sidecar.kind == SidecarKind.BENCHMARK:
        if not baseline_ref and sidecar.baseline_ref:
            baseline_ref = sidecar.baseline_ref.strip()
        if not objective and sidecar.metric:
            objective = sidecar.metric.strip()
        if not objective_direction:
            objective_direction = _infer_benchmark_objective_direction(sidecar.target)

    burn_warn = rb.max_margin_burn_warn
    burn_gate = rb.max_margin_burn_gate
    util_warn = rb.max_utilization_warn
    util_gate = rb.max_utilization_gate
    rem_warn = rb.max_remaining_burn_warn
    rem_gate = rb.max_remaining_burn_gate

    if project_cfg is not None:
        burn_warn = min(project_cfg.max_margin_burn_warn, burn_warn)
        burn_gate = min(project_cfg.max_margin_burn_gate, burn_gate)
        burn_warn = min(burn_warn, burn_gate)
        util_warn = min(project_cfg.max_utilization_warn, util_warn)
        util_gate = _min_opt(project_cfg.max_utilization_gate, util_gate)
        rem_warn = _min_opt(project_cfg.max_remaining_burn_warn, rem_warn)
        rem_gate = _min_opt(project_cfg.max_remaining_burn_gate, rem_gate)
        if rem_warn is not None and rem_gate is not None:
            rem_warn = min(rem_warn, rem_gate)

    return RatchetBlock(
        baseline_ref=baseline_ref,
        objective=objective,
        objective_direction=objective_direction,
        max_margin_burn_warn=burn_warn,
        max_margin_burn_gate=burn_gate,
        max_utilization_warn=util_warn,
        max_utilization_gate=util_gate,
        max_remaining_burn_warn=rem_warn,
        max_remaining_burn_gate=rem_gate,
        justification=rb.justification.strip(),
        justification_owner=rb.justification_owner.strip(),
        gates=gates,
    )


def _lookup_metric(results: dict[str, Any] | None, metric: str) -> Any:
    if not results or not metric:
        return None
    if metric in results:
        return results[metric]
    for nested_key in ("metrics", "results", "summary", "eval"):
        sub = results.get(nested_key)
        if isinstance(sub, dict) and metric in sub:
            return sub[metric]
    if "." in metric:
        cur: Any = results
        for part in metric.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
        return cur
    return None


def _signed_distance(spec: RatchetGateSpec, x: float) -> float | None:
    if spec.op == "upper":
        u = _finite_number(spec.limit)
        return (u - x) if u is not None else None
    if spec.op == "lower":
        lo = _finite_number(spec.limit)
        return (x - lo) if lo is not None else None
    if spec.op == "two_sided":
        lo = _finite_number(spec.lower)
        u = _finite_number(spec.upper)
        if lo is None or u is None:
            return None
        return min(u - x, x - lo)
    return None


def _gate_span(spec: RatchetGateSpec) -> tuple[str, float | None]:
    """Return ``(span_mode, safe_origin)`` for a validated gate spec."""
    if spec.op == "upper":
        u = _finite_number(spec.limit)
        if u is None:
            return "baseline_relative", None
        if spec.safe_origin is not None:
            ref0 = _finite_number(spec.safe_origin)
            if ref0 is not None and ref0 < u:
                return "limit_span", ref0
            return "baseline_relative", None
        if u > 0.0:
            return "limit_span", 0.0
        return "baseline_relative", None

    if spec.op == "lower":
        lo = _finite_number(spec.limit)
        if lo is not None and spec.safe_origin is not None:
            ref0 = _finite_number(spec.safe_origin)
            if ref0 is not None and ref0 > lo:
                return "limit_span", ref0
        return "baseline_relative", None

    if spec.op == "two_sided":
        lo = _finite_number(spec.lower)
        u = _finite_number(spec.upper)
        if lo is None or u is None or lo >= u:
            return "baseline_relative", None
        ref0 = _finite_number(spec.safe_origin) if spec.safe_origin is not None else 0.5 * (lo + u)
        if ref0 is not None and lo < ref0 < u:
            return "limit_span", ref0
        return "baseline_relative", None

    return "baseline_relative", None


def _utilization(
    spec: RatchetGateSpec, span_mode: str, ref0: float | None, x: float
) -> float | None:
    if span_mode != "limit_span" or ref0 is None:
        return None
    if spec.op == "upper":
        u = _finite_number(spec.limit)
        if u is None or u <= ref0:
            return None
        return (x - ref0) / (u - ref0)
    if spec.op == "lower":
        lo = _finite_number(spec.limit)
        if lo is None or ref0 <= lo:
            return None
        return (ref0 - x) / (ref0 - lo)
    if spec.op == "two_sided":
        lo = _finite_number(spec.lower)
        u = _finite_number(spec.upper)
        if lo is None or u is None or not (lo < ref0 < u):
            return None
        if x >= ref0:
            return (x - ref0) / (u - ref0)
        return (ref0 - x) / (ref0 - lo)
    return None


def _evaluate_gate(
    spec: RatchetGateSpec,
    cand_results: dict[str, Any],
    base_results: dict[str, Any] | None,
    *,
    baseline_required: bool,
    thresholds: RatchetBlock,
) -> RatchetGateResult:
    span_mode, ref0 = _gate_span(spec)
    cand_val = _finite_number(_lookup_metric(cand_results, spec.metric))
    base_val = (
        _finite_number(_lookup_metric(base_results, spec.metric))
        if base_results is not None
        else None
    )

    d_cand = _signed_distance(spec, cand_val) if cand_val is not None else None
    d_base = _signed_distance(spec, base_val) if base_val is not None else None
    u_cand = _utilization(spec, span_mode, ref0, cand_val) if cand_val is not None else None
    u_base = _utilization(spec, span_mode, ref0, base_val) if base_val is not None else None

    margin_burn: float | None = None
    if u_cand is not None and u_base is not None:
        margin_burn = u_cand - u_base

    baseline_headroom_zero = False
    remaining_headroom_burn: float | None = None
    if d_cand is not None and d_base is not None:
        if d_base > 0.0:
            remaining_headroom_burn = (d_base - d_cand) / d_base
        else:
            baseline_headroom_zero = True
            if d_base == 0.0 and d_cand == 0.0:
                remaining_headroom_burn = 0.0

    reason = ""
    if cand_val is None or (baseline_required and base_val is None):
        gate_status = "metric_missing"
        if cand_val is None and baseline_required and base_val is None:
            reason = f"metric {spec.metric!r} missing/non-finite on candidate and baseline"
        elif cand_val is None:
            reason = f"metric {spec.metric!r} missing/non-finite on candidate"
        else:
            reason = f"metric {spec.metric!r} missing/non-finite on baseline"
    elif (
        d_cand is None or d_cand < 0.0 or (d_base is not None and d_base <= 0.0 and d_cand < d_base)
    ):
        gate_status = "headroom_breach"
        reason = f"candidate breached bound on {spec.metric!r} (d_g={d_cand!r})"
    elif (
        (
            thresholds.max_utilization_gate is not None
            and u_cand is not None
            and u_cand > thresholds.max_utilization_gate
        )
        or (margin_burn is not None and margin_burn > thresholds.max_margin_burn_gate)
        or (
            thresholds.max_remaining_burn_gate is not None
            and remaining_headroom_burn is not None
            and remaining_headroom_burn > thresholds.max_remaining_burn_gate
        )
    ):
        gate_status = "gate_exceeded"
        reason = f"gate threshold exceeded on {spec.metric!r}"
    elif (
        (u_cand is not None and u_cand >= thresholds.max_utilization_warn)
        or (margin_burn is not None and margin_burn > thresholds.max_margin_burn_warn)
        or (
            thresholds.max_remaining_burn_warn is not None
            and remaining_headroom_burn is not None
            and remaining_headroom_burn > thresholds.max_remaining_burn_warn
        )
    ):
        gate_status = "warn"
        reason = f"warning threshold reached on {spec.metric!r}"
    elif d_base is not None and d_base < 0.0 and d_cand >= 0.0:
        gate_status = "headroom_recovered"
    elif d_base is not None and d_base == 0.0 and d_cand == 0.0:
        gate_status = "zero_headroom_flat"
    else:
        gate_status = "clean"

    return RatchetGateResult(
        metric=spec.metric,
        op=spec.op,
        span_mode=span_mode,
        gate_status=gate_status,
        candidate_value=cand_val,
        baseline_value=base_val,
        limit=spec.limit,
        lower=spec.lower,
        upper=spec.upper,
        safe_origin=ref0,
        headroom_distance=d_cand,
        baseline_headroom_distance=d_base,
        utilization=u_cand,
        baseline_utilization=u_base,
        margin_burn=margin_burn,
        remaining_headroom_burn=remaining_headroom_burn,
        baseline_headroom_zero=baseline_headroom_zero,
        reason=reason,
    )


def _burned_sort_key(gate: dict[str, Any]) -> tuple[bool, float, bool, float, str]:
    mb = gate.get("margin_burn")
    ut = gate.get("utilization")
    return (
        mb is None,
        -(mb if mb is not None else 0.0),
        ut is None,
        -(ut if ut is not None else 0.0),
        str(gate.get("metric", "")),
    )


def evaluate_run_ratchet(
    sidecar: Sidecar,
    cand_results: dict[str, Any],
    *,
    base_results: dict[str, Any] | None = None,
    baseline_run_id: str = "",
    baseline_status: str = "none",
    baseline_reason: str = "",
    project_cfg: RatchetConfig | None = None,
) -> RatchetEvaluation | None:
    """Evaluate fractional margin-burn ratchets for a candidate run (pure; no I/O)."""
    eff = effective_ratchet_block(sidecar, project_cfg=project_cfg)
    if eff is None:
        return None

    gates_map, conflicts = resolve_ratchet_gates(sidecar)
    if conflicts:
        # Fail closed if a polarity conflict somehow reached evaluation time.
        conflict_msgs = "; ".join(msg for _, msg in conflicts)
        return RatchetEvaluation(
            status="baseline_invalid",
            pareto_quadrant="standalone_limit_only",
            baseline_ref=eff.baseline_ref,
            baseline_run_id=baseline_run_id,
            baseline_status="invalid",
            baseline_reason=conflict_msgs,
            objective=eff.objective,
            objective_direction=eff.objective_direction,
            justified=has_valid_ratchet_justification(eff),
            justification=eff.justification,
            justification_owner=eff.justification_owner,
            thresholds={
                "max_margin_burn_warn": eff.max_margin_burn_warn,
                "max_margin_burn_gate": eff.max_margin_burn_gate,
                "max_utilization_warn": eff.max_utilization_warn,
                "max_utilization_gate": eff.max_utilization_gate,
                "max_remaining_burn_warn": eff.max_remaining_burn_warn,
                "max_remaining_burn_gate": eff.max_remaining_burn_gate,
            },
        )

    baseline_required = baseline_status == "ok"
    gate_results: list[RatchetGateResult] = [
        _evaluate_gate(
            spec,
            cand_results,
            base_results if baseline_status == "ok" else None,
            baseline_required=baseline_required,
            thresholds=eff,
        )
        for spec in gates_map.values()
    ]

    status_pool = {g.gate_status for g in gate_results}
    if baseline_status == "invalid":
        status_pool.add("baseline_invalid")
    elif baseline_status == "deferred":
        status_pool.add("baseline_deferred")

    overall_status = "clean"
    for candidate_status in STATUS_PRECEDENCE:
        if candidate_status in status_pool:
            overall_status = candidate_status
            break

    finite_burns = [g.margin_burn for g in gate_results if g.margin_burn is not None]
    max_margin_burn = max(finite_burns) if finite_burns else None

    finite_rem_burns = [
        g.remaining_headroom_burn for g in gate_results if g.remaining_headroom_burn is not None
    ]
    max_rem_burn = max(finite_rem_burns) if finite_rem_burns else None

    finite_utils = [g.utilization for g in gate_results if g.utilization is not None]
    max_utilization = max(finite_utils) if finite_utils else None

    zero_headroom_breach_count = sum(
        1 for g in gate_results if g.baseline_headroom_zero and g.gate_status == "headroom_breach"
    )
    missing_gates = tuple(g.metric for g in gate_results if g.gate_status == "metric_missing")

    gate_dicts = [g.to_dict() for g in gate_results]
    burned_dicts = [
        gd
        for gd in gate_dicts
        if gd["gate_status"] in _BURNED_GATE_STATUSES
        or (gd["margin_burn"] is not None and gd["margin_burn"] > 0.0)
    ]
    burned_dicts.sort(key=_burned_sort_key)

    cand_obj = (
        _finite_number(_lookup_metric(cand_results, eff.objective)) if eff.objective else None
    )
    base_obj = (
        _finite_number(_lookup_metric(base_results, eff.objective))
        if eff.objective and baseline_status == "ok" and base_results is not None
        else None
    )
    obj_delta: float | None = None
    obj_rel_gain: float | None = None

    if not eff.baseline_ref or baseline_status in ("none", "deferred", "invalid"):
        pareto_quadrant = "standalone_limit_only"
    elif not eff.objective:
        pareto_quadrant = "no_objective"
    elif not eff.objective_direction:
        pareto_quadrant = "objective_direction_unset"
    elif cand_obj is None or base_obj is None:
        pareto_quadrant = "no_objective"
    else:
        obj_delta = cand_obj - base_obj
        if abs(base_obj) > 0.0:
            obj_rel_gain = (
                (cand_obj - base_obj) / abs(base_obj)
                if eff.objective_direction == "max"
                else (base_obj - cand_obj) / abs(base_obj)
            )
        improved_obj = (
            cand_obj > base_obj if eff.objective_direction == "max" else cand_obj < base_obj
        )
        burned_margin = (
            (max_margin_burn is not None and max_margin_burn > 0.0)
            or any(g.gate_status in {"gate_exceeded", "headroom_breach"} for g in gate_results)
            or any(
                g.remaining_headroom_burn is not None and g.remaining_headroom_burn > 0.0
                for g in gate_results
                if g.span_mode == "baseline_relative"
            )
        )
        blocked_status = overall_status in {
            "headroom_breach",
            "gate_exceeded",
            "metric_missing",
            "baseline_invalid",
        }
        recovered_or_reduced_burn = (
            max_margin_burn is not None and max_margin_burn < 0.0 and not blocked_status
        )
        if improved_obj and not burned_margin and not blocked_status:
            pareto_quadrant = "strict_improvement"
        elif improved_obj and burned_margin:
            pareto_quadrant = "headroom_tradeoff"
        elif not improved_obj and recovered_or_reduced_burn:
            pareto_quadrant = "headroom_investment"
        elif not improved_obj and burned_margin:
            pareto_quadrant = "strict_regression"
        else:
            pareto_quadrant = "neutral"

    return RatchetEvaluation(
        status=overall_status,
        pareto_quadrant=pareto_quadrant,
        baseline_ref=eff.baseline_ref,
        baseline_run_id=baseline_run_id,
        baseline_status=baseline_status,
        baseline_reason=baseline_reason,
        objective=eff.objective,
        objective_direction=eff.objective_direction,
        candidate_objective=cand_obj,
        baseline_objective=base_obj,
        objective_delta=obj_delta,
        objective_rel_gain=obj_rel_gain,
        max_margin_burn=max_margin_burn,
        max_remaining_headroom_burn=max_rem_burn,
        zero_headroom_breach_count=zero_headroom_breach_count,
        max_utilization=max_utilization,
        justified=has_valid_ratchet_justification(eff),
        justification=eff.justification,
        justification_owner=eff.justification_owner,
        missing_gates=missing_gates,
        gates=tuple(gate_results),
        burned_gates=tuple(burned_dicts),
        thresholds={
            "max_margin_burn_warn": eff.max_margin_burn_warn,
            "max_margin_burn_gate": eff.max_margin_burn_gate,
            "max_utilization_warn": eff.max_utilization_warn,
            "max_utilization_gate": eff.max_utilization_gate,
            "max_remaining_burn_warn": eff.max_remaining_burn_warn,
            "max_remaining_burn_gate": eff.max_remaining_burn_gate,
        },
    )


def resolve_ratchet_baseline(
    baseline_ref: str,
    catalog_dir: Path | None,
    *,
    project_slug: str = "",
    db: Any | None = None,
    cool_runs: list[Any] | None = None,
    workspace_root: Path | None = None,
    allow_deferred: bool = False,
) -> tuple[str, Any | None, dict[str, Any], str]:
    """Resolve and validate ``baseline_ref`` for ratchet evaluation.

    Returns ``(baseline_status, baseline_run, baseline_results, reason)`` where
    ``baseline_status`` is one of ``"none" | "ok" | "deferred" | "invalid"``.
    """
    ref = (baseline_ref or "").strip()
    if not ref:
        return "none", None, {}, ""
    if len(ref) < 8:
        return (
            "invalid",
            None,
            {},
            f"baseline_ref {ref!r} must be at least 8 characters",
        )
    if catalog_dir is None:
        if allow_deferred:
            return "deferred", None, {}, "catalog directory unavailable"
        return "invalid", None, {}, "catalog directory unavailable"

    no_ingest = os.environ.get("BTH_NO_INGEST") == "1" or bool(
        os.environ.get("SLURM_JOB_ID", "").strip()
    )

    base_run: Any | None = None
    if db is not None:
        from bathos.query import _escape_like, _row_to_run

        try:
            cur = db.execute("SELECT * FROM runs WHERE id = ?", [ref])
            cols = [d[0] for d in cur.description] if cur.description else []
            row = cur.fetchone()
            if row is not None:
                base_run = _row_to_run(row, cols)
            else:
                cur2 = db.execute(
                    "SELECT * FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'",
                    [_escape_like(ref)],
                )
                cols2 = [d[0] for d in cur2.description] if cur2.description else []
                rows2 = cur2.fetchall()
                if len(rows2) > 1:
                    return (
                        "invalid",
                        None,
                        {},
                        f"baseline_ref {ref!r} matches multiple runs in catalog",
                    )
                if len(rows2) == 1:
                    base_run = _row_to_run(rows2[0], cols2)
        except Exception as exc:
            if allow_deferred:
                return "deferred", None, {}, f"catalog database unavailable ({exc})"
            base_run = None

    if base_run is None:
        if no_ingest and allow_deferred:
            # Under SLURM / BTH_NO_INGEST=1, inspect cool fragments without touching warm DuckDB.
            try:
                from bathos.catalog import read_runs

                pool = cool_runs if cool_runs is not None else read_runs(catalog_dir)
                matches = [r for r in pool if r.id.startswith(ref)]
                if len(matches) > 1:
                    return (
                        "invalid",
                        None,
                        {},
                        f"baseline_ref {ref!r} matches multiple cool runs",
                    )
                if len(matches) == 1:
                    base_run = matches[0]
            except Exception:
                base_run = None
            if base_run is None:
                return (
                    "deferred",
                    None,
                    {},
                    "baseline lookup deferred under BTH_NO_INGEST=1 / SLURM",
                )
        else:
            from bathos.query import AmbiguousRunId, lookup_run

            try:
                base_run = lookup_run(ref, catalog_dir, cool_runs=cool_runs)
            except AmbiguousRunId:
                return (
                    "invalid",
                    None,
                    {},
                    f"baseline_ref {ref!r} matches multiple runs in catalog",
                )
            except Exception as exc:
                if allow_deferred:
                    return "deferred", None, {}, f"baseline lookup deferred ({exc})"
                return "invalid", None, {}, f"baseline lookup failed ({exc})"

    if base_run is None:
        if allow_deferred and no_ingest:
            return (
                "deferred",
                None,
                {},
                "baseline lookup deferred under BTH_NO_INGEST=1 / SLURM",
            )
        return "invalid", None, {}, f"baseline run {ref!r} not found in catalog"

    if getattr(base_run, "status", "") != "completed":
        return (
            "invalid",
            base_run,
            {},
            f"baseline run {base_run.id[:8]} has status {getattr(base_run, 'status', '')!r}, expected 'completed'",
        )
    if getattr(base_run, "exit_code", None) != 0:
        return (
            "invalid",
            base_run,
            {},
            f"baseline run {base_run.id[:8]} exited with code {getattr(base_run, 'exit_code', None)}",
        )
    base_slug = str(getattr(base_run, "project_slug", "") or "")
    if project_slug and base_slug and base_slug != project_slug:
        return (
            "invalid",
            base_run,
            {},
            f"baseline run {base_run.id[:8]} belongs to project {base_slug!r}, expected {project_slug!r}",
        )

    if not no_ingest:
        try:
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                [base_run.id],
                catalog_dir,
                db=db,
                workspace_root=workspace_root,
            )
            v = v_map.get(base_run.id)
            if v is not None and v.is_hidden:
                return (
                    "invalid",
                    base_run,
                    {},
                    f"baseline run {base_run.id[:8]} is hidden ({v.state}: {v.reason or ''})",
                )
        except Exception as exc:
            if allow_deferred:
                return "deferred", None, {}, f"validity check deferred ({exc})"

    from bathos.validate import read_run_result_metadata

    base_results = read_run_result_metadata(base_run, catalog_dir, db=db)
    return "ok", base_run, base_results, ""


def evaluate_run_ratchet_from_catalog(
    sidecar: Sidecar,
    cand_results: dict[str, Any],
    *,
    catalog_dir: Path | None,
    project_slug: str = "",
    workspace_root: Path | None = None,
    db: Any | None = None,
    cool_runs: list[Any] | None = None,
    allow_deferred: bool = False,
) -> RatchetEvaluation | None:
    """Resolve config + baseline and evaluate fractional margin-burn ratchets for a run."""
    project_cfg: RatchetConfig | None = None
    if workspace_root is not None:
        with contextlib.suppress(Exception):
            project_cfg = load_ratchet_config(workspace_root)
    eff = effective_ratchet_block(sidecar, project_cfg=project_cfg)
    if eff is None:
        return None

    b_status, b_run, b_results, b_reason = resolve_ratchet_baseline(
        eff.baseline_ref,
        catalog_dir,
        project_slug=project_slug,
        db=db,
        cool_runs=cool_runs,
        workspace_root=workspace_root,
        allow_deferred=allow_deferred,
    )
    return evaluate_run_ratchet(
        sidecar,
        cand_results,
        base_results=b_results if b_status == "ok" else None,
        baseline_run_id=getattr(b_run, "id", "") if b_run is not None else "",
        baseline_status=b_status,
        baseline_reason=b_reason,
        project_cfg=project_cfg,
    )


def evaluate_campaign_ratchets(
    runs: list[Any],
    *,
    catalog_dir: Path | None,
    workspace_root: Path | None,
    db: Any | None = None,
    log_mode: bool = False,
) -> dict[str, Any]:
    """Deterministically recompute ratchet evaluations for non-hidden counted campaign runs.

    Uses each run's frozen run-time sidecar (`resolve_run_sidecar`) and persisted result
    metadata (`read_run_result_metadata`), never trusting post-hoc disk edits or unverified
    stored ratchet blobs.
    """
    from bathos.breakdown_gate import Unresolvable, resolve_run_sidecar
    from bathos.catalog import read_runs
    from bathos.direction import _resolve_project_slug
    from bathos.obligations import _read as read_obligation
    from bathos.obligations import ledger_dir
    from bathos.validate import read_run_result_metadata
    from bathos.validity import resolve_validity

    empty = {
        "active": False,
        "runs_evaluated": 0,
        "max_margin_burn": None,
        "max_utilization": None,
        "worst_run_id": "",
        "headroom_tradeoff_count": 0,
        "deferred_count": 0,
        "unattested_burn_runs": [],
        "pareto_runs": [],
    }
    if not runs:
        return empty

    ws_root = workspace_root
    project_cfg = RatchetConfig()
    if ws_root is not None:
        with contextlib.suppress(Exception):
            project_cfg = load_ratchet_config(ws_root)

    run_ids = [r.id for r in runs]
    hidden_ids: set[str] = set()
    if catalog_dir is not None and run_ids:
        with contextlib.suppress(Exception):
            v_map = resolve_validity(run_ids, catalog_dir, db=db, workspace_root=ws_root)
            hidden_ids = {rid for rid, v in v_map.items() if v.is_hidden}

    cool_runs = read_runs(catalog_dir) if catalog_dir is not None else None
    enforce_active = bool(project_cfg.enforce or os.environ.get("BTH_RATCHET_ENFORCE") == "1")
    fallback_slug = _resolve_project_slug(ws_root)
    any_sidecar_ratchet = False

    pareto_runs: list[dict[str, Any]] = []
    unattested: list[dict[str, Any]] = []
    burns: list[float] = []
    utils: list[float] = []
    worst_run_id = ""
    worst_score: tuple[int, float, float] | None = None
    tradeoff_count = 0
    deferred_count = 0

    for run in runs:
        if run.id in hidden_ids:
            continue
        resolved = (
            resolve_run_sidecar(run, ws_root, db=db, log_mode=log_mode)
            if ws_root is not None
            else None
        )
        if resolved is None:
            continue
        if isinstance(resolved, Unresolvable):
            # If the run had stored ratchet metadata or project-wide enforcement is enabled, fail closed.
            raw_meta = read_run_result_metadata(run, catalog_dir, db=db)
            if (isinstance(raw_meta, dict) and "ratchet" in raw_meta) or (
                project_cfg.enabled and enforce_active
            ):
                any_sidecar_ratchet = True
                unattested.append(
                    {
                        "run_id": run.id,
                        "status": "baseline_invalid",
                        "reason": f"frozen sidecar unresolvable: {resolved.reason}",
                        "pareto_quadrant": "standalone_limit_only",
                        "max_margin_burn": None,
                        "max_utilization": None,
                        "burned_gates": [],
                    }
                )
            continue

        if resolved.ratchet is not None:
            any_sidecar_ratchet = True

        eff = effective_ratchet_block(resolved, project_cfg=project_cfg)
        if eff is None:
            continue

        cand_results = read_run_result_metadata(run, catalog_dir, db=db)
        run_slug = str(getattr(run, "project_slug", "") or "").strip() or fallback_slug
        b_status, b_run, b_results, b_reason = resolve_ratchet_baseline(
            eff.baseline_ref,
            catalog_dir,
            project_slug=run_slug,
            db=db,
            cool_runs=cool_runs,
            workspace_root=ws_root,
            allow_deferred=False,
        )
        ev = evaluate_run_ratchet(
            resolved,
            cand_results,
            base_results=b_results if b_status == "ok" else None,
            baseline_run_id=getattr(b_run, "id", "") if b_run is not None else "",
            baseline_status=b_status,
            baseline_reason=b_reason,
            project_cfg=project_cfg,
        )
        if ev is None:
            continue

        if ev.max_margin_burn is not None:
            burns.append(ev.max_margin_burn)
        if ev.max_utilization is not None:
            utils.append(ev.max_utilization)
        if ev.pareto_quadrant == "headroom_tradeoff":
            tradeoff_count += 1
        if ev.status == "baseline_deferred":
            deferred_count += 1

        sev_rank = (
            len(STATUS_PRECEDENCE) - STATUS_PRECEDENCE.index(ev.status)
            if ev.status in STATUS_PRECEDENCE
            else 0
        )
        score = (
            sev_rank,
            ev.max_margin_burn if ev.max_margin_burn is not None else -1.0,
            ev.max_utilization if ev.max_utilization is not None else -1.0,
        )
        if worst_score is None or score > worst_score:
            worst_score = score
            worst_run_id = run.id

        discharged_pm = False
        if ws_root is not None:
            ob = read_obligation(ledger_dir(ws_root) / f"run_{run.id}_margin_burn.json")
            discharged_pm = ob is not None and not ob.is_open

        pareto_runs.append(
            {
                "run_id": run.id,
                "status": ev.status,
                "pareto_quadrant": ev.pareto_quadrant,
                "objective": ev.objective,
                "objective_rel_gain": _clean_float(ev.objective_rel_gain),
                "objective_delta": _clean_float(ev.objective_delta),
                "max_margin_burn": _clean_float(ev.max_margin_burn),
                "max_remaining_headroom_burn": _clean_float(ev.max_remaining_headroom_burn),
                "max_utilization": _clean_float(ev.max_utilization),
                "justified": ev.justified,
                "discharged_by_postmortem": discharged_pm,
                "burned_gates": [dict(bg) for bg in ev.burned_gates],
                "missing_gates": list(ev.missing_gates),
                "baseline_reason": ev.baseline_reason,
            }
        )

        if ev.status in UNATTESTED_RATCHET_STATUSES and not ev.justified and not discharged_pm:
            unattested.append(
                {
                    "run_id": run.id,
                    "status": ev.status,
                    "reason": ev.baseline_reason
                    or "; ".join(
                        g.reason for g in ev.gates if g.gate_status in UNATTESTED_RATCHET_STATUSES
                    )
                    or ev.status,
                    "pareto_quadrant": ev.pareto_quadrant,
                    "max_margin_burn": _clean_float(ev.max_margin_burn),
                    "max_utilization": _clean_float(ev.max_utilization),
                    "burned_gates": [dict(bg) for bg in ev.burned_gates],
                }
            )

    return {
        "active": bool(enforce_active or any_sidecar_ratchet),
        "runs_evaluated": len(pareto_runs),
        "max_margin_burn": max(burns) if burns else None,
        "max_utilization": max(utils) if utils else None,
        "worst_run_id": worst_run_id,
        "headroom_tradeoff_count": tradeoff_count,
        "deferred_count": deferred_count,
        "unattested_burn_runs": unattested,
        "pareto_runs": pareto_runs,
    }


def merge_ratchet_metadata(raw_metadata: str | None, eval_dict: dict[str, Any]) -> str:
    """Safely insert ``metadata['ratchet'] = eval_dict`` into a JSON metadata string (allow_nan=False)."""
    parsed: dict[str, Any] = {}
    if raw_metadata and raw_metadata.strip():
        try:
            loaded = json.loads(raw_metadata)
            if isinstance(loaded, dict):
                parsed = loaded
        except (json.JSONDecodeError, TypeError):
            parsed = {}
    parsed["ratchet"] = _sanitize_json(eval_dict)
    return json.dumps(parsed, allow_nan=False)
