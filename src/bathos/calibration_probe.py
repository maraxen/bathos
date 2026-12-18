"""Calibration & dynamic-range probe summaries and confirmatory gating (idea-004).

Exploratory/calibrating runs with ``stage_name = "calibration"`` (``[calibrate]``)
produce an intuition-building ``CalibrationProbeSummary`` (baseline floor vs positive
ceiling, working dynamic range, saturation onset, SNR/separation curve across rungs,
MDE, and expiry/validity provenance) without ever being blocked by ``uncertain``
calibration status. Confirmatory and harder stages fail closed via
``evaluate_calibration_gate`` whenever required calibration provenance is missing,
uncertain, expired, hidden, polarity-inconsistent, or mismatched.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bathos.sidecar import (
    CalibrateBlock,
    Sidecar,
    SidecarKind,
    parse_source,
    resolve_epistemic_class,
)

logger = logging.getLogger(__name__)

_LOWER_IS_BETTER_RE = re.compile(
    r"(?:^|_)(?:rmsd|rmse|mae|mse|loss|err|error|fdr|fpr|fnr|pval|p_value|perplexity|latency|runtime|cost)(?:$|_)",
    re.IGNORECASE,
)

_PLACEHOLDER_EXACT = frozenset(
    {"", "todo", "tbd", "fixme", "n/a", "na", "none", "unknown", "placeholder", "...", "-"}
)
_PLACEHOLDER_SEARCH_RE = re.compile(
    r"\$\{|"
    r"\b(?:TODO|TBD|FIXME)\b|"
    r"\bN/A\b|"
    r"<(?:\.\.\.|[A-Za-z_](?:[A-Za-z0-9_.: -]*[A-Za-z0-9_.])?)>",
    re.IGNORECASE,
)


def is_placeholder_text(text: str | None) -> bool:
    """Return True if ``text`` is empty or a template/placeholder string."""
    if not text or not isinstance(text, str):
        return True
    stripped = text.strip()
    if stripped.lower() in _PLACEHOLDER_EXACT:
        return True
    return _PLACEHOLDER_SEARCH_RE.search(stripped) is not None


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _extract_field(data: dict[str, Any], field_path: str) -> tuple[bool, Any]:
    if not field_path:
        return False, None
    if field_path in data:
        return True, data[field_path]
    if "." in field_path:
        cur: Any = data
        for part in field_path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return False, None
            cur = cur[part]
        return True, cur
    return False, None


def _extract_first_finite(data: dict[str, Any], *field_names: str) -> float | None:
    for fname in field_names:
        if not fname:
            continue
        found, val = _extract_field(data, fname)
        if found:
            num = _finite_float(val)
            if num is not None:
                return num
    return None


def _parse_ts(ts: Any) -> datetime | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    if isinstance(ts, str) and ts.strip():
        try:
            dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _normalize_sweep_rungs(
    raw_sweep: Any,
    baseline_floor: float | None,
    *,
    workspace_root: Path | None = None,
) -> list[dict[str, float]]:
    """Normalize a list of sweep points (or JSON file path) into float-valued rung dicts."""
    payload = raw_sweep
    if isinstance(raw_sweep, str) and raw_sweep.strip():
        p = Path(raw_sweep.strip())
        if not p.is_absolute() and workspace_root is not None:
            p = workspace_root / p
        if p.is_file():
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
    if isinstance(payload, dict):
        for key in ("points", "rungs", "sweep_points", "snr_across_range"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        return []

    rungs: list[dict[str, float]] = []
    for idx, item in enumerate(payload):
        if not isinstance(item, dict):
            continue
        rung: dict[str, float] = {}
        lvl = _finite_float(item.get("level"))
        if lvl is None:
            lvl = float(idx)
        rung["level"] = lvl
        sig = _finite_float(item.get("signal"))
        if sig is None:
            sig = _finite_float(item.get("value"))
        if sig is not None:
            rung["signal"] = sig
        noise = _finite_float(item.get("noise"))
        if noise is None:
            noise = _finite_float(item.get("std"))
        if noise is not None:
            rung["noise"] = noise
        snr = _finite_float(item.get("snr"))
        if snr is None and sig is not None and noise is not None and noise > 0:
            if baseline_floor is not None:
                snr = abs(sig - baseline_floor) / noise
            else:
                snr = abs(sig) / noise
        if snr is not None:
            rung["snr"] = snr
        sep = _finite_float(item.get("separation"))
        if sep is None and sig is not None and baseline_floor is not None:
            sep = abs(sig - baseline_floor)
        if sep is not None:
            rung["separation"] = sep
        if "signal" in rung or "snr" in rung or "separation" in rung:
            rungs.append(rung)
    return rungs


def _compute_ratio(floor_val: float | None, ceil_val: float | None) -> float | None:
    if floor_val is None or ceil_val is None:
        return None
    if floor_val == 0.0 or ceil_val == 0.0:
        return None
    # Ratio is well-defined when both values share sign (non-zero, not crossing zero).
    if floor_val * ceil_val <= 0:
        return None
    abs_hi = max(abs(floor_val), abs(ceil_val))
    abs_lo = min(abs(floor_val), abs(ceil_val))
    if abs_lo == 0.0:
        return None
    ratio = abs_hi / abs_lo
    return ratio if math.isfinite(ratio) else None


@dataclass(frozen=True)
class CalibrationProbeSummary:
    """Structured summary of a calibration/dynamic-range probe run (idea-004)."""

    run_id: str
    quantity: str = ""
    metric: str = ""
    polarity: str = ""
    baseline_floor: float | None = None
    positive_ceiling: float | None = None
    working_range_min: float | None = None
    working_range_max: float | None = None
    dynamic_range_span: float | None = None
    dynamic_range_ratio: float | None = None
    saturation_onset: float | None = None
    mde: float | None = None
    snr_across_range: list[dict[str, float]] = field(default_factory=list)
    established: bool = False
    uncertain_reasons: tuple[str, ...] = ()
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "quantity": self.quantity,
            "metric": self.metric,
            "polarity": self.polarity,
            "baseline_floor": self.baseline_floor,
            "positive_ceiling": self.positive_ceiling,
            "working_range_min": self.working_range_min,
            "working_range_max": self.working_range_max,
            "dynamic_range_span": self.dynamic_range_span,
            "dynamic_range_ratio": self.dynamic_range_ratio,
            "saturation_onset": self.saturation_onset,
            "mde": self.mde,
            "snr_across_range": [dict(r) for r in self.snr_across_range],
            "established": self.established,
            "uncertain_reasons": list(self.uncertain_reasons),
            "provenance": dict(self.provenance),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CalibrationProbeSummary:
        return cls(
            run_id=str(data.get("run_id", "")),
            quantity=str(data.get("quantity", "")),
            metric=str(data.get("metric", "")),
            polarity=str(data.get("polarity", "")),
            baseline_floor=_finite_float(data.get("baseline_floor")),
            positive_ceiling=_finite_float(data.get("positive_ceiling")),
            working_range_min=_finite_float(data.get("working_range_min")),
            working_range_max=_finite_float(data.get("working_range_max")),
            dynamic_range_span=_finite_float(data.get("dynamic_range_span")),
            dynamic_range_ratio=_finite_float(data.get("dynamic_range_ratio")),
            saturation_onset=_finite_float(data.get("saturation_onset")),
            mde=_finite_float(data.get("mde")),
            snr_across_range=[
                {str(k): float(v) for k, v in r.items() if _finite_float(v) is not None}
                for r in (data.get("snr_across_range") or [])
                if isinstance(r, dict)
            ],
            established=bool(data.get("established", False)),
            uncertain_reasons=tuple(str(x) for x in (data.get("uncertain_reasons") or ())),
            provenance=dict(data.get("provenance") or {}),
        )


def lookup_run_with_db(
    run_ref: str,
    catalog_dir: Path | None,
    *,
    db: Any = None,
) -> tuple[Any | None, str | None]:
    """Look up a run by ID/prefix using an existing DuckDB `db` if given, else `get_run`."""
    ref = run_ref.strip()
    if ref.startswith("run:"):
        parts = ref.split(":")
        ref = parts[1] if len(parts) >= 2 else ref
    if not ref:
        return None, "calibration_run_not_found"

    if db is not None:
        from bathos.query import _escape_like, _row_to_run

        try:
            cur = db.execute("SELECT * FROM runs WHERE id = ?", [ref])
            cols = [d[0] for d in cur.description] if cur.description else []
            row = cur.fetchone()
            if row is not None:
                return _row_to_run(row, cols), None
            if len(ref) >= 4:
                cur2 = db.execute(
                    "SELECT * FROM runs WHERE id LIKE ? || '%' ESCAPE '\\'",
                    [_escape_like(ref)],
                )
                cols2 = [d[0] for d in cur2.description] if cur2.description else []
                rows2 = cur2.fetchall()
                if len(rows2) > 1:
                    return None, "calibration_run_ambiguous"
                if len(rows2) == 1:
                    return _row_to_run(rows2[0], cols2), None
        except Exception as exc:
            logger.debug("Warm calibration run lookup failed for %r: %s", ref, exc)
        if catalog_dir is not None:
            from bathos.catalog import read_runs

            try:
                all_cool = read_runs(catalog_dir)
                exact = [r for r in all_cool if r.id == ref]
                if exact:
                    return exact[0], None
                if len(ref) >= 4:
                    matches = [r for r in all_cool if r.id.startswith(ref)]
                    if len(matches) > 1:
                        return None, "calibration_run_ambiguous"
                    if len(matches) == 1:
                        return matches[0], None
            except Exception as exc:
                logger.debug("Cool calibration run lookup failed for %r: %s", ref, exc)
        return None, "calibration_run_not_found"

    if catalog_dir is None:
        return None, "catalog_unavailable"
    from bathos.query import AmbiguousRunId, get_run

    try:
        run_obj = get_run(ref, catalog_dir, allow_cool_fallback=True, include_superseded=True)
    except AmbiguousRunId:
        return None, "calibration_run_ambiguous"
    except Exception:
        return None, "calibration_run_lookup_error"
    if run_obj is None:
        return None, "calibration_run_not_found"
    return run_obj, None


def _resolve_run_and_sidecar(
    run_id_or_obj: Any,
    catalog_dir: Path | None,
    *,
    sidecar: Sidecar | None = None,
    workspace_root: Path | None = None,
    db: Any = None,
) -> tuple[Any | None, Sidecar | None, str | None]:
    run_obj = None
    if isinstance(run_id_or_obj, str):
        run_obj, lookup_err = lookup_run_with_db(run_id_or_obj, catalog_dir, db=db)
        if run_obj is None:
            return None, sidecar, lookup_err
    else:
        run_obj = run_id_or_obj

    resolved_sidecar = sidecar
    if resolved_sidecar is None and run_obj is not None:
        ws = workspace_root
        if ws is None:
            from bathos.workspace import resolve_workspace

            try:
                ws = resolve_workspace(Path.cwd()).fs_root
            except Exception:
                ws = Path.cwd()
        from bathos.breakdown_gate import Unresolvable, resolve_run_sidecar
        from bathos.index import catalog_readable, connect_read
        from bathos.runlog.mode import is_log_mode

        local_db = db
        owns_db = False
        log_mode = False
        if catalog_dir is not None:
            log_mode = is_log_mode(catalog_dir)
            if local_db is None and log_mode and catalog_readable(catalog_dir):
                local_db = connect_read(catalog_dir, read_only=True)
                owns_db = True
        try:
            res = resolve_run_sidecar(run_obj, ws, db=local_db, log_mode=log_mode)
            if isinstance(res, Sidecar):
                resolved_sidecar = res
            elif isinstance(res, Unresolvable):
                return run_obj, None, f"sidecar_unverifiable: {res.reason}"
        finally:
            if owns_db and local_db is not None:
                local_db.close()

    return run_obj, resolved_sidecar, None


def summarize_calibration_probe(
    run_id_or_obj: Any,
    catalog_dir: Path | None = None,
    *,
    sidecar: Sidecar | None = None,
    result_dict: dict[str, Any] | None = None,
    now: datetime | None = None,
    workspace_root: Path | None = None,
    db: Any = None,
) -> CalibrationProbeSummary:
    """Compute an intuition-building ``CalibrationProbeSummary`` for a calibration run."""
    run_obj, resolved_sidecar, lookup_err = _resolve_run_and_sidecar(
        run_id_or_obj, catalog_dir, sidecar=sidecar, workspace_root=workspace_root, db=db
    )
    if run_obj is None:
        rid = str(run_id_or_obj) if isinstance(run_id_or_obj, str) else ""
        return CalibrationProbeSummary(
            run_id=rid,
            established=False,
            uncertain_reasons=(lookup_err or "calibration_run_not_found",),
        )
    if lookup_err:
        return CalibrationProbeSummary(
            run_id=getattr(run_obj, "id", ""),
            established=False,
            uncertain_reasons=(lookup_err,),
        )

    if result_dict is None:
        if catalog_dir is not None:
            from bathos.validate import read_run_result_metadata

            result_dict = read_run_result_metadata(run_obj, catalog_dir, db=db)
        else:
            raw_meta = getattr(run_obj, "metadata", None)
            if isinstance(raw_meta, dict):
                result_dict = raw_meta
            elif isinstance(raw_meta, str) and raw_meta.strip():
                try:
                    parsed = json.loads(raw_meta)
                    result_dict = parsed if isinstance(parsed, dict) else {}
                except (json.JSONDecodeError, TypeError):
                    result_dict = {}
            else:
                result_dict = {}

    cal = (
        resolved_sidecar.calibrate
        if resolved_sidecar is not None and resolved_sidecar.calibrate is not None
        else CalibrateBlock(quantity="")
    )

    metric = cal.metric
    if not metric and resolved_sidecar is not None and resolved_sidecar.result_schema:
        for col, col_type in resolved_sidecar.result_schema.items():
            if col_type in ("float", "int"):
                metric = col
                break

    baseline_floor = _extract_first_finite(
        result_dict,
        cal.baseline_floor_field,
        "baseline_floor",
        "floor",
    )
    positive_ceiling = _extract_first_finite(
        result_dict,
        cal.positive_ceiling_field,
        "positive_ceiling",
        "ceiling",
    )
    saturation_onset = _extract_first_finite(
        result_dict,
        cal.saturation_onset_field,
        "saturation_onset",
    )
    mde = _extract_first_finite(
        result_dict,
        "mde",
        "min_detectable_effect",
        "noise_floor",
    )
    top_snr = _extract_first_finite(result_dict, cal.snr_field, "snr")

    raw_sweep: Any = None
    if cal.sweep_points_field:
        found_sw, raw_sw = _extract_field(result_dict, cal.sweep_points_field)
        raw_sweep = raw_sw if found_sw else cal.sweep_points_field
    if raw_sweep is None:
        raw_sweep = result_dict.get("snr_across_range") or result_dict.get("sweep_points")

    snr_across_range = _normalize_sweep_rungs(
        raw_sweep, baseline_floor, workspace_root=workspace_root
    )
    if not snr_across_range and top_snr is not None and positive_ceiling is not None:
        # Keep explicit snr scalar accessible even when no multi-rung sweep was emitted.
        pass

    # Polarity resolution
    polarity = cal.polarity
    if not polarity:
        if (
            baseline_floor is not None
            and positive_ceiling is not None
            and baseline_floor != positive_ceiling
        ):
            polarity = (
                "lower_is_better" if positive_ceiling < baseline_floor else "higher_is_better"
            )
        elif metric and _LOWER_IS_BETTER_RE.search(metric):
            polarity = "lower_is_better"
        elif metric:
            polarity = "higher_is_better"

    working_range_min: float | None = None
    working_range_max: float | None = None
    dynamic_range_span: float | None = None
    dynamic_range_ratio: float | None = None

    if baseline_floor is not None and positive_ceiling is not None:
        working_range_min = min(baseline_floor, positive_ceiling)
        working_range_max = max(baseline_floor, positive_ceiling)
        dynamic_range_span = abs(positive_ceiling - baseline_floor)
        dynamic_range_ratio = _compute_ratio(baseline_floor, positive_ceiling)
    elif len(snr_across_range) >= 2:
        sigs = [r["signal"] for r in snr_across_range if "signal" in r]
        if len(sigs) >= 2:
            working_range_min = min(sigs)
            working_range_max = max(sigs)
            dynamic_range_span = abs(working_range_max - working_range_min)
            dynamic_range_ratio = _compute_ratio(working_range_min, working_range_max)

    # Validity & expiry
    validity_state = "unknown"
    is_hidden = False
    if catalog_dir is not None or db is not None:
        try:
            from bathos.validity import resolve_validity

            vres = resolve_validity(
                [run_obj.id], catalog_dir=catalog_dir, con=db, workspace_root=workspace_root
            ).get(run_obj.id)
            if vres is not None:
                validity_state = vres.state
                is_hidden = bool(vres.is_hidden)
        except Exception as exc:
            logger.debug("Could not resolve validity for calibration run %s: %s", run_obj.id, exc)

    now_dt = now if now is not None else datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    run_ts = _parse_ts(getattr(run_obj, "timestamp", None))
    expires_at_str = ""
    expired = False
    if cal.expires_after_days is not None and run_ts is not None:
        exp_dt = run_ts + timedelta(days=cal.expires_after_days)
        expires_at_str = exp_dt.isoformat()
        expired = now_dt > exp_dt

    reasons: list[str] = []
    if getattr(run_obj, "epistemic_class", None) != "calibrating":
        reasons.append("non_calibrating_run")
    exit_code = getattr(run_obj, "exit_code", -1)
    outcome = getattr(run_obj, "outcome", "") or ""
    if exit_code != 0 or outcome in ("error", "invalid_measurement", "invariant_fail"):
        reasons.append("run_failed_or_invalid")
    if is_hidden:
        reasons.append(f"validity_{validity_state}")
    if cal.dynamic_range_mode == "uncertain":
        reasons.append("dynamic_range_mode_uncertain")
    if expired:
        reasons.append("calibration_expired")

    has_floor_ceil = baseline_floor is not None and positive_ceiling is not None
    has_sweep = len(snr_across_range) >= 2
    if has_floor_ceil:
        assert baseline_floor is not None and positive_ceiling is not None
        if positive_ceiling == baseline_floor:
            reasons.append("zero_dynamic_range_span")
        elif (cal.polarity == "higher_is_better" and positive_ceiling < baseline_floor) or (
            cal.polarity == "lower_is_better" and positive_ceiling > baseline_floor
        ):
            reasons.append("polarity_inconsistent")
    elif not has_sweep:
        reasons.append("missing_floor_ceiling_and_sweep")

    col_meta = (
        resolved_sidecar.result_schema_meta.get(metric, {})
        if resolved_sidecar is not None and metric
        else {}
    )
    convention = ""
    if isinstance(col_meta, dict):
        convention = str(col_meta.get("convention", "") or "")

    provenance: dict[str, Any] = {
        "git_hash": getattr(run_obj, "git_hash", ""),
        "sidecar_sha256": getattr(run_obj, "sidecar_sha256", ""),
        "timestamp": run_ts.isoformat() if run_ts is not None else "",
        "expires_at": expires_at_str,
        "validity_state": validity_state,
        "expired": expired,
        "convention": convention,
        "guarded_paths": list(cal.guarded_paths),
        "snr": top_snr,
    }
    if isinstance(result_dict.get("regime"), str):
        provenance["regime"] = result_dict["regime"]
    if isinstance(result_dict.get("scope"), str):
        provenance["scope"] = result_dict["scope"]

    return CalibrationProbeSummary(
        run_id=getattr(run_obj, "id", ""),
        quantity=cal.quantity,
        metric=metric,
        polarity=polarity,
        baseline_floor=baseline_floor,
        positive_ceiling=positive_ceiling,
        working_range_min=working_range_min,
        working_range_max=working_range_max,
        dynamic_range_span=dynamic_range_span,
        dynamic_range_ratio=dynamic_range_ratio,
        saturation_onset=saturation_onset,
        mde=mde,
        snr_across_range=snr_across_range,
        established=len(reasons) == 0,
        uncertain_reasons=tuple(reasons),
        provenance=provenance,
    )


def _legacy_is_calibration_or_provenance_annotated(sidecar: Sidecar) -> bool:
    if sidecar.calibration_gate is not None:
        return True
    if sidecar.estimand is not None or sidecar.nulls or sidecar.assumptions:
        return True
    for meta in sidecar.result_schema_meta.values():
        if isinstance(meta, dict) and (
            meta.get("calibration_uncertain") is True or bool(meta.get("calibration_probe_run"))
        ):
            return True
    for spec in sidecar.outcomes.values():
        if spec.threshold_convention:
            return True
        src = parse_source(spec.source)
        if src is not None and src.kind == "run":
            return True
    return bool(sidecar.regression_threshold_convention)


def _excluded_key_conflicts_with_declared(
    excl_key: str, declared_levels: dict[str, list[str]]
) -> bool:
    """Return True when a probe exclusion key overlaps target declared factors/levels."""
    if "." in excl_key:
        factor, level = excl_key.split(".", 1)
        declared = declared_levels.get(factor)
        if declared is None:
            return False
        return (not declared) or (level in declared)
    if excl_key in declared_levels:
        return True
    return any(excl_key in levels for levels in declared_levels.values())


def _probe_max_snr(summary: CalibrationProbeSummary) -> float | None:
    vals = [r["snr"] for r in summary.snr_across_range if "snr" in r]
    top = _finite_float(summary.provenance.get("snr"))
    if top is not None:
        vals.append(top)
    return max(vals) if vals else None


def evaluate_calibration_gate(
    sidecar: Sidecar,
    *,
    epistemic_class: str | None = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
    gate_ready: bool = False,
    now: datetime | None = None,
    db: Any = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Evaluate `[calibration_gate]` & calibration provenance rules (idea-004).

    Returns ``(errors, warnings)`` where ``errors`` is a list of ``(field, message)`` pairs.
    Exploratory/calibrating/spike runs NEVER produce errors here.
    """
    errors: list[tuple[str, str]] = []
    warnings: list[str] = []

    cls = epistemic_class
    if cls is None and sidecar.kind == SidecarKind.EXPERIMENT:
        cls = resolve_epistemic_class(sidecar, stem_has_prior_runs=False)

    # Exploratory / calibrating / spike runs are never blocked by uncertain calibration.
    if sidecar.kind == SidecarKind.EXPERIMENT and cls in ("exploratory", "calibrating", "spike"):
        if sidecar.calibrate is not None and sidecar.calibrate.dynamic_range_mode == "uncertain":
            warnings.append(
                "calibrate.dynamic_range_mode: marked 'uncertain' (advisory only on "
                f"{cls} run; confirmatory stages will gate until established)"
            )
        if sidecar.calibration_gate is not None and sidecar.calibration_gate.status in (
            "uncertain",
            "unestablished",
        ):
            warnings.append(
                f"calibration_gate.status: {sidecar.calibration_gate.status!r} "
                f"(advisory only on {cls} run)"
            )
        return errors, warnings

    applies = (
        cls == "confirmatory"
        or sidecar.kind in (SidecarKind.BENCHMARK, SidecarKind.VALIDATION)
        or (cls == "legacy" and _legacy_is_calibration_or_provenance_annotated(sidecar))
    )
    if not applies:
        return errors, warnings

    cg = sidecar.calibration_gate
    uncertain_cols = sorted(
        col
        for col, meta in sidecar.result_schema_meta.items()
        if isinstance(meta, dict) and meta.get("calibration_uncertain") is True
    )
    run_sources: list[tuple[str, str]] = []
    for lbl, spec in sidecar.outcomes.items():
        if isinstance(spec.source, str):
            parsed_src = parse_source(spec.source)
            if parsed_src is not None and parsed_src.kind == "run":
                run_sources.append((lbl, spec.source))

    def _emit_gate_issue(field: str, msg: str, *, allow_static_warn: bool = False) -> None:
        if allow_static_warn and not gate_ready and catalog_dir is None:
            warnings.append(f"{field}: {msg}")
        else:
            errors.append((field, msg))

    verified_summaries: list[CalibrationProbeSummary] = []

    def _verify_probe_ref(ref: str, field: str) -> CalibrationProbeSummary | None:
        if catalog_dir is None and db is None:
            _emit_gate_issue(
                field,
                f"probe run {ref!r} cannot be verified without catalog_dir",
                allow_static_warn=True,
            )
            return None
        run_obj, probe_sidecar, lookup_err = _resolve_run_and_sidecar(
            ref, catalog_dir, workspace_root=workspace_root, db=db
        )
        if run_obj is None or lookup_err:
            _emit_gate_issue(field, f"calibration probe {ref!r}: {lookup_err or 'not found'}")
            return None
        summary = summarize_calibration_probe(
            run_obj,
            catalog_dir,
            sidecar=probe_sidecar,
            now=now,
            workspace_root=workspace_root,
            db=db,
        )
        if not summary.established:
            _emit_gate_issue(
                field,
                f"calibration probe {run_obj.id[:8]} is not established "
                f"({', '.join(summary.uncertain_reasons)})",
            )
            return summary

        if cg is not None and cg.max_age_days is not None:
            now_dt = now if now is not None else datetime.now(UTC)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=UTC)
            run_ts = _parse_ts(getattr(run_obj, "timestamp", None))
            if run_ts is None:
                _emit_gate_issue(
                    field,
                    f"calibration probe {run_obj.id[:8]} lacks timestamp to check max_age_days={cg.max_age_days}",
                )
            else:
                age_days = (now_dt - run_ts).total_seconds() / 86400.0
                if age_days > cg.max_age_days:
                    _emit_gate_issue(
                        field,
                        f"calibration probe {run_obj.id[:8]} is expired "
                        f"(age={age_days:.2f}d > max_age_days={cg.max_age_days})",
                    )

        if cg is not None and cg.min_snr is not None:
            max_snr = _probe_max_snr(summary)
            if max_snr is None or max_snr < cg.min_snr:
                _emit_gate_issue(
                    field,
                    f"calibration probe {run_obj.id[:8]} SNR {max_snr!r} < min_snr={cg.min_snr}",
                )

        if (
            cg is not None
            and cg.min_dynamic_range_ratio is not None
            and (
                summary.dynamic_range_ratio is None
                or summary.dynamic_range_ratio < cg.min_dynamic_range_ratio
            )
        ):
            _emit_gate_issue(
                field,
                f"calibration probe {run_obj.id[:8]} dynamic_range_ratio="
                f"{summary.dynamic_range_ratio!r} < min_dynamic_range_ratio={cg.min_dynamic_range_ratio}",
            )

        if (
            probe_sidecar is not None
            and probe_sidecar.calibrate is not None
            and probe_sidecar.calibrate.guarded_paths
        ):
            from bathos.git import paths_changed_since

            ws = workspace_root or Path.cwd()
            if paths_changed_since(
                getattr(run_obj, "git_hash", ""),
                list(probe_sidecar.calibrate.guarded_paths),
                cwd=ws,
            ):
                _emit_gate_issue(
                    field,
                    f"calibration probe {run_obj.id[:8]} guarded_paths drifted since {getattr(run_obj, 'git_hash', '')[:8]}",
                )

        # Convention alignment between target metric and probe
        probe_conv = str(summary.provenance.get("convention", "") or "")
        if summary.metric and summary.metric in sidecar.result_schema_meta:
            target_meta = sidecar.result_schema_meta.get(summary.metric, {})
            target_conv = (
                str(target_meta.get("convention", "") or "")
                if isinstance(target_meta, dict)
                else ""
            )
            if target_conv and probe_conv and target_conv != probe_conv:
                _emit_gate_issue(
                    field,
                    f"calibration probe {run_obj.id[:8]} convention {probe_conv!r} mismatches "
                    f"[result_schema_meta.{summary.metric}].convention={target_conv!r}",
                )

        # Scope / regime mismatch check when both declare explicit regime/scope
        if probe_sidecar is not None:
            for excl_key, probe_excl in probe_sidecar.excluded_levels.items():
                if _excluded_key_conflicts_with_declared(excl_key, sidecar.declared_levels):
                    _emit_gate_issue(
                        field,
                        f"calibration probe {run_obj.id[:8]} excluded factor {excl_key!r} ({probe_excl}) "
                        "which target sidecar declares in scope",
                    )

        return summary

    if cg is not None:
        eff_status = cg.status or (
            "established" if (cg.probe_run or cg.probe_runs) else "unestablished"
        )
        if eff_status in ("uncertain", "unestablished"):
            errors.append(
                (
                    "calibration_gate.status",
                    f"[calibration_gate] status is {eff_status!r}; establish dynamic range via a "
                    "calibration probe before running confirmatory stages",
                )
            )
        elif eff_status == "exempt":
            if is_placeholder_text(cg.exempt_reason):
                errors.append(
                    (
                        "calibration_gate.exempt_reason",
                        "[calibration_gate] status='exempt' requires a non-empty, non-placeholder exempt_reason",
                    )
                )
            if uncertain_cols or run_sources:
                errors.append(
                    (
                        "calibration_gate.status",
                        "[calibration_gate] status='exempt' cannot override "
                        "calibration_uncertain=true or run:<id> threshold sources",
                    )
                )
        elif eff_status == "established":
            probe_refs: list[str] = []
            if cg.probe_run:
                probe_refs.append(cg.probe_run)
            probe_refs.extend(r for r in cg.probe_runs if r not in probe_refs)
            if not probe_refs:
                errors.append(
                    (
                        "calibration_gate.probe_run",
                        "[calibration_gate] status='established' requires probe_run or probe_runs",
                    )
                )
            else:
                for ref in probe_refs:
                    summ = _verify_probe_ref(ref, "calibration_gate.probe_run")
                    if summ is not None:
                        verified_summaries.append(summ)

                # Verify target metrics coverage whenever probe summaries were verified
                if verified_summaries:
                    target_metrics = list(cg.metrics) or list(uncertain_cols)
                    covered_metrics = {s.metric for s in verified_summaries if s.metric}
                    if target_metrics:
                        missing_metrics = [m for m in target_metrics if m not in covered_metrics]
                        if missing_metrics:
                            errors.append(
                                (
                                    "calibration_gate.metrics",
                                    f"calibration probe(s) do not cover target metric(s): {', '.join(missing_metrics)}",
                                )
                            )

    # Check per-column calibration_uncertain / calibration_probe_run in [result_schema_meta]
    for col in uncertain_cols:
        meta = sidecar.result_schema_meta.get(col, {})
        col_probe_ref = (
            str(meta.get("calibration_probe_run", "") or "").strip()
            if isinstance(meta, dict)
            else ""
        )
        if cg is None and not col_probe_ref:
            errors.append(
                (
                    f"result_schema_meta.{col}.calibration_uncertain",
                    f"column {col!r} is marked calibration_uncertain=true without a resolving "
                    "[calibration_gate] or calibration_probe_run",
                )
            )
            continue
        if col_probe_ref:
            summ = _verify_probe_ref(
                col_probe_ref, f"result_schema_meta.{col}.calibration_probe_run"
            )
            if summ is not None and summ.metric and summ.metric != col:
                errors.append(
                    (
                        f"result_schema_meta.{col}.calibration_probe_run",
                        f"probe {summ.run_id[:8]} measures metric {summ.metric!r}, not {col!r}",
                    )
                )
        elif cg is not None:
            eff_status = cg.status or (
                "established" if (cg.probe_run or cg.probe_runs) else "unestablished"
            )
            if eff_status == "established" and verified_summaries:
                covered = {s.metric for s in verified_summaries if s.metric}
                if col not in covered:
                    errors.append(
                        (
                            f"result_schema_meta.{col}.calibration_uncertain",
                            f"column {col!r} is marked calibration_uncertain=true and is not covered "
                            f"by [calibration_gate] probe metric(s) {sorted(covered)}",
                        )
                    )

    return errors, warnings
