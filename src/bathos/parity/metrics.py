"""Bitwise, elementwise, and statistical comparison metrics (`bathos.parity.metrics`, WP49b/WP49c).

Implements Spec 261123 §3.4, §12.2 WP49b, and WP49c. Statistical comparison
math delegates to ``cisternal_core.compare`` whenever ``cisternal_core`` is
importable, with an internal fallback when ``cisternal_core`` is unavailable.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from bathos.parity.npy_stdlib import STRING_DTYPE, StringArray
from bathos.parity.sealed_dump import (
    load_sealed_reference_array,
    load_sealed_reference_arrays,
    resolve_sealed_reference_sha256,
)
from bathos.stats_gates import ScipyUnavailableError

_ALLOWED_DISTRIBUTIONAL_PROCEDURES = frozenset({"ci_within_margin", "tost"})
_FORBIDDEN_EQUIVALENCE_PROCEDURES = frozenset(
    {"difference_test", "t_test", "ttest", "welch_t_test", "two_sample_t", "null_difference"}
)


class ParityMetricError(ValueError):
    """Raised when a parity metric receives invalid margins, thresholds, methods, or dtypes."""


class MissingStatsExtraError(ImportError, ScipyUnavailableError):
    """Raised when SciPy-backed TOST is invoked without ``bathos[stats]`` installed."""


@dataclass(frozen=True)
class AssociationComparisonResult:
    """Result of Pearson, Spearman, or Kendall association comparison with confidence interval."""

    method: str
    value: float | None
    ci_low: float | None
    ci_high: float | None
    ci_method: str
    alpha: float
    ci_level: float
    n: int
    n_total: int
    undefined: bool
    status: str
    threshold: float | None = None
    meets_threshold: bool | None = None
    reason: str = ""

    @property
    def statistic(self) -> float | None:
        return self.value

    @property
    def estimate(self) -> float | None:
        return self.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "value": self.value,
            "statistic": self.value,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "ci_method": self.ci_method,
            "alpha": self.alpha,
            "ci_level": self.ci_level,
            "n": self.n,
            "n_total": self.n_total,
            "undefined": self.undefined,
            "status": self.status,
            "threshold": self.threshold,
            "meets_threshold": self.meets_threshold,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DistributionalComparisonResult:
    """Result of distributional equivalence comparison (``ci_within_margin`` or ``tost``)."""

    procedure: str
    equivalent: bool
    mean_diff: float | None
    ci_low: float | None
    ci_high: float | None
    delta_low: float
    delta_high: float
    alpha: float
    ci_level: float
    n_ours: int
    n_ref: int
    undefined: bool
    status: str
    p_value: float | None = None
    p1: float | None = None
    p2: float | None = None
    t1: float | None = None
    t2: float | None = None
    se: float | None = None
    df: float | None = None
    n_bootstrap: int | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure": self.procedure,
            "equivalent": self.equivalent,
            "mean_diff": self.mean_diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "delta_low": self.delta_low,
            "delta_high": self.delta_high,
            "alpha": self.alpha,
            "ci_level": self.ci_level,
            "n_ours": self.n_ours,
            "n_ref": self.n_ref,
            "undefined": self.undefined,
            "status": self.status,
            "p_value": self.p_value,
            "p1": self.p1,
            "p2": self.p2,
            "t1": self.t1,
            "t2": self.t2,
            "se": self.se,
            "df": self.df,
            "n_bootstrap": self.n_bootstrap,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BitwiseComparisonResult:
    """Result of raw-byte bitwise equality check between ``ours`` and ``ref``."""

    equal: bool
    dtype_ours: str
    dtype_ref: str
    shape_ours: tuple[int, ...]
    shape_ref: tuple[int, ...]
    n_differing_bytes: int
    n_bytes: int
    degenerate: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "equal": self.equal,
            "dtype_ours": self.dtype_ours,
            "dtype_ref": self.dtype_ref,
            "shape_ours": list(self.shape_ours),
            "shape_ref": list(self.shape_ref),
            "n_differing_bytes": self.n_differing_bytes,
            "n_bytes": self.n_bytes,
            "degenerate": self.degenerate,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ElementwiseComparisonResult:
    """Result of ``abs(a - b) <= atol + rtol * abs(b)`` with ``b`` as reference."""

    within_tolerance: bool
    max_abs_diff: float | None
    max_rel_diff: float | None
    mean_abs_diff: float | None
    n_exceeding: int
    n_elements: int
    atol: float
    rtol: float
    dtype_ours: str
    dtype_ref: str
    shape_ours: tuple[int, ...]
    shape_ref: tuple[int, ...]
    nonfinite_mismatch: bool = False
    degenerate: bool = False
    dtype_mismatch: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "within_tolerance": self.within_tolerance,
            "max_abs_diff": self.max_abs_diff,
            "max_rel_diff": self.max_rel_diff,
            "mean_abs_diff": self.mean_abs_diff,
            "n_exceeding": self.n_exceeding,
            "n_elements": self.n_elements,
            "atol": self.atol,
            "rtol": self.rtol,
            "dtype_ours": self.dtype_ours,
            "dtype_ref": self.dtype_ref,
            "shape_ours": list(self.shape_ours),
            "shape_ref": list(self.shape_ref),
            "nonfinite_mismatch": self.nonfinite_mismatch,
            "degenerate": self.degenerate,
            "dtype_mismatch": self.dtype_mismatch,
            "reason": self.reason,
        }


def _le_c_contiguous(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr)
    if arr.dtype.byteorder == ">":
        arr = arr.astype(arr.dtype.newbyteorder("<"), copy=True)
    return np.ascontiguousarray(arr)


def _validate_bool_bytes(arr: np.ndarray, side: str) -> None:
    if arr.dtype.kind == "b":
        raw = np.frombuffer(arr.tobytes("C"), dtype=np.uint8)
        if raw.size and int(np.max(raw)) > 1:
            raise ValueError(f"bool (|b1) array on {side} contains byte values outside {{0, 1}}")


def compare_bitwise_strings(ours: StringArray, ref: StringArray) -> BitwiseComparisonResult:
    """Compare two :class:`StringArray` instances byte-for-byte without NumPy ``<U``.

    An array containing ``""`` (e.g. ``StringArray.from_sequence([""])``) has 1 element and
    is valid (``degenerate=False``); only 0-element arrays are degenerate.
    """
    if not isinstance(ours, StringArray) or not isinstance(ref, StringArray):
        raise TypeError(
            "compare_bitwise_strings requires StringArray (str.utf8) instances; NumPy <U is forbidden"
        )
    if ours.shape != ref.shape:
        p_a = ours.payload_bytes()
        p_b = ref.payload_bytes()
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=STRING_DTYPE,
            dtype_ref=STRING_DTYPE,
            shape_ours=ours.shape,
            shape_ref=ref.shape,
            n_differing_bytes=0,
            n_bytes=max(len(p_a), len(p_b)),
            reason=f"shape mismatch: ours={ours.shape} vs ref={ref.shape}",
        )
    p_a = ours.payload_bytes()
    p_b = ref.payload_bytes()
    if ours.size == 0:
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=STRING_DTYPE,
            dtype_ref=STRING_DTYPE,
            shape_ours=ours.shape,
            shape_ref=ref.shape,
            n_differing_bytes=0,
            n_bytes=len(p_b),
            degenerate=True,
            reason="degenerate empty array (0 elements)",
        )
    min_len = min(len(p_a), len(p_b))
    n_diff = sum(1 for x, y in zip(p_a[:min_len], p_b[:min_len], strict=True) if x != y) + abs(
        len(p_a) - len(p_b)
    )
    return BitwiseComparisonResult(
        equal=(p_a == p_b),
        dtype_ours=STRING_DTYPE,
        dtype_ref=STRING_DTYPE,
        shape_ours=ours.shape,
        shape_ref=ref.shape,
        n_differing_bytes=n_diff,
        n_bytes=max(len(p_a), len(p_b)),
        degenerate=False,
        reason="" if p_a == p_b else f"{n_diff} byte(s) differ in str.utf8 payload",
    )


def compare_bitwise(
    ours: Any,
    ref: Any,
    *,
    allow_all_nonfinite_matching_masks: bool = False,
) -> BitwiseComparisonResult:
    """Compare raw little-endian C-order bytes of ``ours`` and ``ref``.

    Requires identical dtype and shape; ``+0.0`` and ``-0.0`` are unequal,
    and differing NaN bit payloads are unequal (§3.4).

    When ``allow_all_nonfinite_matching_masks=True`` (used for ``bug_compatible``
    reference defects, §3.14.3), all-nonfinite arrays do not short-circuit to
    ``degenerate=True`` and are compared byte-for-byte normally.
    """
    if isinstance(ours, StringArray) and isinstance(ref, StringArray):
        return compare_bitwise_strings(ours, ref)
    if isinstance(ours, StringArray) or isinstance(ref, StringArray):
        dt_o = STRING_DTYPE if isinstance(ours, StringArray) else np.asarray(ours).dtype.str
        dt_r = STRING_DTYPE if isinstance(ref, StringArray) else np.asarray(ref).dtype.str
        sh_o = ours.shape if isinstance(ours, StringArray) else np.asarray(ours).shape
        sh_r = ref.shape if isinstance(ref, StringArray) else np.asarray(ref).shape
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=dt_o,
            dtype_ref=dt_r,
            shape_ours=sh_o,
            shape_ref=sh_r,
            n_differing_bytes=0,
            n_bytes=0,
            reason=f"dtype mismatch: ours={dt_o} vs ref={dt_r}",
        )
    a = _le_c_contiguous(ours)
    b = _le_c_contiguous(ref)
    if a.dtype.kind in ("U", "S") or b.dtype.kind in ("U", "S"):
        raise ValueError("NumPy string arrays (<U/|S) are forbidden; use StringArray (str.utf8)")
    _validate_bool_bytes(a, "ours")
    _validate_bool_bytes(b, "ref")
    if a.dtype != b.dtype:
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            n_differing_bytes=0,
            n_bytes=max(a.nbytes, b.nbytes),
            reason=f"dtype mismatch: ours={a.dtype.str} vs ref={b.dtype.str}",
        )
    if a.shape != b.shape:
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            n_differing_bytes=0,
            n_bytes=max(a.nbytes, b.nbytes),
            reason=f"shape mismatch: ours={a.shape} vs ref={b.shape}",
        )
    a_bytes = np.frombuffer(a.tobytes("C"), dtype=np.uint8)
    b_bytes = np.frombuffer(b.tobytes("C"), dtype=np.uint8)
    diff_mask = a_bytes != b_bytes
    n_diff = int(np.count_nonzero(diff_mask))
    if b.size == 0:
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            n_differing_bytes=0,
            n_bytes=0,
            degenerate=True,
            reason="degenerate empty array (0 elements)",
        )
    if (
        not allow_all_nonfinite_matching_masks
        and (np.issubdtype(b.dtype, np.floating) or np.issubdtype(b.dtype, np.complexfloating))
        and not np.any(np.isfinite(b))
    ):
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            n_differing_bytes=n_diff,
            n_bytes=int(b_bytes.size),
            degenerate=True,
            reason="degenerate all-nonfinite reference array",
        )
    return BitwiseComparisonResult(
        equal=(n_diff == 0),
        dtype_ours=a.dtype.str,
        dtype_ref=b.dtype.str,
        shape_ours=a.shape,
        shape_ref=b.shape,
        n_differing_bytes=n_diff,
        n_bytes=int(b_bytes.size),
        reason="" if n_diff == 0 else f"{n_diff} of {b_bytes.size} byte(s) differ",
    )


def _nonfinite_pattern_matches(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> bool:
    if np.iscomplexobj(a) or np.iscomplexobj(b):
        ac = a.astype(np.complex128)
        bc = b.astype(np.complex128)
        return (
            _nonfinite_pattern_matches(ac.real, bc.real, mask)
            and _nonfinite_pattern_matches(ac.imag, bc.imag, mask)
        )
    a_sub = a[mask]
    b_sub = b[mask]
    return bool(
        np.array_equal(np.isnan(a_sub), np.isnan(b_sub))
        and np.array_equal(np.isposinf(a_sub), np.isposinf(b_sub))
        and np.array_equal(np.isneginf(a_sub), np.isneginf(b_sub))
    )


def _exact_int_abs_diff(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, bool]:
    """Return exact non-negative integer differences without float64 truncation.

    Returns ``(diffs, is_uint64_ndarray)``. Uses uint64 arithmetic whenever both arrays
    can be subtracted without overflowing uint64; falls back to Python int objects only
    when mixing negative signed ints with >=2**63 unsigned ints.
    """
    a_u64 = a.dtype == np.uint64
    b_u64 = b.dtype == np.uint64
    if not a_u64 and not b_u64:
        ai = a.astype(np.int64)
        bi = b.astype(np.int64)
        hi = np.maximum(ai, bi).astype(np.uint64)
        lo = np.minimum(ai, bi).astype(np.uint64)
        return hi - lo, True
    if a_u64 and b_u64:
        hi = np.maximum(a, b)
        lo = np.minimum(a, b)
        return hi - lo, True
    # One uint64, one signed/smaller unsigned: check if signed side has negatives while uint64 >= 2**63
    if a_u64:
        u_arr, s_arr = a, b
    else:
        u_arr, s_arr = b, a
    if s_arr.dtype.kind == "u":
        u2 = s_arr.astype(np.uint64)
        return np.maximum(u_arr, u2) - np.minimum(u_arr, u2), True
    # Signed vs uint64
    if not np.any(s_arr < 0):
        u2 = s_arr.astype(np.uint64)
        return np.maximum(u_arr, u2) - np.minimum(u_arr, u2), True
    # Mixed negative signed and uint64: exact Python ints
    flat_diffs = [abs(int(x) - int(y)) for x, y in zip(a.ravel().tolist(), b.ravel().tolist(), strict=True)]
    return np.array(flat_diffs, dtype=object).reshape(a.shape), False


def _reject_exact_only_dtype(arr: np.ndarray | StringArray, side: str) -> None:
    if isinstance(arr, StringArray):
        raise ValueError(
            f"G10: within_tolerance is forbidden for str.utf8 ({side}); only bitwise or behavioural apply"
        )
    if arr.dtype.kind == "b":
        raise ValueError(
            f"G10: within_tolerance is forbidden for bool (|b1) ({side}); only bitwise or behavioural apply"
        )
    if arr.dtype == np.int64:
        raise ValueError(
            f"G10: within_tolerance is forbidden for int64 (<i8) ({side}); only bitwise or behavioural apply"
        )
    if arr.dtype.kind in ("U", "S", "T"):
        raise ValueError(
            f"G10: within_tolerance is forbidden for string dtype {arr.dtype.str!r} ({side})"
        )


def compare_within_tolerance(
    ours: np.ndarray | StringArray,
    ref: np.ndarray | StringArray,
    *,
    atol: float,
    rtol: float,
    allow_all_nonfinite_matching_masks: bool = False,
) -> ElementwiseComparisonResult:
    """Compare ``abs(a - b) <= atol + rtol * abs(b)`` with ``b`` the reference side (§3.4).

    When ``allow_all_nonfinite_matching_masks=True`` (used for ``bug_compatible``
    reference defects, §3.14.3), matching non-finite masks (including all-NaN) pass
    without short-circuiting to ``degenerate=True``, while mismatched masks still fail.
    """
    if isinstance(atol, bool) or isinstance(rtol, bool):
        raise ValueError(f"atol and rtol must be finite non-negative floats (got atol={atol}, rtol={rtol})")
    atol_f = float(atol)
    rtol_f = float(rtol)
    if not (math.isfinite(atol_f) and math.isfinite(rtol_f)) or atol_f < 0 or rtol_f < 0:
        raise ValueError(f"atol and rtol must be finite and non-negative (got atol={atol}, rtol={rtol})")
    if isinstance(ours, StringArray):
        _reject_exact_only_dtype(ours, "ours")
    if isinstance(ref, StringArray):
        _reject_exact_only_dtype(ref, "ref")
    a = np.asarray(ours)
    b = np.asarray(ref)
    _reject_exact_only_dtype(a, "ours")
    _reject_exact_only_dtype(b, "ref")
    if a.shape != b.shape:
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=int(max(a.size, b.size)),
            n_elements=int(b.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            reason=f"shape mismatch: ours={a.shape} vs ref={b.shape}",
        )
    if a.dtype.newbyteorder("<") != b.dtype.newbyteorder("<"):
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=int(b.size),
            n_elements=int(b.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            dtype_mismatch=True,
            reason=f"dtype mismatch: ours={a.dtype.str} vs ref={b.dtype.str}",
        )

    is_complex = np.iscomplexobj(a) or np.iscomplexobj(b)
    is_exact_int = (
        not is_complex
        and a.dtype.kind in ("i", "u", "b")
        and b.dtype.kind in ("i", "u", "b")
    )

    if is_exact_int:
        if b.size == 0:
            return ElementwiseComparisonResult(
                within_tolerance=False,
                max_abs_diff=None,
                max_rel_diff=None,
                mean_abs_diff=None,
                n_exceeding=0,
                n_elements=0,
                atol=atol_f,
                rtol=rtol_f,
                dtype_ours=a.dtype.str,
                dtype_ref=b.dtype.str,
                shape_ours=a.shape,
                shape_ref=b.shape,
                degenerate=True,
                reason="degenerate empty array (0 elements)",
            )
        diffs, is_u64 = _exact_int_abs_diff(a, b)
        b_abs_float = np.abs(b.astype(np.float64))
        bound = atol_f + rtol_f * b_abs_float
        if is_u64:
            max_u64_float = float(2**64)
            floor_b = np.floor(bound)
            # For integer d >= 0 and real B >= 0: d > B iff d > floor(B).
            never_exceed = ~np.isfinite(bound) | (floor_b >= max_u64_float)
            safe_floor = np.where(never_exceed, 0.0, np.maximum(floor_b, 0.0)).astype(np.uint64)
            exceed = (~never_exceed) & (diffs > safe_floor)
        else:
            b_list = b.ravel().tolist()
            d_list = diffs.ravel().tolist()
            exceed_list = [
                d > math.floor(atol_f + rtol_f * abs(int(bv)))
                if math.isfinite(atol_f + rtol_f * abs(int(bv)))
                else False
                for d, bv in zip(d_list, b_list, strict=True)
            ]
            exceed = np.array(exceed_list, dtype=bool)
        n_exceed = int(np.count_nonzero(exceed))
        abs_diff_f = diffs.astype(np.float64)
        nonzero_b = b_abs_float > 0
        rel_diff = np.where(nonzero_b, abs_diff_f / np.where(nonzero_b, b_abs_float, 1.0), 0.0)
        return ElementwiseComparisonResult(
            within_tolerance=(n_exceed == 0),
            max_abs_diff=float(np.max(abs_diff_f)),
            max_rel_diff=float(np.max(rel_diff)),
            mean_abs_diff=float(np.mean(abs_diff_f)),
            n_exceeding=n_exceed,
            n_elements=int(b.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            reason="" if n_exceed == 0 else f"{n_exceed} element(s) exceed tolerance band",
        )

    a_cmp = a.astype(np.complex128) if is_complex else a.astype(np.float64)
    b_cmp = b.astype(np.complex128) if is_complex else b.astype(np.float64)
    fin_a = np.isfinite(a_cmp)
    fin_b = np.isfinite(b_cmp)
    if not np.array_equal(fin_a, fin_b):
        n_bad = int(np.count_nonzero(fin_a != fin_b))
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=n_bad,
            n_elements=int(b_cmp.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            nonfinite_mismatch=True,
            reason=f"non-finite mask mismatch on {n_bad} element(s)",
        )

    nonfin_mask = ~fin_b
    if np.any(nonfin_mask) and not _nonfinite_pattern_matches(a_cmp, b_cmp, nonfin_mask):
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=int(np.count_nonzero(nonfin_mask)),
            n_elements=int(b_cmp.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            nonfinite_mismatch=True,
            reason="non-finite values differ between NaN/+inf/-inf",
        )

    if b_cmp.size == 0:
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=0,
            n_elements=0,
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            degenerate=True,
            reason="degenerate empty array (0 elements)",
        )

    if not np.any(fin_b):
        if allow_all_nonfinite_matching_masks:
            return ElementwiseComparisonResult(
                within_tolerance=True,
                max_abs_diff=None,
                max_rel_diff=None,
                mean_abs_diff=None,
                n_exceeding=0,
                n_elements=int(b_cmp.size),
                atol=atol_f,
                rtol=rtol_f,
                dtype_ours=a.dtype.str,
                dtype_ref=b.dtype.str,
                shape_ours=a.shape,
                shape_ref=b.shape,
                nonfinite_mismatch=False,
                degenerate=False,
                reason="",
            )
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=0,
            n_elements=int(b_cmp.size),
            atol=atol_f,
            rtol=rtol_f,
            dtype_ours=a.dtype.str,
            dtype_ref=b.dtype.str,
            shape_ours=a.shape,
            shape_ref=b.shape,
            degenerate=True,
            reason="degenerate all-nonfinite reference array",
        )

    a_fin = a_cmp[fin_b]
    b_fin = b_cmp[fin_b]
    abs_diff = np.abs(a_fin - b_fin)
    abs_b = np.abs(b_fin)
    bound = atol_f + rtol_f * abs_b
    exceed = abs_diff > bound
    n_exceed = int(np.count_nonzero(exceed))
    nonzero_b = abs_b > 0
    rel_diff = np.where(nonzero_b, abs_diff / np.where(nonzero_b, abs_b, 1.0), 0.0)

    return ElementwiseComparisonResult(
        within_tolerance=(n_exceed == 0),
        max_abs_diff=float(np.max(abs_diff)),
        max_rel_diff=float(np.max(rel_diff)),
        mean_abs_diff=float(np.mean(abs_diff)),
        n_exceeding=n_exceed,
        n_elements=int(b_cmp.size),
        atol=atol_f,
        rtol=rtol_f,
        dtype_ours=a.dtype.str,
        dtype_ref=b.dtype.str,
        shape_ours=a.shape,
        shape_ref=b.shape,
        reason="" if n_exceed == 0 else f"{n_exceed} element(s) exceed tolerance band",
    )


def get_backend_identity() -> dict[str, str]:
    """Return comparison-backend identity metadata recorded in `grade_inputs`."""
    provider, mod = _load_stats_backend()
    if provider == "cisternal-core":
        if hasattr(mod, "get_backend_identity"):
            ident = dict(mod.get_backend_identity())
            return {str(k): str(v) for k, v in ident.items()}
        mod_file = getattr(mod, "__file__", None)
        file_sha = (
            hashlib.sha256(Path(mod_file).resolve().read_bytes()).hexdigest()
            if isinstance(mod_file, str) and Path(mod_file).is_file()
            else hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()
        )
        try:
            dist_ver = importlib.metadata.version("cisternal-core")
        except importlib.metadata.PackageNotFoundError:
            dist_ver = str(getattr(mod, "__version__", "unknown"))
        return {
            "name": "numpy",
            "distribution": "cisternal-core",
            "version": dist_ver,
            "numpy_version": str(np.__version__),
            "file_sha256": file_sha,
        }
    file_path = Path(__file__).resolve()
    file_sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return {
        "name": "numpy",
        "distribution": "bathos",
        "numpy_version": str(np.__version__),
        "file_sha256": file_sha,
    }


def _load_stats_backend() -> tuple[str, Any]:
    """Return ``('cisternal-core', cisternal_core.compare)`` or fallback module."""
    try:
        mod = importlib.import_module("cisternal_core.compare")
        if hasattr(mod, "compare_association") and hasattr(mod, "compare_ci_within_margin"):
            return "cisternal-core", mod
    except ImportError:
        pass
    from bathos.parity import _stats_fallback

    return "bathos-fallback", _stats_fallback


def get_stats_backend_info() -> dict[str, str]:
    """Return active statistical comparison provider metadata."""
    provider, _backend = _load_stats_backend()
    return {
        "provider": provider,
        "numpy_version": str(np.__version__),
    }


def _reject_stats_unsupported_dtype(obj: Any, side: str, op: str) -> None:
    if isinstance(obj, StringArray):
        raise ParityMetricError(f"{op} is forbidden for str.utf8 ({side})")
    arr = np.asarray(obj)
    if arr.dtype.kind == "b":
        raise ParityMetricError(f"{op} is forbidden for bool (|b1) ({side})")
    if arr.dtype in (np.int64, np.uint64):
        raise ParityMetricError(
            f"{op} refuses {arr.dtype.str} ({side}) to prevent silent float64 precision loss"
        )
    if np.iscomplexobj(arr):
        raise ParityMetricError(
            f"{op} refuses complex dtype {arr.dtype.str} ({side}) to prevent silent imaginary-part loss"
        )
    if arr.dtype.kind in ("U", "S", "T", "O"):
        raise ParityMetricError(f"{op} is forbidden for dtype {arr.dtype.str!r} ({side})")


def _validate_finite_float(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ParityMetricError(f"{name} must be a finite float, got {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ParityMetricError(f"{name} must be a finite float, got {val!r}") from exc
    if not math.isfinite(f):
        raise ParityMetricError(f"{name} must be finite (not NaN or Inf), got {val!r}")
    return f


def _validate_equivalence_method(method: str, *, expected: str | None = None) -> str:
    norm = str(method).strip().lower()
    if norm in _FORBIDDEN_EQUIVALENCE_PROCEDURES:
        raise ParityMetricError(
            f"{method!r} is a difference test and cannot establish distributional equivalence; "
            "use 'ci_within_margin' or 'tost'"
        )
    if norm not in _ALLOWED_DISTRIBUTIONAL_PROCEDURES:
        raise ParityMetricError(
            f"Unsupported distributional equivalence procedure {method!r}; "
            "expected 'ci_within_margin' or 'tost'"
        )
    if expected is not None and norm != expected:
        raise ParityMetricError(
            f"Procedure {method!r} does not match {expected!r} for distributional equivalence"
        )
    return norm


def compare_association(
    ours: Any,
    ref: Any,
    *,
    method: str = "spearman",
    alpha: float = 0.05,
    min_n: int = 3,
    threshold: float | None = None,
    ci_method: str | None = None,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> AssociationComparisonResult:
    """Compute Pearson, Spearman, or Kendall association with confidence interval.

    All-tied or insufficient-n inputs return ``value=None`` and ``status='undefined'``.
    """
    _reject_stats_unsupported_dtype(ours, "ours", "association")
    _reject_stats_unsupported_dtype(ref, "ref", "association")
    alpha_f = _validate_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ParityMetricError(f"alpha must lie strictly in (0, 1), got {alpha!r}")
    thresh_f: float | None = None
    if threshold is not None:
        thresh_f = _validate_finite_float(threshold, "threshold")
        if not (-1.0 <= thresh_f <= 1.0):
            raise ParityMetricError(f"threshold must lie in [-1, 1], got {threshold!r}")
    if isinstance(min_n, bool) or not isinstance(min_n, int) or min_n < 3:
        raise ParityMetricError(f"min_n must be an integer >= 3, got {min_n!r}")
    if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
        raise ParityMetricError(f"n_bootstrap must be an integer >= 100, got {n_bootstrap!r}")

    _provider, backend = _load_stats_backend()
    try:
        raw = backend.compare_association(
            ours,
            ref,
            method=method,
            alpha=alpha_f,
            min_n=min_n,
            threshold=thresh_f,
            ci_method=ci_method,
            n_bootstrap=n_bootstrap,
            seed=seed,
        )
    except ValueError as exc:
        raise ParityMetricError(str(exc)) from exc

    val = raw["statistic"]
    ci_low = raw["ci_low"]
    ci_high = raw["ci_high"]
    undefined = bool(raw["undefined"])
    meets: bool | None = None
    if thresh_f is not None:
        meets = bool(not undefined and ci_low is not None and float(ci_low) >= thresh_f)

    return AssociationComparisonResult(
        method=str(raw["method"]),
        value=None if val is None else float(val),
        ci_low=None if ci_low is None else float(ci_low),
        ci_high=None if ci_high is None else float(ci_high),
        ci_method=str(raw.get("ci_method", ci_method or "fisher_z")),
        alpha=float(raw["alpha"]),
        ci_level=float(raw.get("ci_level", 1.0 - alpha_f)),
        n=int(raw["n"]),
        n_total=int(raw["n_total"]),
        undefined=undefined,
        status=str(raw["status"]),
        threshold=thresh_f,
        meets_threshold=meets,
        reason=str(raw.get("reason", "")),
    )


def compare_pearson(
    ours: Any,
    ref: Any,
    *,
    alpha: float = 0.05,
    min_n: int = 3,
    threshold: float | None = None,
    ci_method: str | None = None,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> AssociationComparisonResult:
    """Pearson correlation with confidence interval."""
    return compare_association(
        ours,
        ref,
        method="pearson",
        alpha=alpha,
        min_n=min_n,
        threshold=threshold,
        ci_method=ci_method,
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def compare_spearman(
    ours: Any,
    ref: Any,
    *,
    alpha: float = 0.05,
    min_n: int = 3,
    threshold: float | None = None,
    ci_method: str | None = None,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> AssociationComparisonResult:
    """Spearman rank correlation with confidence interval."""
    return compare_association(
        ours,
        ref,
        method="spearman",
        alpha=alpha,
        min_n=min_n,
        threshold=threshold,
        ci_method=ci_method,
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def compare_kendall(
    ours: Any,
    ref: Any,
    *,
    alpha: float = 0.05,
    min_n: int = 3,
    threshold: float | None = None,
    ci_method: str | None = None,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> AssociationComparisonResult:
    """Kendall tau-b rank correlation with confidence interval."""
    return compare_association(
        ours,
        ref,
        method="kendall",
        alpha=alpha,
        min_n=min_n,
        threshold=threshold,
        ci_method=ci_method,
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def _resolve_margins(
    *,
    delta: float | None,
    delta_low: float | None,
    delta_high: float | None,
) -> tuple[float, float, float]:
    if delta is not None and (delta_low is not None or delta_high is not None):
        raise ParityMetricError("Pass either delta or (delta_low, delta_high), not both")
    if delta is not None:
        d = _validate_finite_float(delta, "delta")
        if d <= 0.0:
            raise ParityMetricError(f"delta must be strictly positive, got {delta!r}")
        return -d, d, d
    if delta_low is not None and delta_high is not None:
        lo = _validate_finite_float(delta_low, "delta_low")
        hi = _validate_finite_float(delta_high, "delta_high")
        if lo >= hi:
            raise ParityMetricError(
                f"delta_low must be strictly less than delta_high (got {lo} >= {hi})"
            )
        scale = max(abs(lo), abs(hi), 0.5 * (hi - lo))
        return lo, hi, scale
    raise ParityMetricError("Either delta or both delta_low and delta_high must be provided")


def compare_ci_within_margin(
    ours: Any,
    ref: Any,
    *,
    delta: float | None = None,
    delta_low: float | None = None,
    delta_high: float | None = None,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    seed: int = 0,
    method: str = "ci_within_margin",
) -> DistributionalComparisonResult:
    """NumPy bootstrap equivalence test checking CI falls inside ``[delta_low, delta_high]``."""
    _validate_equivalence_method(method, expected="ci_within_margin")
    _reject_stats_unsupported_dtype(ours, "ours", "ci_within_margin")
    _reject_stats_unsupported_dtype(ref, "ref", "ci_within_margin")
    lo, hi, backend_delta = _resolve_margins(
        delta=delta, delta_low=delta_low, delta_high=delta_high
    )
    alpha_f = _validate_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ParityMetricError(f"alpha must lie strictly in (0, 1), got {alpha!r}")
    if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
        raise ParityMetricError(f"n_bootstrap must be an integer >= 100, got {n_bootstrap!r}")

    _provider, backend = _load_stats_backend()
    try:
        raw = backend.compare_ci_within_margin(
            ours,
            ref,
            delta=backend_delta,
            alpha=alpha_f,
            n_bootstrap=n_bootstrap,
            seed=seed,
        )
    except ValueError as exc:
        raise ParityMetricError(str(exc)) from exc

    undefined = bool(raw["undefined"])
    ci_low = raw["ci_low"]
    ci_high = raw["ci_high"]
    equivalent = (
        (not undefined)
        and ci_low is not None
        and ci_high is not None
        and float(ci_low) > lo
        and float(ci_high) < hi
    )
    return DistributionalComparisonResult(
        procedure="ci_within_margin",
        equivalent=equivalent,
        mean_diff=None if raw["mean_diff"] is None else float(raw["mean_diff"]),
        ci_low=None if ci_low is None else float(ci_low),
        ci_high=None if ci_high is None else float(ci_high),
        delta_low=lo,
        delta_high=hi,
        alpha=float(raw["alpha"]),
        ci_level=float(raw["ci_level"]),
        n_ours=int(raw["n_ours"]),
        n_ref=int(raw["n_ref"]),
        undefined=undefined,
        status=str(raw["status"]),
        n_bootstrap=int(raw.get("n_bootstrap", n_bootstrap)),
        reason=str(raw.get("reason", "")),
    )


def compare_tost(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
    method: str = "tost",
) -> DistributionalComparisonResult:
    """Welch Two One-Sided Tests (TOST) requiring the ``bathos[stats]`` extra (``scipy``)."""
    _validate_equivalence_method(method, expected="tost")
    _reject_stats_unsupported_dtype(ours, "ours", "tost")
    _reject_stats_unsupported_dtype(ref, "ref", "tost")
    d = _validate_finite_float(delta, "delta")
    if d <= 0.0:
        raise ParityMetricError(f"delta must be strictly positive, got {delta!r}")
    alpha_f = _validate_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 0.5):
        raise ParityMetricError(f"alpha must lie strictly in (0, 0.5), got {alpha!r}")

    try:
        importlib.import_module("scipy.stats")
    except ImportError as exc:
        raise MissingStatsExtraError(
            "scipy is required for TOST distributional equivalence; "
            "install with: pip install 'bathos[stats]' (or uv tool install 'bathos[stats]')"
        ) from exc

    _provider, backend = _load_stats_backend()
    try:
        raw = backend.compare_tost(ours, ref, delta=d, alpha=alpha_f)
    except ImportError as exc:
        raise MissingStatsExtraError(
            "scipy is required for TOST distributional equivalence; "
            "install with: pip install 'bathos[stats]' (or uv tool install 'bathos[stats]')"
        ) from exc
    except ValueError as exc:
        raise ParityMetricError(str(exc)) from exc

    undefined = bool(raw["undefined"])
    p_val = raw["p_value"]
    equivalent = (not undefined) and p_val is not None and float(p_val) < alpha_f
    return DistributionalComparisonResult(
        procedure="tost",
        equivalent=equivalent,
        mean_diff=None if raw["mean_diff"] is None else float(raw["mean_diff"]),
        ci_low=None if raw["ci_low"] is None else float(raw["ci_low"]),
        ci_high=None if raw["ci_high"] is None else float(raw["ci_high"]),
        delta_low=-d,
        delta_high=d,
        alpha=float(raw["alpha"]),
        ci_level=float(raw["ci_level"]),
        n_ours=int(raw["n_ours"]),
        n_ref=int(raw["n_ref"]),
        undefined=undefined,
        status=str(raw["status"]),
        p_value=None if p_val is None else float(p_val),
        p1=None if raw["p1"] is None else float(raw["p1"]),
        p2=None if raw["p2"] is None else float(raw["p2"]),
        t1=None if raw["t1"] is None else float(raw["t1"]),
        t2=None if raw["t2"] is None else float(raw["t2"]),
        se=None if raw["se"] is None else float(raw["se"]),
        df=None if raw["df"] is None else float(raw["df"]),
        reason=str(raw.get("reason", "")),
    )


def compare_distributional(
    ours: Any,
    ref: Any,
    *,
    procedure: str = "ci_within_margin",
    delta: float | None = None,
    delta_low: float | None = None,
    delta_high: float | None = None,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> DistributionalComparisonResult:
    """Run distributional equivalence (``ci_within_margin`` or ``tost``); refuses difference tests."""
    norm = _validate_equivalence_method(procedure)
    if norm == "ci_within_margin":
        return compare_ci_within_margin(
            ours,
            ref,
            delta=delta,
            delta_low=delta_low,
            delta_high=delta_high,
            alpha=alpha,
            n_bootstrap=n_bootstrap,
            seed=seed,
        )
    if delta is None or delta_low is not None or delta_high is not None:
        raise ParityMetricError("TOST requires a symmetric positive scalar delta")
    return compare_tost(ours, ref, delta=delta, alpha=alpha)


__all__ = [
    "AssociationComparisonResult",
    "BitwiseComparisonResult",
    "DistributionalComparisonResult",
    "ElementwiseComparisonResult",
    "MissingStatsExtraError",
    "ParityMetricError",
    "compare_association",
    "compare_bitwise",
    "compare_bitwise_strings",
    "compare_ci_within_margin",
    "compare_distributional",
    "compare_kendall",
    "compare_pearson",
    "compare_spearman",
    "compare_tost",
    "compare_within_tolerance",
    "get_backend_identity",
    "get_stats_backend_info",
    "load_sealed_reference_array",
    "load_sealed_reference_arrays",
    "resolve_sealed_reference_sha256",
]
