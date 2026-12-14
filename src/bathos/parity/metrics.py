"""Bitwise, elementwise, and statistical comparison metrics (`bathos.parity.metrics`, WP49b/WP49c/WP54).

Implements Spec 261123 §3.4, §8.2 contract 7, §12.2 WP49b/WP49c/WP54.
All bitwise, elementwise, and statistical comparison math delegates unconditionally
to ``cisternal-core[numpy]`` (``cisternal_core.compare`` / :class:`ComparisonBackend`).
"""

from __future__ import annotations

import importlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

try:
    from cisternal_core.compare import (
        ArrayPayload,
        ComparisonBackend,
        ComparisonProtocolError,
        MissingOptionalDependencyError,
        run_backend_comparison,
        validate_backend_result,
    )
except ImportError as exc:  # pragma: no cover - surfaced explicitly when dependency is absent
    raise ImportError(
        "bathos.parity.metrics requires cisternal-core[numpy]>=0.1.0 "
        "(module 'cisternal_core.compare' is not installed)."
    ) from exc

from bathos.parity.npy_stdlib import StringArray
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


def _require_compare_module() -> Any:
    """Import ``cisternal_core.compare`` unconditionally; raise ``ImportError`` if absent."""
    try:
        mod = importlib.import_module("cisternal_core.compare")
    except ImportError as exc:
        raise ImportError(
            "bathos.parity.metrics requires cisternal-core[numpy]>=0.1.0 "
            "(module 'cisternal_core.compare' is not installed)."
        ) from exc
    if not hasattr(mod, "get_numpy_backend"):
        raise ImportError(
            "bathos.parity.metrics requires cisternal-core[numpy]>=0.1.0 "
            "providing get_numpy_backend()."
        )
    return mod


def get_comparison_backend() -> ComparisonBackend:
    """Return the active ``cisternal-core[numpy]`` :class:`ComparisonBackend` instance."""
    mod = _require_compare_module()
    backend = mod.get_numpy_backend()
    if not isinstance(backend, ComparisonBackend):
        raise ComparisonProtocolError(
            f"cisternal_core.compare backend {type(backend).__name__} does not implement ComparisonBackend"
        )
    return backend


def compare_cell(
    ours: Sequence[ArrayPayload],
    ref: Sequence[ArrayPayload],
    *,
    kind: str,
    params: Mapping[str, Any] | None = None,
    backend: ComparisonBackend | None = None,
) -> dict[str, Any]:
    """Execute a cell comparison via :class:`ComparisonBackend` and enforce contract 7."""
    active_backend = get_comparison_backend() if backend is None else backend
    return dict(
        run_backend_comparison(
            active_backend,
            ours,
            ref,
            kind=kind,
            params=params,
        )
    )


def _bitwise_result_from_backend(raw: Mapping[str, Any]) -> BitwiseComparisonResult:
    return BitwiseComparisonResult(
        equal=bool(raw["equal"]),
        dtype_ours=str(raw["dtype_ours"]),
        dtype_ref=str(raw["dtype_ref"]),
        shape_ours=tuple(int(d) for d in raw["shape_ours"]),
        shape_ref=tuple(int(d) for d in raw["shape_ref"]),
        n_differing_bytes=int(raw["n_differing_bytes"]),
        n_bytes=int(raw["n_bytes"]),
        degenerate=bool(raw.get("degenerate", False)),
        reason=str(raw.get("reason", "")),
    )


def _elementwise_result_from_backend(raw: Mapping[str, Any]) -> ElementwiseComparisonResult:
    max_abs = raw["max_abs_diff"]
    max_rel = raw["max_rel_diff"]
    mean_abs = raw["mean_abs_diff"]
    return ElementwiseComparisonResult(
        within_tolerance=bool(raw["within_tolerance"]),
        max_abs_diff=None if max_abs is None else float(max_abs),
        max_rel_diff=None if max_rel is None else float(max_rel),
        mean_abs_diff=None if mean_abs is None else float(mean_abs),
        n_exceeding=int(raw["n_exceeding"]),
        n_elements=int(raw["n_elements"]),
        atol=float(raw["atol"]),
        rtol=float(raw["rtol"]),
        dtype_ours=str(raw["dtype_ours"]),
        dtype_ref=str(raw["dtype_ref"]),
        shape_ours=tuple(int(d) for d in raw["shape_ours"]),
        shape_ref=tuple(int(d) for d in raw["shape_ref"]),
        nonfinite_mismatch=bool(raw.get("nonfinite_mismatch", False)),
        degenerate=bool(raw.get("degenerate", False)),
        dtype_mismatch=bool(raw.get("dtype_mismatch", False)),
        reason=str(raw.get("reason", "")),
    )


