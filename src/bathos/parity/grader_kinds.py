"""WP05c grading primitives: A102 Clopper-Pearson, G10/G11/G12/G23/G25, corpus & precision amplification."""

from __future__ import annotations

import importlib
import json
import math
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from bathos.parity.compared_call import _array_digest, digest_value
from bathos.parity.grader_env import _FLOAT_EPS, _normalize_friendly_dtype
from bathos.parity.judgement import (
    JudgementActor,
    JudgementError,
    load_judgement,
    parse_actor,
    same_actor,
)
from bathos.parity.metrics import (
    AssociationComparisonResult,
    DistributionalComparisonResult,
    ParityMetricError,
    compare_association,
    compare_bitwise,
    compare_ci_within_margin,
    compare_distributional,
    compare_kendall,
    compare_pearson,
    compare_spearman,
    compare_tost,
    compare_within_tolerance,
)
from bathos.parity.npy_stdlib import STRING_DTYPE, RawArray, StringArray, decode_npz, encode_npz
from bathos.parity.schema import (
    CORRELATION_RANK_METRICS,
    DATA_TIER_RANK,
    PARITY_KINDS_ORDER,
    ParityValidationError,
    ValidationIssue,
)
from bathos.parity.sealed_dump import (
    SealedDumpError,
    compute_sealed_dump_floor,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
)
from bathos.parity.store import ParityStore, atomic_write_bytes, atomic_write_json

_NON_FLOAT_FRIENDLY = frozenset({"str.utf8", "string", "bool", "int", "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64", "complex64", "complex128"})
_EXACT_ONLY_KINDS = frozenset({"bitwise", "behavioural"})
_CORRELATION_METRIC_ALIASES = frozenset(CORRELATION_RANK_METRICS) | frozenset({"compare_pearson", "compare_spearman", "compare_kendall", "compare_association"})
_DEFAULT_FLOOR_MULTIPLE = 4.0

_PLUGIN_CHILD_CODE = r"""
import importlib
import importlib.util
import hashlib
import json
import sys
from pathlib import Path
import numpy as np
from bathos.parity.npy_stdlib import RawArray, decode_npz

def _to_obj(v):
    if isinstance(v, RawArray):
        return np.frombuffer(v.data, dtype=np.dtype(v.dtype).newbyteorder("<")).reshape(v.shape)
    return v

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
module_name, attr_name = payload["module_name"], payload["attr_name"]
spec = importlib.util.find_spec(module_name)
if spec is None or spec.origin is None:
    print(json.dumps({"error": f"plugin module {module_name!r} could not be resolved"}))
    sys.exit(2)
origin = Path(spec.origin).resolve()
ev_dirs = [Path(p).resolve().parent for p in payload.get("evidence_script_paths", [])]
ev_files = {Path(p).resolve() for p in payload.get("evidence_script_paths", [])}
ev_shas = set(payload.get("evidence_script_shas", []))
origin_sha = hashlib.sha256(origin.read_bytes()).hexdigest()
if origin in ev_files or origin.parent in ev_dirs or origin_sha in ev_shas:
    print(json.dumps({"error": f"plugin metric {module_name}:{attr_name} refused: resides in or matches evidence script"}))
    sys.exit(3)
expected_sha = payload.get("expected_sha256")
if expected_sha and origin_sha != expected_sha:
    print(json.dumps({"error": f"plugin metric sha256 mismatch: expected {expected_sha}, got {origin_sha}"}))
    sys.exit(4)
mod = importlib.import_module(module_name)
fn = getattr(mod, attr_name)
ours = {k: _to_obj(v) for k, v in decode_npz(Path(payload["ours_npz"]).read_bytes()).items()}
ref = {k: _to_obj(v) for k, v in decode_npz(Path(payload["ref_npz"]).read_bytes()).items()}
res = fn(ours, ref, **(payload.get("kwargs") or {}))
if not isinstance(res, dict):
    print(json.dumps({"error": f"plugin metric must return a dict, got {type(res).__name__}"}))
    sys.exit(5)
clean = {}
for k, v in res.items():
    if isinstance(v, (bool, int, float, str)) or v is None:
        clean[k] = v
    elif isinstance(v, np.generic):
        clean[k] = v.item()
    else:
        clean[k] = str(v)
print(json.dumps({"result": clean}))
"""


def _issue(code: str, field: str, message: str) -> list[ValidationIssue]:
    return [ValidationIssue(field, code, message)]


# ---------------------------------------------------------------------------
# A102: Pure-Python Exact Clopper-Pearson Binomial Confidence Interval
# ---------------------------------------------------------------------------


def _logsumexp(log_vals: list[float]) -> float:
    finite = [v for v in log_vals if math.isfinite(v)]
    if not finite:
        return -math.inf
    m = max(finite)
    return m + math.log(sum(math.exp(v - m) for v in finite))


def _binom_tail_prob(k: int, n: int, p: float, *, upper: bool) -> float:
    """Exact binomial tail probability P(X >= k) if upper else P(X <= k) in log space."""
    if p <= 0.0:
        return 1.0 if (not upper or k == 0) else 0.0
    if p >= 1.0:
        return 1.0 if (upper or k == n) else 0.0
    log_p = math.log(p)
    log_q = math.log1p(-p)
    log_nf = math.lgamma(n + 1)
    j_range = range(k, n + 1) if upper else range(0, k + 1)
    terms = [
        log_nf - math.lgamma(j + 1) - math.lgamma(n - j + 1) + j * log_p + (n - j) * log_q
        for j in j_range
    ]
    val = math.exp(_logsumexp(terms))
    return min(1.0, max(0.0, val))


def clopper_pearson_ci(k: int, n: int, alpha: float = 0.05) -> tuple[float, float]:
    """Exact two-sided (1 - alpha) Clopper-Pearson binomial confidence interval (zero scipy)."""
    if isinstance(k, bool) or not isinstance(k, int) or isinstance(n, bool) or not isinstance(n, int):
        raise ValueError(f"k and n must be integers, got k={k!r}, n={n!r}")
    if n < 1 or k < 0 or k > n:
        raise ValueError(f"require n >= 1 and 0 <= k <= n, got k={k}, n={n}")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(float(alpha)):
        raise ValueError(f"alpha must be a finite float in (0, 1), got {alpha!r}")
    alpha_f = float(alpha)
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must satisfy 0 < alpha < 1, got {alpha_f}")
    target = alpha_f / 2.0

    if k == 0:
        lo_bound = 0.0
    else:
        lo, hi = 0.0, 1.0
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            if _binom_tail_prob(k, n, mid, upper=True) < target:
                lo = mid
            else:
                hi = mid
        lo_bound = 0.5 * (lo + hi)

    if k == n:
        hi_bound = 1.0
    else:
        lo, hi = 0.0, 1.0
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            if _binom_tail_prob(k, n, mid, upper=False) < target:
                hi = mid
            else:
                lo = mid
        hi_bound = 0.5 * (lo + hi)

    return lo_bound, hi_bound


def clopper_pearson_p_value(k: int, n: int, p0: float, *, alternative: str = "greater") -> float:
    """Exact binomial test p-value against null proportion p0."""
    if alternative == "greater":
        return _binom_tail_prob(k, n, p0, upper=True)
    if alternative == "less":
        return _binom_tail_prob(k, n, p0, upper=False)
    p_hi = _binom_tail_prob(k, n, p0, upper=True)
    p_lo = _binom_tail_prob(k, n, p0, upper=False)
    return min(1.0, 2.0 * min(p_hi, p_lo))