def compare_bitwise_strings(ours: StringArray, ref: StringArray) -> BitwiseComparisonResult:
    """Compare two :class:`StringArray` instances byte-for-byte via ``cisternal-core[numpy]``."""
    if not isinstance(ours, StringArray) or not isinstance(ref, StringArray):
        raise TypeError(
            "compare_bitwise_strings requires StringArray (str.utf8) instances; NumPy <U is forbidden"
        )
    backend: Any = get_comparison_backend()
    return _bitwise_result_from_backend(backend.compare_bitwise(ours, ref))


def compare_bitwise(
    ours: Any,
    ref: Any,
    *,
    allow_all_nonfinite_matching_masks: bool = False,
) -> BitwiseComparisonResult:
    """Compare raw little-endian C-order bytes of ``ours`` and ``ref`` via ``cisternal-core[numpy]``.

    Requires identical dtype and shape; ``+0.0`` and ``-0.0`` are unequal,
    and differing NaN bit payloads are unequal (§3.4).

    When ``allow_all_nonfinite_matching_masks=True`` (used for ``bug_compatible``
    reference defects, §3.14.3), all-nonfinite arrays do not short-circuit to
    ``degenerate=True`` and are compared byte-for-byte normally.
    """
    backend: Any = get_comparison_backend()
    try:
        raw = backend.compare_bitwise(
            ours,
            ref,
            allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
        )
    except ValueError as exc:
        if "NumPy string arrays (<U/|S) are forbidden" in str(exc) and "StringArray" not in str(exc):
            raise ValueError(
                "NumPy string arrays (<U/|S) are forbidden; use StringArray (str.utf8)"
            ) from exc
        raise
    return _bitwise_result_from_backend(raw)


def compare_within_tolerance(
    ours: np.ndarray | StringArray,
    ref: np.ndarray | StringArray,
    *,
    atol: float,
    rtol: float,
    allow_all_nonfinite_matching_masks: bool = False,
) -> ElementwiseComparisonResult:
    """Compare ``abs(a - b) <= atol + rtol * abs(b)`` via ``cisternal-core[numpy]`` (§3.4).

    When ``allow_all_nonfinite_matching_masks=True`` (used for ``bug_compatible``
    reference defects, §3.14.3), matching non-finite masks (including all-NaN) pass
    without short-circuiting to ``degenerate=True``, while mismatched masks still fail.
    """
    backend: Any = get_comparison_backend()
    raw = backend.compare_within_tolerance(
        ours,
        ref,
        atol=atol,
        rtol=rtol,
        allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
    )
    return _elementwise_result_from_backend(raw)


def get_backend_identity() -> dict[str, str]:
    """Return comparison-backend identity metadata from ``cisternal-core[numpy]``."""
    ident = get_comparison_backend().backend_identity()
    return {str(k): str(v) for k, v in ident.items()}


def get_stats_backend_info() -> dict[str, str]:
    """Return active statistical comparison provider metadata (always ``cisternal-core``)."""
    _ = get_comparison_backend()
    return {
        "provider": "cisternal-core",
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

    backend: Any = get_comparison_backend()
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

    backend: Any = get_comparison_backend()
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

    backend: Any = get_comparison_backend()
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
    "ArrayPayload",
    "AssociationComparisonResult",
    "BitwiseComparisonResult",
    "ComparisonBackend",
    "ComparisonProtocolError",
    "DistributionalComparisonResult",
    "ElementwiseComparisonResult",
    "MissingOptionalDependencyError",
    "MissingStatsExtraError",
    "ParityMetricError",
    "compare_association",
    "compare_bitwise",
    "compare_bitwise_strings",
    "compare_cell",
    "compare_ci_within_margin",
    "compare_distributional",
    "compare_kendall",
    "compare_pearson",
    "compare_spearman",
    "compare_tost",
    "compare_within_tolerance",
    "get_backend_identity",
    "get_comparison_backend",
    "get_stats_backend_info",
    "load_sealed_reference_array",
    "load_sealed_reference_arrays",
    "resolve_sealed_reference_sha256",
    "run_backend_comparison",
    "validate_backend_result",
]