# ---------------------------------------------------------------------------
# G10 Validation: Numeric Guards, Dtype/Kind & Metric Compatibility, Late Fallback
# ---------------------------------------------------------------------------


def validate_finite_number(
    value: Any,
    *,
    field_name: str,
    positive: bool = False,
    unit_open: bool = False,
    bounds: tuple[float, float] | None = None,
) -> float:
    """Validate that a numeric scalar is finite (never bool/NaN/inf) and within bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be a finite float, got {value!r}"))
    num = float(value)
    if not math.isfinite(num):
        raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be finite (got {value!r})"))
    if positive and num <= 0.0:
        raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be > 0, got {num}"))
    if unit_open and not (0.0 < num < 1.0):
        raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be in (0, 1), got {num}"))
    if bounds is not None and not (bounds[0] <= num <= bounds[1]):
        raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", field_name, f"{field_name} must be in {bounds}, got {num}"))
    return num


def _metric_id_and_impl(use: Mapping[str, Any]) -> tuple[str, str]:
    metric = use.get("metric")
    if isinstance(metric, Mapping):
        return str(metric.get("id", "")).strip().lower(), str(metric.get("impl", "")).strip()
    return "", ""


def _threshold_scalar(use: Mapping[str, Any]) -> float | None:
    raw = use.get("threshold")
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        raw = raw.get("value")
    if raw is None:
        return None
    return validate_finite_number(raw, field_name="use.threshold")


def _extract_declared_dtypes(use: Mapping[str, Any], tol: Mapping[str, Any] | None) -> list[str]:
    out: list[str] = []
    for src in (use.get("output_dtype"), use.get("dtype")):
        if isinstance(src, str) and src.strip():
            out.append(src.strip().lower())
    if tol is not None:
        td = tol.get("dtype")
        if isinstance(td, str) and td.strip():
            out.append(td.strip().lower())
        be = tol.get("basis_evidence")
        if isinstance(be, Mapping):
            dtypes_map = be.get("dtypes")
            if isinstance(dtypes_map, Mapping):
                out.extend(str(v).strip().lower() for v in dtypes_map.values() if str(v).strip())
    return out


def validate_kind_declaration_rules(
    decl: Mapping[str, Any],
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None = None,
) -> None:
    """Enforce WP05c G10 validation rules on a single use (and optional tolerance)."""
    kind = str(use.get("parity_kind", "")).strip()
    uid = str(use.get("id", "<unknown>"))
    metric_id, impl = _metric_id_and_impl(use)
    impl_fn = impl.split("@", 1)[0].split(":")[-1].strip().lower() if impl else ""

    if (metric_id in _CORRELATION_METRIC_ALIASES or impl_fn in _CORRELATION_METRIC_ALIASES) and kind != "association":
        raise ParityValidationError(_issue(
            "G10_CORRELATION_REQUIRES_ASSOCIATION",
            f"use[{uid}].metric",
            f"correlation/rank metric {metric_id or impl!r} requires parity_kind='association', got {kind!r}",
        ))

    declared_dtypes = _extract_declared_dtypes(use, tol)
    for dt in declared_dtypes:
        norm = _normalize_friendly_dtype(dt)
        if kind not in _EXACT_ONLY_KINDS and (norm in _NON_FLOAT_FRIENDLY or dt in _NON_FLOAT_FRIENDLY):
            raise ParityValidationError(_issue(
                "G10_NON_FLOAT_KIND",
                f"use[{uid}].dtype",
                f"dtype {dt!r} is only valid under bitwise or behavioural parity_kind, not {kind!r}",
            ))

    if tol is not None:
        if "atol" in tol:
            atol = validate_finite_number(tol["atol"], field_name=f"tolerance[{tol.get('id')}].atol")
            if atol < 0.0:
                raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", "tolerance.atol", f"atol must be >= 0, got {atol}"))
        if "rtol" in tol:
            rtol = validate_finite_number(tol["rtol"], field_name=f"tolerance[{tol.get('id')}].rtol")
            if rtol < 0.0:
                raise ParityValidationError(_issue("G10_NON_FINITE_PARAMETER", "tolerance.rtol", f"rtol must be >= 0, got {rtol}"))

    if kind == "distributional":
        validate_finite_number(use.get("delta"), field_name=f"use[{uid}].delta", positive=True)
        validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "association":
        validate_finite_number(
            _threshold_scalar(use),
            field_name=f"use[{uid}].threshold",
            bounds=(-1.0, 1.0),
        )
        if use.get("alpha") is not None:
            validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "behavioural":
        thr = _threshold_scalar(use)
        if thr is not None:
            if not (0.0 < thr <= 1.0):
                raise ParityValidationError(_issue(
                    "G10_NON_FINITE_PARAMETER", f"use[{uid}].threshold", f"behavioural threshold must be in (0, 1], got {thr}"
                ))
            if thr < 1.0:
                mult = use.get("multiplicity")
                if not isinstance(mult, str) or mult.strip() not in {"holm", "none"}:
                    raise ParityValidationError(_issue(
                        "G10_BEHAVIOURAL_MULTIPLICITY_REQUIRED",
                        f"use[{uid}].multiplicity",
                        f"behavioural use {uid!r} with threshold={thr} < 1.0 must declare multiplicity ('holm' or 'none')",
                    ))
        if use.get("alpha") is not None:
            validate_finite_number(use.get("alpha"), field_name=f"use[{uid}].alpha", unit_open=True)
    elif kind == "approximate":
        if use.get("margin") is not None:
            validate_finite_number(use.get("margin"), field_name=f"use[{uid}].margin", positive=True)

    # Also validate embedded fallback_use if present
    pa = use.get("precision_amplification")
    if isinstance(pa, Mapping):
        max_ut = pa.get("max_useful_tolerance")
        if isinstance(max_ut, Mapping):
            for dt_k, tol_spec in max_ut.items():
                if isinstance(tol_spec, Mapping):
                    if "atol" in tol_spec:
                        validate_finite_number(tol_spec["atol"], field_name=f"use[{uid}].precision_amplification.{dt_k}.atol")
                    if "rtol" in tol_spec:
                        validate_finite_number(tol_spec["rtol"], field_name=f"use[{uid}].precision_amplification.{dt_k}.rtol")
        fb = pa.get("fallback_use")
        if isinstance(fb, Mapping):
            validate_kind_declaration_rules(decl, fb, None)


def validate_arrays_for_kind(parity_kind: str, array_maps: Sequence[Mapping[str, Any]]) -> None:
    """Reject non-float arrays under tolerance/distributional/association and prevent silent int64/complex casts."""
    if parity_kind in _EXACT_ONLY_KINDS:
        return
    for amap in array_maps:
        for key, arr in amap.items():
            if isinstance(arr, StringArray) or getattr(arr, "dtype", None) == STRING_DTYPE:
                raise ParityValidationError(_issue(
                    "G10_NON_FLOAT_KIND",
                    f"arrays.{key}",
                    f"string array {key!r} cannot be graded under parity_kind={parity_kind!r}; use 'bitwise' or 'behavioural'",
                ))
            np_arr = np.asarray(arr)
            kind_char = np_arr.dtype.kind
            if kind_char in {"U", "S", "O"}:
                raise ParityValidationError(_issue(
                    "G10_NON_FLOAT_KIND",
                    f"arrays.{key}",
                    f"string/object array {key!r} cannot be graded under parity_kind={parity_kind!r}",
                ))
            if kind_char in {"b", "i", "u"}:
                raise ParityValidationError(_issue(
                    "G10_NON_FLOAT_KIND",
                    f"arrays.{key}",
                    f"integer/boolean dtype {np_arr.dtype} for {key!r} is forbidden under {parity_kind!r} (no silent cast to float)",
                ))
            if kind_char == "c":
                raise ParityValidationError(_issue(
                    "G10_NON_FLOAT_KIND",
                    f"arrays.{key}",
                    f"complex dtype {np_arr.dtype} for {key!r} is forbidden under {parity_kind!r} (no silent cast to real)",
                ))


def _has_fallback_spec(decl: Mapping[str, Any]) -> bool:
    if isinstance(decl.get("incompatibility"), Mapping) and decl["incompatibility"].get("fallback_use"):
        return True
    for cell in decl.get("cell_plan") or []:
        if isinstance(cell, Mapping) and isinstance(cell.get("incompatibility"), Mapping) and cell["incompatibility"].get("fallback_use"):
            return True
    for use in decl.get("uses") or decl.get("use") or []:
        if isinstance(use, Mapping):
            if isinstance(use.get("incompatibility"), Mapping) and use["incompatibility"].get("fallback_use"):
                return True
            if isinstance(use.get("precision_amplification"), Mapping) and use["precision_amplification"].get("fallback_use"):
                return True
    return False


def check_fallback_declared_after_results(
    store: ParityStore,
    decl: Mapping[str, Any],
    *,
    record_id: str,
    first_result_ts: str | None,
    result_decl_shas: Sequence[str] = (),
) -> None:
    """Reject fallback_use or precision_amplification introduced after results already existed."""
    if not first_result_ts or not _has_fallback_spec(decl):
        return
    import tomllib

    from bathos.parity.ledger import KIND_DECLARATION, read_entries

    def _parsed_has_fallback(sha: str) -> bool | None:
        if not sha or not store.has(sha):
            return None
        parsed = tomllib.loads(store.get_bytes(sha).decode("utf-8"))
        if "uses" not in parsed and "use" in parsed:
            parsed["uses"] = parsed["use"]
        return _has_fallback_spec(parsed)

    # 1. If any result already ran against an earlier declaration that lacked fallback, adding it now is late.
    for r_sha in result_decl_shas:
        had_fb = _parsed_has_fallback(r_sha)
        if had_fb is False:
            raise ParityValidationError(_issue(
                "G10_FALLBACK_AFTER_RESULTS",
                "incompatibility.fallback_use",
                f"fallback_use / precision_amplification on record {record_id!r} was declared after results already ran against {r_sha[:12]}",
            ))

    # 2. Also inspect ledger declaration chain timestamps vs first_result_ts.
    prior_without_fallback = False
    for entry in read_entries(store.root):
        if entry.record_id != record_id or entry.kind != KIND_DECLARATION:
            continue
        had_fb = _parsed_has_fallback(entry.declaration_sha256)
        if had_fb is None:
            continue
        if not had_fb and (entry.appended_at <= first_result_ts or entry.supersedes == ""):
            prior_without_fallback = True
        if had_fb and prior_without_fallback and (entry.appended_at > first_result_ts or bool(entry.supersedes)):
            raise ParityValidationError(_issue(
                "G10_FALLBACK_AFTER_RESULTS",
                "incompatibility.fallback_use",
                f"fallback_use / precision_amplification on record {record_id!r} was declared after first result ({first_result_ts})",
            ))


# ---------------------------------------------------------------------------
# G25: Compared-Call Invocation, Output Digest Integrity, Inputs & Rejections
# ---------------------------------------------------------------------------


def expected_output_digests(arrays: Mapping[str, Any]) -> set[str]:
    """Return every canonical digest representation accepted for an output array mapping."""
    if not arrays:
        return set()
    digests: set[str] = set()
    if len(arrays) == 1:
        only = next(iter(arrays.values()))
        digests.add(_array_digest(only))
        digests.add(digest_value(only))
        digests.add(digest_value(dict(arrays)))
        return digests
    digests.add(digest_value(dict(arrays)))
    return digests


def _latest_side_call(calls: Sequence[Mapping[str, Any]], side: str, input_sha: str | None = None) -> Mapping[str, Any] | None:
    matches = [
        c
        for c in calls
        if str(c.get("side", "")) == side and (input_sha is None or str(c.get("input_sha256", "")) == input_sha)
    ]
    if not matches and input_sha is not None:
        return None
    return matches[-1] if matches else None


def check_g25_manifest(
    manifest: Mapping[str, Any],
    *,
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    dump_arrays: Mapping[str, Any] | None,
    ref_dump_keys: Mapping[str, str],
    use: Mapping[str, Any],
    input_sha: str | None = None,
    rejection_mode: bool = False,
    is_sealed_ref: bool | None = None,
) -> dict[str, Any]:
    """Verify G25 invocation, digest integrity, sealed dump key membership, and input digest matching."""
    flags: list[str] = []
    # 1. Input SHA matching (when declared on both sides and no declared transform)
    in_map = manifest.get("input_sha256")
    if isinstance(in_map, Mapping) and not manifest.get("declared_input_transform") and not use.get("input_transform"):
        o_in = list(in_map.get("ours") or [])
        r_in = list(in_map.get("reference") or [])
        if o_in and r_in and o_in != r_in:
            return {"verdict": "inconclusive", "flags": ["input_mismatch"]}

    # 2. Sealed dump member key presence
    sealed_ref = (
        bool(is_sealed_ref)
        if is_sealed_ref is not None
        else bool(manifest.get("reference_dump_sha256") or ref_dump_keys)
    )
    if sealed_ref and ref_dump_keys:
        if dump_arrays is None:
            return {"verdict": "fail", "flags": ["fixture_mismatch"]}
        for _local_k, member_k in ref_dump_keys.items():
            if member_k not in dump_arrays:
                return {"verdict": "fail", "flags": ["fixture_mismatch"]}

    calls = [c for c in (manifest.get("compared_calls") or []) if isinstance(c, Mapping)]
    sides_to_check = ("ours",) if sealed_ref else ("ours", "reference")

    for side in sides_to_check:
        c = _latest_side_call(calls, side, input_sha=input_sha)
        if c is None:
            return {"verdict": "inconclusive", "flags": ["side_not_invoked"]}
        outcome = str(c.get("outcome", ""))
        if outcome in {"", "not_invoked"}:
            return {"verdict": "inconclusive", "flags": ["side_not_invoked"]}
        if rejection_mode:
            allowed_exc = {str(e) for e in (use.get("rejects_with") or [])}
            if outcome == "raised":
                exc_name = str(c.get("exception") or c.get("exception_type") or "")
                short_exc = exc_name.split(".")[-1]
                exit_raw = c.get("exit_status")
                exit_str = str(exit_raw) if exit_raw is not None else ""
                exit_matched = bool(exit_str) and (
                    exit_str in allowed_exc or f"exit_status={exit_str}" in allowed_exc
                )
                if allowed_exc and exc_name not in allowed_exc and short_exc not in allowed_exc and not exit_matched:
                    return {"verdict": "fail", "flags": ["crashed"], "crashed": True}
            continue
        side_arrays = ours_arrays if side == "ours" else ref_arrays
        if outcome == "returned" and side_arrays:
            out_sha = str(c.get("output_sha256") or "")
            if out_sha and out_sha not in expected_output_digests(side_arrays):
                return {"verdict": "fail", "flags": ["digest_mismatch"]}

    return {"verdict": None, "flags": flags}


# ---------------------------------------------------------------------------
# G11: Tolerance Basis, Reference-Only Floor, Precedence, Precision Amplification
# ---------------------------------------------------------------------------


def write_basis_evidence(
    store: Path | ParityStore,
    *,
    run_id: str,
    data_tier: str,
    shapes: Mapping[str, Any],
    dtypes: Mapping[str, str],
    floor_atol: float = 0.0,
    floor_rtol: float = 0.0,
    has_f64_arm: bool = True,
) -> Path:
    """Write explicit decomposition-floor basis evidence artifact."""
    st = store if isinstance(store, ParityStore) else ParityStore(store)
    p = st.root / "basis_evidence" / f"{run_id}.json"
    atomic_write_json(
        p,
        {
            "run_id": run_id,
            "data_tier": data_tier,
            "shapes": dict(shapes),
            "dtypes": dict(dtypes),
            "floor_atol": float(floor_atol),
            "floor_rtol": float(floor_rtol),
            "has_f64_arm": bool(has_f64_arm),
        },
    )
    return p


def _strip_arm_prefix(key: str) -> str:
    if "/" in key:
        case_prefix, leaf = key.split("/", 1)
    else:
        case_prefix, leaf = "", key
    for prefix in ("f32_", "f64_", "f16_", "bf16_", "float32_", "float64_"):
        if leaf.startswith(prefix):
            return f"{case_prefix}/{leaf[len(prefix):]}" if case_prefix else leaf[len(prefix):]
    return key


def _sealed_dump_has_f64_arm(manifest: Mapping[str, Any], arrays: Mapping[str, Any]) -> bool:
    arms = manifest.get("arms")
    if isinstance(arms, Mapping) and ("f64" in arms or "float64" in arms):
        return True
    for k, arr in arrays.items():
        if not isinstance(arr, StringArray) and np.asarray(arr).dtype == np.float64 and "_x" not in k:
            return True
    return False


def _measure_ref_arm_floor_from_dump(
    store: ParityStore,
    *,
    dump_sha256: str,
    case: str | None = None,
    lower_key: str | None = None,
    higher_key: str | None = None,
) -> dict[str, Any]:
    """Measure precision floor strictly from reference arms inside sealed_dump (never ours)."""
    manifest = load_sealed_dump_manifest(store, dump_sha256)
    arrays = load_sealed_dump_arrays(store, dump_sha256)
    has_f64 = _sealed_dump_has_f64_arm(manifest, arrays)
    if not has_f64:
        return {"has_f64_arm": False, "floor_atol": None, "floor_rtol": None, "manifest": manifest, "arrays": arrays}

    if lower_key and higher_key and lower_key in arrays and higher_key in arrays:
        lo_arr = np.asarray(arrays[lower_key], dtype=np.float64)
        hi_arr = np.asarray(arrays[higher_key], dtype=np.float64)
        diff = np.abs(lo_arr - hi_arr)
        floor_atol = float(np.max(diff))
        denom = np.maximum(np.abs(hi_arr), 1e-30)
        floor_rtol = float(np.max(diff / denom))
        return {"has_f64_arm": True, "floor_atol": floor_atol, "floor_rtol": floor_rtol, "manifest": manifest, "arrays": arrays}

    # Try explicit sealed_dump compute_sealed_dump_floor when input_pairs exists
    input_pairs = manifest.get("input_pairs") or []
    if input_pairs:
        try:
            floor_res = compute_sealed_dump_floor(store, dump_sha256, case=case)
            return {
                "has_f64_arm": True,
                "floor_atol": float(floor_res.get("floor_atol", 0.0)),
                "floor_rtol": float(floor_res.get("floor_rtol", 0.0)),
                "manifest": manifest,
                "arrays": arrays,
            }
        except SealedDumpError:
            pass

    # Fallback: match f32_* / f64_* output pairs in the case (skipping input arrays *_x).
    prefix = f"{case}/" if case else ""
    max_atol = 0.0
    max_rtol = 0.0
    found_pair = False
    for k, arr in arrays.items():
        if prefix and not k.startswith(prefix):
            continue
        leaf = k.split("/", 1)[-1]
        if leaf.startswith("f32_") and not leaf.endswith("_x"):
            partner = k[: -len(leaf)] + "f64_" + leaf[len("f32_"):]
            if partner in arrays:
                found_pair = True
                lo_arr = np.asarray(arrays[k], dtype=np.float64)
                hi_arr = np.asarray(arrays[partner], dtype=np.float64)
                diff = np.abs(lo_arr - hi_arr)
                max_atol = max(max_atol, float(np.max(diff)))
                max_rtol = max(max_rtol, float(np.max(diff / np.maximum(np.abs(hi_arr), 1e-30))))
    if not found_pair:
        return {"has_f64_arm": False, "floor_atol": None, "floor_rtol": None, "manifest": manifest, "arrays": arrays}
    return {"has_f64_arm": True, "floor_atol": max_atol, "floor_rtol": max_rtol, "manifest": manifest, "arrays": arrays}


def _shapes_cover(basis_shapes: Mapping[str, Any], actual_arrays: Mapping[str, Any]) -> bool:
    if not basis_shapes:
        return True
    for k, arr in actual_arrays.items():
        if k in basis_shapes:
            exp = [int(x) for x in basis_shapes[k]]
            got = [int(x) for x in np.asarray(arr).shape]
            if exp != got:
                return False
        elif len(basis_shapes) == 1 and len(actual_arrays) == 1:
            exp = [int(x) for x in next(iter(basis_shapes.values()))]
            got = [int(x) for x in np.asarray(arr).shape]
            if exp != got:
                return False
    return True


def evaluate_g11_cell_tolerances(
    store: ParityStore,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any],
    cell: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    floor_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enforce G11 tolerance basis verification, reference-only floor, and floor_multiple."""
    basis = str(tol.get("basis", "")).strip()
    tol_id = str(tol.get("id", "<unknown>"))
    if basis == "static_error_bound":
        raise ParityValidationError(_issue("G11_NOT_SUPPORTED", f"tolerance[{tol_id}].basis", "static_error_bound is not_supported"))
    if basis == "published_precision":
        # Published precision requires citation/corpus source or basis_evidence witness.
        be = tol.get("basis_evidence")
        if not isinstance(be, Mapping) or not (be.get("source") or be.get("citation") or be.get("run_id") or be.get("dump_sha256")):
            return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        return {"verdict": None, "flags": [], "floor": None}

    if basis != "decomposition_floor":
        return {"verdict": None, "flags": [], "floor": None}

    be = tol.get("basis_evidence")
    if not isinstance(be, Mapping):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    # Check basis tier & shape coverage against citing cell
    cell_tier = str(cell.get("data_tier", ""))
    basis_tier = str(be.get("data_tier", ""))
    if basis_tier and cell_tier and DATA_TIER_RANK.get(basis_tier, -1) < DATA_TIER_RANK.get(cell_tier, 999):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    basis_shapes = be.get("shapes")
    if isinstance(basis_shapes, Mapping) and ours_arrays and not _shapes_cover(basis_shapes, ours_arrays):
        return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}

    # Measure reference-arm floor ONLY from basis_evidence dump or explicit basis artifact
    floor_atol = 0.0
    floor_rtol = 0.0
    dump_sha = str(be.get("dump_sha256") or "")
    run_id = str(be.get("run_id") or "")
    case = str(be.get("case") or "") or None
    cache_key = f"{dump_sha}:{case or ''}:{run_id}"
    measured: dict[str, Any] | None = floor_cache.get(cache_key) if floor_cache is not None else None
    if measured is None:
        basis_json = store.root / "basis_evidence" / f"{run_id}.json" if run_id else None
        if basis_json is not None and basis_json.exists():
            measured = json.loads(basis_json.read_text(encoding="utf-8"))
        elif dump_sha:
            try:
                measured = _measure_ref_arm_floor_from_dump(store, dump_sha256=dump_sha, case=case)
            except SealedDumpError:
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
            man_raw = measured.get("manifest")
            man = man_raw if isinstance(man_raw, Mapping) else {}
            man_schema = man.get("schema_version") or man.get("schema")
            if man_schema != "sealed_dump.v1" or not measured.get("has_f64_arm"):
                return {"verdict": "fail", "flags": ["basis_insufficient"], "floor": None}
        else:
            measured = {"has_f64_arm": False, "floor_atol": 0.0, "floor_rtol": 0.0}
        if floor_cache is not None:
            floor_cache[cache_key] = measured

    if measured.get("floor_atol") is not None:
        floor_atol = float(measured["floor_atol"])
    if measured.get("floor_rtol") is not None:
        floor_rtol = float(measured["floor_rtol"])

    dtype_raw = str(tol.get("dtype", "float32")).strip().lower()
    norm_dt = _normalize_friendly_dtype(dtype_raw)
    eps_dtype = float(_FLOAT_EPS.get(norm_dt, 2.0**-23))

    mult_raw = use.get("floor_multiple") if use.get("floor_multiple") is not None else tol.get("floor_multiple")
    floor_multiple = float(mult_raw) if mult_raw is not None else _DEFAULT_FLOOR_MULTIPLE
    max_atol = floor_multiple * max(floor_atol, eps_dtype)
    max_rtol = floor_multiple * max(floor_rtol, eps_dtype)

    atol = float(tol.get("atol", 0.0))
    rtol = float(tol.get("rtol", 0.0))
    if atol > max_atol + 1e-18 or rtol > max_rtol + 1e-18:
        raise ParityValidationError(_issue(
            "G11_TOLERANCE_EXCEEDS_FLOOR",
            f"tolerance[{tol_id}]",
            f"declared tolerance (atol={atol}, rtol={rtol}) exceeds {floor_multiple}x max(ref_floor=({floor_atol}, {floor_rtol}), eps={eps_dtype}) = ({max_atol}, {max_rtol})",
        ))

    return {
        "verdict": None,
        "flags": [],
        "floor": {"floor_atol": floor_atol, "floor_rtol": floor_rtol, "eps": eps_dtype, "floor_multiple": floor_multiple},
    }


def resolve_precision_amplification(
    store: ParityStore,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None,
    manifests: Sequence[Mapping[str, Any]],
    floor_cache: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check whether reference-arm float precision floor triggers precision_amplification fallback_use."""
    pa = use.get("precision_amplification")
    if str(use.get("parity_kind", "")) != "within_tolerance" or not isinstance(pa, Mapping):
        return {
            "triggered": False,
            "unused_fallback": False,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
        }

    # Find sealed dump sha from basis_evidence or cell manifest
    dump_sha = ""
    case: str | None = None
    if isinstance(tol, Mapping) and isinstance(tol.get("basis_evidence"), Mapping):
        be = tol["basis_evidence"]
        dump_sha = str(be.get("dump_sha256") or "")
        case = str(be.get("case") or "") or None
    if not dump_sha:
        for m in manifests:
            if m.get("reference_dump_sha256"):
                dump_sha = str(m["reference_dump_sha256"])
                break

    if not dump_sha:
        return {
            "triggered": False,
            "unused_fallback": True,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
            "reason": "no_sealed_dump",
        }

    cache_key = f"pa:{dump_sha}:{case or ''}"
    measured = floor_cache.get(cache_key) if floor_cache is not None else None
    if measured is None:
        try:
            measured = _measure_ref_arm_floor_from_dump(store, dump_sha256=dump_sha, case=case)
        except SealedDumpError:
            measured = {"has_f64_arm": False, "floor_atol": None, "floor_rtol": None}
        if floor_cache is not None:
            floor_cache[cache_key] = measured

    if not measured.get("has_f64_arm"):
        return {
            "triggered": False,
            "unused_fallback": True,
            "effective_use": use,
            "fallback_from": None,
            "incompatibility_class": None,
            "no_f64_arm": True,
        }

    dtype_raw = str(tol.get("dtype", "float32") if isinstance(tol, Mapping) else "float32").strip().lower()
    norm_dt = _normalize_friendly_dtype(dtype_raw)
    max_ut_map = pa.get("max_useful_tolerance") or {}
    ut_spec = max_ut_map.get(dtype_raw) or max_ut_map.get(norm_dt) or next(iter(max_ut_map.values()), {})
    max_atol = float(ut_spec.get("atol", math.inf))
    max_rtol = float(ut_spec.get("rtol", math.inf))
    floor_atol = float(measured["floor_atol"] or 0.0)
    floor_rtol = float(measured["floor_rtol"] or 0.0)

    if floor_atol > max_atol or floor_rtol > max_rtol:
        fb = pa.get("fallback_use")
        if isinstance(fb, Mapping):
            return {
                "triggered": True,
                "unused_fallback": False,
                "effective_use": dict(fb),
                "fallback_from": "within_tolerance",
                "incompatibility_class": "precision_amplification",
                "floor_atol": floor_atol,
                "floor_rtol": floor_rtol,
            }

    return {
        "triggered": False,
        "unused_fallback": True,
        "effective_use": use,
        "fallback_from": None,
        "incompatibility_class": None,
        "floor_atol": floor_atol,
        "floor_rtol": floor_rtol,
    }


# ---------------------------------------------------------------------------
# G12: Plugin Subprocess Runner & Stored Metric Recomputation Check
# ---------------------------------------------------------------------------


def run_plugin_metric_subprocess(
    *,
    impl: str,
    metric_id: str,
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    kwargs: Mapping[str, Any] | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute a third-party plugin metric in an isolated child Python subprocess."""
    import tempfile

    raw_impl, _, expected_sha = impl.partition("@")
    if ":" not in raw_impl:
        raise ParityValidationError(_issue("G12_PLUGIN_INVALID_IMPL", "use.metric.impl", f"plugin impl must be module:attr[@sha256], got {impl!r}"))
    module_name, attr_name = raw_impl.split(":", 1)

    with tempfile.TemporaryDirectory(prefix="bth_plugin_") as tmp_dir:
        tmp = Path(tmp_dir)
        ours_p = tmp / "ours.npz"
        ref_p = tmp / "ref.npz"
        cfg_p = tmp / "req.json"
        ours_p.write_bytes(encode_npz(dict(ours_arrays)))
        ref_p.write_bytes(encode_npz(dict(ref_arrays)))
        cfg_p.write_text(
            json.dumps(
                {
                    "module_name": module_name.strip(),
                    "attr_name": attr_name.strip(),
                    "metric_id": metric_id,
                    "expected_sha256": expected_sha.strip() or None,
                    "ours_npz": str(ours_p),
                    "ref_npz": str(ref_p),
                    "kwargs": dict(kwargs or {}),
                    "evidence_script_paths": [str(p) for p in evidence_script_paths],
                    "evidence_script_shas": list(evidence_script_shas),
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-c", _PLUGIN_CHILD_CODE, str(cfg_p)],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            check=False,
        )
    if proc.returncode != 0:
        err_msg = proc.stdout.strip() or proc.stderr.strip() or f"plugin subprocess failed with code {proc.returncode}"
        raise ParityValidationError(_issue("G12_PLUGIN_REFUSED", "use.metric.impl", err_msg))
    out = json.loads(proc.stdout)
    res = dict(out.get("result") or {})
    res.setdefault("plugin_metric", True)
    res.setdefault("metric_id", metric_id)
    return res


def check_stored_metric_mismatch(
    witnesses: Mapping[str, Any] | None,
    recomputed: Mapping[str, Any],
) -> bool:
    """Return True if stored witness metric_values disagree with grader-recomputed metric values."""
    if not isinstance(witnesses, Mapping):
        return False
    stored = witnesses.get("metric_values")
    if not isinstance(stored, Mapping):
        return False
    for k, s_val in stored.items():
        if k not in recomputed:
            continue
        r_val = recomputed[k]
        if isinstance(s_val, (int, float)) and not isinstance(s_val, bool) and isinstance(r_val, (int, float)) and not isinstance(r_val, bool):
            if math.isfinite(float(s_val)) and math.isfinite(float(r_val)):
                if not math.isclose(float(s_val), float(r_val), rel_tol=1e-6, abs_tol=1e-9):
                    return True
            elif float(s_val) != float(r_val):
                return True
    return False


# ---------------------------------------------------------------------------
# G10 Non-Exact Evaluation (Association, Distributional) & Holm Multiplicity
# ---------------------------------------------------------------------------


def _flatten_pair(ours_arrays: Mapping[str, Any], ref_arrays: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    keys = sorted(set(ours_arrays) & set(ref_arrays))
    if not keys:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)
    o_parts = [np.asarray(ours_arrays[k]).ravel() for k in keys]
    r_parts = [np.asarray(ref_arrays[k]).ravel() for k in keys]
    return np.concatenate(o_parts), np.concatenate(r_parts)


def _eval_builtin_metric_result(
    *,
    parity_kind: str,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    alpha: float,
) -> AssociationComparisonResult | DistributionalComparisonResult:
    o_flat, r_flat = _flatten_pair(ours_arrays, ref_arrays)
    metric_id, impl = _metric_id_and_impl(use)
    fn_name = impl.split("@", 1)[0].split(":")[-1].strip().lower()

    if parity_kind == "association":
        thr = float(_threshold_scalar(use) or 0.0)
        method = "spearman"
        if "pearson" in fn_name or "pearson" in metric_id:
            method = "pearson"
        elif "kendall" in fn_name or "kendall" in metric_id:
            method = "kendall"
        ci_method = str(use.get("interval") or "").strip().lower() or None
        if ci_method in {"plugin", "none", ""}:
            ci_method = None
        if fn_name == "compare_pearson":
            return compare_pearson(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        if fn_name == "compare_spearman":
            return compare_spearman(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        if fn_name == "compare_kendall":
            return compare_kendall(o_flat, r_flat, alpha=alpha, threshold=thr, ci_method=ci_method)
        return compare_association(o_flat, r_flat, method=method, alpha=alpha, threshold=thr, ci_method=ci_method)

    if parity_kind == "distributional":
        delta = float(use["delta"])
        proc = str(use.get("procedure") or "ci_within_margin").strip().lower()
        if fn_name == "compare_tost" or proc == "tost":
            return compare_tost(o_flat, r_flat, delta=delta, alpha=alpha)
        if fn_name == "compare_ci_within_margin" or proc == "ci_within_margin":
            return compare_ci_within_margin(o_flat, r_flat, delta=delta, alpha=alpha)
        return compare_distributional(o_flat, r_flat, procedure=proc, delta=delta, alpha=alpha)

    raise ParityValidationError(_issue("G10_UNSUPPORTED_KIND", "use.parity_kind", f"unsupported non-exact kind {parity_kind!r}"))


def evaluate_non_exact_kind(
    *,
    parity_kind: str,
    use: Mapping[str, Any],
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    alpha: float | None = None,
    evidence_script_paths: Sequence[Path] = (),
    evidence_script_shas: Sequence[str] = (),
) -> dict[str, Any]:
    """Grade association or distributional evidence (built-in or isolated plugin)."""
    validate_arrays_for_kind(parity_kind, [ours_arrays, ref_arrays])
    eff_alpha = float(alpha if alpha is not None else use.get("alpha", 0.05))
    metric_id, impl = _metric_id_and_impl(use)

    if impl and not impl.startswith("bathos.parity.metrics:"):
        plugin_res = run_plugin_metric_subprocess(
            impl=impl,
            metric_id=metric_id or "plugin",
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            kwargs={"alpha": eff_alpha, "threshold": _threshold_scalar(use), "delta": use.get("delta")},
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
        )
        val = plugin_res.get("value")
        ci_lo = plugin_res.get("ci_low")
        ci_hi = plugin_res.get("ci_high")
        verdict = "inconclusive"
        flags: list[str] = []
        if parity_kind == "association":
            thr = float(_threshold_scalar(use) or 0.0)
            if ci_lo is not None and float(ci_lo) >= thr:
                verdict = "pass"
            elif ci_hi is not None and float(ci_hi) < thr:
                verdict = "fail"
                flags.append("kind_shortfall")
        elif parity_kind == "distributional":
            delta = float(use["delta"])
            if ci_lo is not None and ci_hi is not None:
                if float(ci_lo) >= -delta and float(ci_hi) <= delta:
                    verdict = "pass"
                elif float(ci_lo) > delta or float(ci_hi) < -delta:
                    verdict = "fail"
                    flags.append("kind_shortfall")
        plugin_res.setdefault("alpha_adjusted", eff_alpha)
        if val is not None:
            plugin_res["value"] = float(val)
        return {"verdict": verdict, "flags": flags, "metric_values": plugin_res, "p_value": plugin_res.get("p_value")}

    try:
        mres = _eval_builtin_metric_result(
            parity_kind=parity_kind,
            use=use,
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            alpha=eff_alpha,
        )
    except ParityMetricError as exc:
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {"error": str(exc), "alpha_adjusted": eff_alpha},
            "p_value": 1.0,
        }

    flags_out: list[str] = []
    if isinstance(mres, AssociationComparisonResult):
        if mres.undefined:
            return {
                "verdict": "inconclusive",
                "flags": ["statistic_undefined"],
                "metric_values": {
                    "metric_id": mres.method,
                    "value": mres.value,
                    "alpha": mres.alpha,
                    "alpha_adjusted": eff_alpha,
                    "n": mres.n,
                    "reason": mres.reason,
                },
                "p_value": 1.0,
            }
        thr = float(_threshold_scalar(use) or 0.0)
        if mres.ci_low is not None and mres.ci_low >= thr:
            verdict = "pass"
        elif mres.ci_high is not None and mres.ci_high < thr:
            verdict = "fail"
            flags_out.append("kind_shortfall")
        else:
            verdict = "inconclusive"

        p_for_holm = 1.0
        if mres.value is not None and mres.n >= 4:
            r_clip = min(0.9999999, max(-0.9999999, float(mres.value)))
            t_clip = min(0.9999999, max(-0.9999999, thr))
            se = 1.0 / math.sqrt(max(1, mres.n - 3))
            z = (math.atanh(r_clip) - math.atanh(t_clip)) / se
            p_one = 0.5 * math.erfc(z / math.sqrt(2.0))
            p_for_holm = min(1.0, 2.0 * p_one)

        mv: dict[str, Any] = {
            "metric_id": mres.method,
            "value": mres.value,
            "ci_low": mres.ci_low,
            "ci_high": mres.ci_high,
            "alpha": mres.alpha,
            "alpha_adjusted": eff_alpha,
            "threshold": thr,
            "p_value": p_for_holm,
            "n": mres.n,
        }
        return {"verdict": verdict, "flags": flags_out, "metric_values": mv, "p_value": p_for_holm}

    # DistributionalComparisonResult
    if mres.undefined:
        return {
            "verdict": "inconclusive",
            "flags": ["statistic_undefined"],
            "metric_values": {
                "metric_id": mres.procedure,
                "alpha": mres.alpha,
                "alpha_adjusted": eff_alpha,
                "n_ours": mres.n_ours,
                "n_ref": mres.n_ref,
                "reason": mres.reason,
            },
            "p_value": 1.0,
        }
    delta = float(use["delta"])
    if mres.equivalent or (
        mres.ci_low is not None and mres.ci_high is not None and mres.ci_low >= -delta and mres.ci_high <= delta
    ):
        verdict = "pass"
    elif mres.ci_low is not None and mres.ci_high is not None and (mres.ci_low > delta or mres.ci_high < -delta):
        verdict = "fail"
        flags_out.append("kind_shortfall")
    else:
        verdict = "inconclusive"

    mde_val = (
        0.5 * float(mres.ci_high - mres.ci_low)
        if mres.ci_low is not None and mres.ci_high is not None
        else None
    )
    mv = {
        "metric_id": mres.procedure,
        "value": mres.mean_diff,
        "ci_low": mres.ci_low,
        "ci_high": mres.ci_high,
        "delta": delta,
        "mde": mde_val,
        "alpha": mres.alpha,
        "alpha_adjusted": eff_alpha,
        "p_value": mres.p_value,
        "n_ours": mres.n_ours,
        "n_ref": mres.n_ref,
    }
    return {"verdict": verdict, "flags": flags_out, "metric_values": mv, "p_value": mres.p_value}


def _recompute_cell_at_alpha(
    cell: dict[str, Any],
    use: Mapping[str, Any],
    alpha_adj: float,
    raw_pair: tuple[dict[str, Any], dict[str, Any]] | None,
) -> dict[str, Any]:
    kind = str(cell.get("declared_kind", ""))
    if kind == "behavioural":
        counts = cell.get("input_counts") or {}
        n_total = int(counts.get("total", 0))
        n_agree = int(counts.get("agreeing", 0))
        thr = float(_threshold_scalar(use) or 1.0)
        ci_lo, ci_hi = clopper_pearson_ci(n_agree, n_total, alpha=alpha_adj)
        if ci_lo > thr:
            verdict = "pass"
            flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
            achieved = sorted(set(cell.get("achieved_kinds") or []) | {"behavioural"}, key=PARITY_KINDS_ORDER.index)
        elif ci_hi < thr:
            verdict = "fail"
            flags = sorted(set(cell.get("flags", [])) | {"kind_shortfall"})
            achieved = [k for k in (cell.get("achieved_kinds") or []) if k != "behavioural"]
        else:
            verdict = "inconclusive"
            flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
            achieved = [k for k in (cell.get("achieved_kinds") or []) if k != "behavioural"]
        mv = dict(cell.get("metric_values") or {})
        mv.update({"ci_low": ci_lo, "ci_high": ci_hi, "alpha_adjusted": alpha_adj})
        return {"verdict": verdict, "flags": flags, "achieved_kinds": achieved, "metric_values": mv}

    if raw_pair is None:
        return {}
    ev = evaluate_non_exact_kind(
        parity_kind=kind,
        use=use,
        ours_arrays=raw_pair[0],
        ref_arrays=raw_pair[1],
        alpha=alpha_adj,
    )
    achieved = [kind] if ev["verdict"] == "pass" else []
    non_ks_flags = [f for f in cell.get("flags", []) if f != "kind_shortfall"]
    return {
        "verdict": ev["verdict"],
        "flags": sorted(set(non_ks_flags) | set(ev["flags"])),
        "achieved_kinds": achieved,
        "metric_values": {**dict(cell.get("metric_values") or {}), **ev["metric_values"]},
    }


def apply_holm_multiplicity_to_cells(
    cells: list[dict[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    raw_pairs_by_cell_id: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
    *,
    p_values_by_cell_id: Mapping[str, float] | None = None,
) -> None:
    """Apply step-down Holm adjustment in-place per use_id where multiplicity == 'holm'."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for cell in cells:
        uid = str(cell.get("use_id", ""))
        use = uses_by_id.get(uid)
        if not isinstance(use, Mapping) or str(use.get("multiplicity", "")) != "holm":
            continue
        blocking = {"input_mismatch", "statistic_undefined", "basis_insufficient", "side_not_invoked", "digest_mismatch", "fixture_mismatch"}
        if any(f in blocking for f in (cell.get("flags") or [])):
            continue
        if cell.get("declared_kind") not in {"behavioural", "association", "distributional"}:
            continue
        if cell.get("declared_kind") == "behavioural" and (_threshold_scalar(use) or 1.0) >= 1.0:
            continue
        groups.setdefault(uid, []).append(cell)

    for uid, group in groups.items():
        use = uses_by_id[uid]
        base_alpha = float(use.get("alpha", 0.05))
        m = len(group)
        if m <= 1:
            continue

        def _sort_key(c: dict[str, Any]) -> float:
            cid = str(c["cell_id"])
            if p_values_by_cell_id and cid in p_values_by_cell_id:
                return float(p_values_by_cell_id[cid])
            if c.get("declared_kind") == "behavioural":
                cnt = c.get("input_counts") or {}
                thr = float(_threshold_scalar(use) or 1.0)
                return clopper_pearson_p_value(int(cnt.get("agreeing", 0)), max(1, int(cnt.get("total", 1))), thr, alternative="greater") * 2.0
            mv = c.get("metric_values") or {}
            p_raw = mv.get("p_value")
            return float(p_raw) if p_raw is not None else 1.0

        ordered = sorted(group, key=_sort_key)
        stop_idx = m
        for i, c in enumerate(ordered):
            alpha_i = base_alpha / float(m - i)
            cid = str(c["cell_id"])
            upd = _recompute_cell_at_alpha(c, use, alpha_i, raw_pairs_by_cell_id.get(cid))
            if upd.get("verdict") == "pass":
                c.update(upd)
            else:
                stop_idx = i
                break

        if stop_idx < m:
            alpha_stop = base_alpha / float(m - stop_idx)
            for c in ordered[stop_idx:]:
                cid = str(c["cell_id"])
                upd = _recompute_cell_at_alpha(c, use, alpha_stop, raw_pairs_by_cell_id.get(cid))
                if upd:
                    c.update(upd)


# ---------------------------------------------------------------------------
# G23: Negative Control Writing & Use-Discrimination Gate
# ---------------------------------------------------------------------------


def _nc_path(store: ParityStore, record_id: str, use_id: str) -> tuple[Path, Path]:
    safe_uid = use_id.replace("/", "_")
    d = store.root / "negative_controls" / record_id
    return d / f"{safe_uid}.json", d / f"{safe_uid}.arrays.npz"


def write_negative_control_evidence(
    *,
    store: Path | ParityStore,
    record_id: str,
    use_id: str,
    run_id: str,
    actor: Mapping[str, Any],
    ours_arrays: Mapping[str, Any] | None = None,
    reference_arrays: Mapping[str, Any] | None = None,
    per_input: Mapping[str, Any] | None = None,
    compared_calls: Sequence[Mapping[str, Any]] = (),
    n_crashed: int = 0,
    defect_location: str = "implementation",
) -> Path:
    """Persist negative-control run evidence for G23 discrimination verification."""
    st = store if isinstance(store, ParityStore) else ParityStore(store)
    json_p, npz_p = _nc_path(st, record_id, use_id)
    packed: dict[str, Any] = {}
    if ours_arrays:
        for k, v in ours_arrays.items():
            packed[f"ours__{k}"] = v
    if reference_arrays:
        for k, v in reference_arrays.items():
            packed[f"ref__{k}"] = v
    if packed:
        atomic_write_bytes(npz_p, encode_npz(packed))

    payload: dict[str, Any] = {
        "schema": "bathos.parity.negative_control.v1",
        "record_id": record_id,
        "use_id": use_id,
        "run_id": run_id,
        "actor": dict(actor),
        "n_crashed": int(n_crashed),
        "defect_location": str(defect_location),
        "compared_calls": [dict(c) for c in compared_calls],
        "has_npz": bool(packed),
        "per_input": dict(per_input) if per_input is not None else None,
    }
    atomic_write_json(json_p, payload)
    return json_p


def _choose_metric_actor_for_use(store: ParityStore, use: Mapping[str, Any]) -> JudgementActor | None:
    jid = str(use.get("judgement_id") or "")
    if not jid:
        return None
    try:
        return load_judgement(store.root, jid).actor
    except (JudgementError, OSError):
        return None


def _nc_failed_gating_metric(
    nc_payload: Mapping[str, Any],
    npz_path: Path,
    *,
    use: Mapping[str, Any],
    tol: Mapping[str, Any] | None,
) -> bool:
    per_input = nc_payload.get("per_input")
    if isinstance(per_input, Mapping) and per_input:
        total = len(per_input)
        agree = sum(
            1
            for entry in per_input.values()
            if isinstance(entry, Mapping) and entry.get("agreed") is True
        )
        kind = str(use.get("parity_kind", ""))
        if kind == "behavioural":
            thr = float(_threshold_scalar(use) or 1.0)
            if thr >= 1.0:
                return agree < total
            _, ci_hi = clopper_pearson_ci(agree, max(1, total), alpha=float(use.get("alpha", 0.05)))
            return ci_hi < thr or (agree / max(1, total)) < thr
        return agree < total

    if not npz_path.exists():
        return False
    raw = {
        k: (np.frombuffer(v.data, dtype=np.dtype(v.dtype).newbyteorder("<")).reshape(v.shape) if isinstance(v, RawArray) else v)
        for k, v in decode_npz(npz_path.read_bytes()).items()
    }
    ours_arrays = {k[len("ours__"):]: v for k, v in raw.items() if k.startswith("ours__")}
    ref_arrays = {k[len("ref__"):]: v for k, v in raw.items() if k.startswith("ref__")}
    if not ours_arrays or not ref_arrays:
        return False

    kind = str(use.get("parity_kind", ""))
    # Built-in elementwise comparator for bitwise / within_tolerance (even if another wrapper is declared)
    if kind == "bitwise":
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            if not compare_bitwise(ours_arrays[k], ref_arrays[k]).equal:
                return True
        return False
    if kind == "within_tolerance":
        atol = float(tol.get("atol", 1e-5)) if isinstance(tol, Mapping) else 1e-5
        rtol = float(tol.get("rtol", 1e-5)) if isinstance(tol, Mapping) else 1e-5
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            try:
                if not compare_within_tolerance(ours_arrays[k], ref_arrays[k], atol=atol, rtol=rtol).within_tolerance:
                    return True
            except ParityMetricError:
                return True
        return False
    if kind == "behavioural":
        fn = use.get("decision_function")
        if isinstance(fn, str) and ":" in fn:
            mod_name, attr = fn.split(":", 1)
            dec = getattr(importlib.import_module(mod_name), attr)
            common = sorted(set(ours_arrays) & set(ref_arrays))
            o_val = ours_arrays[common[0]] if len(common) == 1 else {k: ours_arrays[k] for k in common}
            r_val = ref_arrays[common[0]] if len(common) == 1 else {k: ref_arrays[k] for k in common}
            return dec(o_val) != dec(r_val)
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            if not compare_bitwise(ours_arrays[k], ref_arrays[k]).equal:
                return True
        return False
    ev = evaluate_non_exact_kind(parity_kind=kind, use=use, ours_arrays=ours_arrays, ref_arrays=ref_arrays)
    return ev["verdict"] == "fail"


def collect_nc_run_ids(store: ParityStore, record_id: str) -> list[str]:
    """Return every negative-control run_id recorded under *record_id*."""
    nc_dir = store.root / "negative_controls" / record_id
    if not nc_dir.is_dir():
        return []
    rids: list[str] = []
    for p in sorted(nc_dir.glob("*.json")):
        payload = json.loads(p.read_text(encoding="utf-8"))
        rid = str(payload.get("run_id") or "").strip()
        if rid and rid not in rids:
            rids.append(rid)
    return rids


def check_g23_use_discrimination(
    store: ParityStore,
    *,
    record_id: str,
    cells: list[dict[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    tols_by_id: Mapping[str, Mapping[str, Any]],
    terminal_run_ids: set[str] | None = None,
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Verify every cell's active use has a discriminating, terminal, independent negative control."""
    use_tol_map: dict[str, Mapping[str, Any] | None] = {}
    for c in cells:
        uid = str(c.get("use_id", ""))
        tid = c.get("tolerance_id")
        if tid and tid in tols_by_id:
            use_tol_map.setdefault(uid, tols_by_id[str(tid)])

    checked: dict[str, bool] = {}
    for c in cells:
        if c.get("verdict") != "pass":
            continue
        cid = str(c["cell_id"])
        eff_use = (effective_uses_by_cell_id or {}).get(cid) or uses_by_id.get(str(c.get("use_id", "")))
        if not isinstance(eff_use, Mapping):
            continue
        uid = str(eff_use.get("id") or c.get("use_id", ""))
        if uid not in checked:
            ok = False
            json_p, npz_p = _nc_path(store, record_id, uid)
            if json_p.exists():
                nc = json.loads(json_p.read_text(encoding="utf-8"))
                nc_run_id = str(nc.get("run_id") or "")
                run_ok = terminal_run_ids is None or nc_run_id in terminal_run_ids
                crash_ok = int(nc.get("n_crashed", 0)) == 0
                defect_ok = str(nc.get("defect_location", "implementation")) not in {
                    "evidence_script_output",
                    "script_output_only",
                    "evidence_only",
                }
                actor_ok = True
                cm_actor = _choose_metric_actor_for_use(store, eff_use)
                if cm_actor is not None:
                    try:
                        nc_actor = parse_actor(nc.get("actor"))
                        actor_ok = not same_actor(nc_actor, cm_actor)
                    except JudgementError:
                        actor_ok = False
                if run_ok and crash_ok and defect_ok and actor_ok:
                    ok = _nc_failed_gating_metric(nc, npz_p, use=eff_use, tol=use_tol_map.get(uid))
            checked[uid] = ok

        if not checked[uid]:
            flags = list(c.get("flags") or [])
            if "use_not_discriminated" not in flags:
                flags.append("use_not_discriminated")
            c["flags"] = sorted(flags)
            if c.get("verdict") != "fail":
                c["verdict"] = "inconclusive"
                c["achieved_kinds"] = []
