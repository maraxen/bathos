"""Offline NumPy/SciPy statistical comparison fallback when ``cisternal_core`` is absent.

``bathos.parity.metrics`` delegates to ``cisternal_core.compare`` whenever
``cisternal_core`` is importable, and uses this internal fallback only when
``cisternal_core`` is unavailable (e.g., before PyPI release).
"""

from __future__ import annotations

import importlib
import math
from typing import Any

import numpy as np

from bathos.parity.npy_stdlib import StringArray

_ASSOCIATION_ALIASES = {
    "pearson": "pearson",
    "pearson_r": "pearson",
    "pearsonr": "pearson",
    "spearman": "spearman",
    "spearman_rho": "spearman",
    "spearmanr": "spearman",
    "kendall": "kendall",
    "kendall_tau": "kendall",
    "kendalltau": "kendall",
}


def _norm_ppf(p: float) -> float:
    if not (0.0 < p < 1.0):
        raise ValueError(f"Probability p must lie strictly in (0, 1), got {p!r}")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= phigh:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    sqrt2 = math.sqrt(2.0)
    inv_sqrt2pi = 1.0 / math.sqrt(2.0 * math.pi)
    for _ in range(2):
        err = 0.5 * math.erfc(-x / sqrt2) - p
        pdf = inv_sqrt2pi * math.exp(-0.5 * x * x)
        if pdf > 0.0:
            x -= err / pdf
    return x


def _reject_stats_dtype(obj: Any, side: str, op: str) -> np.ndarray:
    if isinstance(obj, StringArray):
        raise ValueError(f"{op} is forbidden for str.utf8 ({side})")
    arr = np.asarray(obj)
    if arr.dtype.kind == "b":
        raise ValueError(f"{op} is forbidden for bool (|b1) ({side})")
    if arr.dtype in (np.int64, np.uint64):
        raise ValueError(
            f"{op} refuses {arr.dtype.str} ({side}) to prevent silent float64 precision loss"
        )
    if np.iscomplexobj(arr):
        raise ValueError(
            f"{op} refuses complex dtype {arr.dtype.str} ({side}) to prevent silent imaginary-part loss"
        )
    if arr.dtype.kind in ("U", "S", "T", "O"):
        raise ValueError(f"{op} is forbidden for dtype {arr.dtype.str!r} ({side})")
    return arr


def _average_ranks(arr: np.ndarray) -> np.ndarray:
    n = arr.size
    sorter = np.argsort(arr, kind="mergesort")
    sorted_vals = arr[sorter]
    diff = np.empty(n, dtype=bool)
    diff[0] = True
    diff[1:] = sorted_vals[1:] != sorted_vals[:-1]
    group_starts = np.flatnonzero(diff)
    group_ends = np.empty_like(group_starts)
    group_ends[:-1] = group_starts[1:]
    group_ends[-1] = n
    avg_ranks_per_group = 0.5 * (group_starts + 1 + group_ends)
    group_ids = np.cumsum(diff) - 1
    ranks_sorted = avg_ranks_per_group[group_ids]
    ranks = np.empty(n, dtype=np.float64)
    ranks[sorter] = ranks_sorted
    return ranks


def _pearson_scalar(x: np.ndarray, y: np.ndarray) -> float:
    xm = x - np.mean(x)
    ym = y - np.mean(y)
    denom = math.sqrt(float(np.dot(xm, xm)) * float(np.dot(ym, ym)))
    if denom == 0.0:
        raise ValueError("zero variance in Pearson computation")
    return max(-1.0, min(1.0, float(np.dot(xm, ym)) / denom))


def _fisher_z_ci(r: float, n: int, alpha: float) -> tuple[float, float]:
    if abs(r) >= 1.0:
        return (r, r)
    if n <= 3:
        return (-1.0, 1.0)
    z = math.atanh(r)
    se = 1.0 / math.sqrt(float(n - 3))
    z_crit = _norm_ppf(1.0 - 0.5 * alpha)
    return (math.tanh(z - z_crit * se), math.tanh(z + z_crit * se))


class _FenwickTree:
    def __init__(self, size: int) -> None:
        self._size = size
        self._tree = [0] * (size + 1)

    def add(self, idx: int, delta: int = 1) -> None:
        while idx <= self._size:
            self._tree[idx] += delta
            idx += idx & -idx

    def query(self, idx: int) -> int:
        total = 0
        while idx > 0:
            total += self._tree[idx]
            idx -= idx & -idx
        return total


def _kendall_tau_b(x: np.ndarray, y: np.ndarray) -> tuple[float, int, int, int]:
    n = int(x.size)
    n0 = n * (n - 1) // 2
    _, x_counts = np.unique(x, return_counts=True)
    _, y_counts = np.unique(y, return_counts=True)
    n1 = int(np.sum(x_counts * (x_counts - 1) // 2))
    n2 = int(np.sum(y_counts * (y_counts - 1) // 2))
    denom = math.sqrt(float(n0 - n1) * float(n0 - n2))
    if denom == 0.0:
        raise ValueError("zero variance in Kendall tau-b")

    order = np.lexsort((y, x))
    xs = x[order]
    ys = y[order]
    _, y_inv = np.unique(ys, return_inverse=True)
    y_ranks = (y_inv + 1).tolist()
    bit = _FenwickTree(int(y_inv.max()) + 1)

    concordant = 0
    discordant = 0
    total_inserted = 0
    i = 0
    xs_list = xs.tolist()
    while i < n:
        j = i + 1
        xi = xs_list[i]
        while j < n and xs_list[j] == xi:
            j += 1
        for k in range(i, j):
            rk = y_ranks[k]
            concordant += bit.query(rk - 1)
            discordant += total_inserted - bit.query(rk)
        for k in range(i, j):
            bit.add(y_ranks[k], 1)
            total_inserted += 1
        i = j

    tau = float(concordant - discordant) / denom
    return max(-1.0, min(1.0, tau)), n0, n1, n2


def _kendall_asymptotic_ci(
    x: np.ndarray, y: np.ndarray, tau: float, n0: int, n1: int, n2: int, alpha: float
) -> tuple[float, float]:
    n = int(x.size)
    if abs(tau) >= 1.0 or n <= 3:
        return (tau, tau) if abs(tau) >= 1.0 else (-1.0, 1.0)
    scores = np.zeros(n, dtype=np.float64)
    chunk = 512
    for start in range(0, n, chunk):
        end = min(start + chunk, n)
        dx = x[start:end, None] - x[None, :]
        dy = y[start:end, None] - y[None, :]
        scores[start:end] = np.sum(np.sign(dx) * np.sign(dy), axis=1)
    s_mean = float(np.mean(scores))
    s_var = float(np.sum((scores - s_mean) ** 2))
    scale = math.sqrt((1.0 - n1 / float(n0)) * (1.0 - n2 / float(n0)))
    var_tau = (4.0 * s_var) / (float(n) * float(n - 1) ** 3 * (scale**2))
    se = math.sqrt(max(0.0, var_tau))
    z_crit = _norm_ppf(1.0 - 0.5 * alpha)
    return max(-1.0, min(tau, tau - z_crit * se)), min(1.0, max(tau, tau + z_crit * se))


def _bootstrap_assoc_ci(
    a_u: np.ndarray,
    b_u: np.ndarray,
    method: str,
    alpha: float,
    n_bootstrap: int,
    seed: int,
) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    n = int(a_u.size)
    vals: list[float] = []
    for _ in range(n_bootstrap):
        idx = rng.integers(0, n, size=n)
        ax = a_u[idx]
        bx = b_u[idx]
        if np.unique(ax).size <= 1 or np.unique(bx).size <= 1:
            continue
        if method == "pearson":
            vals.append(_pearson_scalar(ax, bx))
        elif method == "spearman":
            vals.append(_pearson_scalar(_average_ranks(ax), _average_ranks(bx)))
        else:
            tau, _, _, _ = _kendall_tau_b(ax, bx)
            vals.append(tau)
    if not vals:
        return (-1.0, 1.0)
    arr = np.asarray(vals, dtype=np.float64)
    return (
        float(np.quantile(arr, 0.5 * alpha)),
        float(np.quantile(arr, 1.0 - 0.5 * alpha)),
    )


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
) -> dict[str, Any]:
    norm_method = _ASSOCIATION_ALIASES.get(str(method).strip().lower())
    if norm_method is None:
        raise ValueError(
            f"Unsupported association method {method!r}; expected pearson, spearman, or kendall"
        )
    if isinstance(alpha, bool) or not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 1.0):
        raise ValueError(f"alpha must lie strictly in (0, 1), got {alpha!r}")
    alpha_f = float(alpha)
    if isinstance(min_n, bool) or not isinstance(min_n, int) or min_n < 3:
        raise ValueError(f"min_n must be an integer >= 3, got {min_n!r}")
    if (
        threshold is not None
        and (isinstance(threshold, bool) or not math.isfinite(float(threshold)) or not (-1.0 <= float(threshold) <= 1.0))
    ):
        raise ValueError(f"threshold must be finite in [-1, 1], got {threshold!r}")
    if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
        raise ValueError(f"n_bootstrap must be an integer >= 100, got {n_bootstrap!r}")

    a = _reject_stats_dtype(ours, "ours", "association")
    b = _reject_stats_dtype(ref, "ref", "association")
    if a.shape != b.shape:
        return {
            "method": norm_method,
            "statistic": None,
            "ci_low": None,
            "ci_high": None,
            "ci_method": ci_method or ("asymptotic" if norm_method == "kendall" else "fisher_z"),
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n": 0,
            "n_total": int(max(a.size, b.size)),
            "undefined": True,
            "status": "undefined",
            "reason": f"shape mismatch: ours={a.shape} vs ref={b.shape}",
        }

    a_flat = a.astype(np.float64).ravel()
    b_flat = b.astype(np.float64).ravel()
    usable = np.isfinite(a_flat) & np.isfinite(b_flat)
    a_u = a_flat[usable]
    b_u = b_flat[usable]
    n = int(a_u.size)

    if n < min_n:
        return {
            "method": norm_method,
            "statistic": None,
            "ci_low": None,
            "ci_high": None,
            "ci_method": ci_method or ("asymptotic" if norm_method == "kendall" else "fisher_z"),
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n": n,
            "n_total": int(a_flat.size),
            "undefined": True,
            "status": "undefined",
            "reason": f"statistic_undefined: usable pairs n={n} < min_n={min_n}",
        }
    if np.unique(a_u).size <= 1 or np.unique(b_u).size <= 1:
        return {
            "method": norm_method,
            "statistic": None,
            "ci_low": None,
            "ci_high": None,
            "ci_method": ci_method or ("asymptotic" if norm_method == "kendall" else "fisher_z"),
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n": n,
            "n_total": int(a_flat.size),
            "undefined": True,
            "status": "undefined",
            "reason": "statistic_undefined: all-tied or zero-variance input",
        }

    if norm_method == "pearson":
        stat_val = _pearson_scalar(a_u, b_u)
        resolved_ci = ci_method or "fisher_z"
        if resolved_ci == "fisher_z":
            ci_low, ci_high = _fisher_z_ci(stat_val, n, alpha_f)
        elif resolved_ci == "bootstrap":
            ci_low, ci_high = _bootstrap_assoc_ci(a_u, b_u, norm_method, alpha_f, n_bootstrap, seed)
        else:
            raise ValueError(f"Unsupported ci_method {ci_method!r}")
    elif norm_method == "spearman":
        stat_val = _pearson_scalar(_average_ranks(a_u), _average_ranks(b_u))
        resolved_ci = ci_method or "fisher_z"
        if resolved_ci == "fisher_z":
            ci_low, ci_high = _fisher_z_ci(stat_val, n, alpha_f)
        elif resolved_ci == "bootstrap":
            ci_low, ci_high = _bootstrap_assoc_ci(a_u, b_u, norm_method, alpha_f, n_bootstrap, seed)
        else:
            raise ValueError(f"Unsupported ci_method {ci_method!r}")
    else:
        stat_val, n0, n1, n2 = _kendall_tau_b(a_u, b_u)
        resolved_ci = ci_method or "asymptotic"
        if resolved_ci == "asymptotic":
            ci_low, ci_high = _kendall_asymptotic_ci(a_u, b_u, stat_val, n0, n1, n2, alpha_f)
        elif resolved_ci == "bootstrap":
            ci_low, ci_high = _bootstrap_assoc_ci(a_u, b_u, norm_method, alpha_f, n_bootstrap, seed)
        else:
            raise ValueError(f"Unsupported ci_method {ci_method!r}")

    return {
        "method": norm_method,
        "statistic": float(stat_val),
        "ci_low": float(ci_low),
        "ci_high": float(ci_high),
        "ci_method": resolved_ci,
        "alpha": alpha_f,
        "ci_level": 1.0 - alpha_f,
        "n": n,
        "n_total": int(a_flat.size),
        "undefined": False,
        "status": "ok",
        "reason": "",
    }


def compare_ci_within_margin(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> dict[str, Any]:
    if isinstance(delta, bool) or not math.isfinite(float(delta)) or float(delta) <= 0.0:
        raise ValueError(f"delta must be finite and strictly positive, got {delta!r}")
    delta_f = float(delta)
    if isinstance(alpha, bool) or not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 1.0):
        raise ValueError(f"alpha must lie strictly in (0, 1), got {alpha!r}")
    alpha_f = float(alpha)
    if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
        raise ValueError(f"n_bootstrap must be an integer >= 100, got {n_bootstrap!r}")

    a = _reject_stats_dtype(ours, "ours", "ci_within_margin")
    b = _reject_stats_dtype(ref, "ref", "ci_within_margin")
    a_f = a.astype(np.float64).ravel()
    b_f = b.astype(np.float64).ravel()
    if a_f.size == 0 or b_f.size == 0:
        return {
            "procedure": "ci_within_margin",
            "mean_diff": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n_ours": int(a_f.size),
            "n_ref": int(b_f.size),
            "n_bootstrap": n_bootstrap,
            "undefined": True,
            "status": "undefined",
            "reason": "empty sample in ci_within_margin",
        }
    if not (bool(np.all(np.isfinite(a_f))) and bool(np.all(np.isfinite(b_f)))):
        return {
            "procedure": "ci_within_margin",
            "mean_diff": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n_ours": int(a_f.size),
            "n_ref": int(b_f.size),
            "n_bootstrap": n_bootstrap,
            "undefined": True,
            "status": "undefined",
            "reason": "non-finite values in distributional sample",
        }

    rng = np.random.default_rng(seed)
    n_a = int(a_f.size)
    n_b = int(b_f.size)
    boot_diffs = np.empty(n_bootstrap, dtype=np.float64)
    chunk = 500
    for start in range(0, n_bootstrap, chunk):
        k = min(chunk, n_bootstrap - start)
        idx_a = rng.integers(0, n_a, size=(k, n_a))
        idx_b = rng.integers(0, n_b, size=(k, n_b))
        boot_diffs[start : start + k] = np.mean(a_f[idx_a], axis=1) - np.mean(b_f[idx_b], axis=1)

    return {
        "procedure": "ci_within_margin",
        "mean_diff": float(np.mean(a_f) - np.mean(b_f)),
        "ci_low": float(np.quantile(boot_diffs, 0.5 * alpha_f)),
        "ci_high": float(np.quantile(boot_diffs, 1.0 - 0.5 * alpha_f)),
        "delta": delta_f,
        "alpha": alpha_f,
        "ci_level": 1.0 - alpha_f,
        "n_ours": n_a,
        "n_ref": n_b,
        "n_bootstrap": n_bootstrap,
        "undefined": False,
        "status": "ok",
        "reason": "",
    }


def compare_tost(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
) -> dict[str, Any]:
    scipy_stats = importlib.import_module("scipy.stats")

    if isinstance(delta, bool) or not math.isfinite(float(delta)) or float(delta) <= 0.0:
        raise ValueError(f"delta must be finite and strictly positive, got {delta!r}")
    delta_f = float(delta)
    if isinstance(alpha, bool) or not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 0.5):
        raise ValueError(f"alpha must lie strictly in (0, 0.5), got {alpha!r}")
    alpha_f = float(alpha)

    a = _reject_stats_dtype(ours, "ours", "tost")
    b = _reject_stats_dtype(ref, "ref", "tost")
    a_f = a.astype(np.float64).ravel()
    b_f = b.astype(np.float64).ravel()
    n_a = int(a_f.size)
    n_b = int(b_f.size)

    if n_a < 2 or n_b < 2:
        return {
            "procedure": "tost",
            "mean_diff": None,
            "se": None,
            "df": None,
            "t1": None,
            "t2": None,
            "p1": None,
            "p2": None,
            "p_value": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - 2.0 * alpha_f,
            "n_ours": n_a,
            "n_ref": n_b,
            "undefined": True,
            "status": "undefined",
            "reason": f"TOST requires at least 2 observations per side (got {n_a}, {n_b})",
        }

    if not (bool(np.all(np.isfinite(a_f))) and bool(np.all(np.isfinite(b_f)))):
        return {
            "procedure": "tost",
            "mean_diff": None,
            "se": None,
            "df": None,
            "t1": None,
            "t2": None,
            "p1": None,
            "p2": None,
            "p_value": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - 2.0 * alpha_f,
            "n_ours": n_a,
            "n_ref": n_b,
            "undefined": True,
            "status": "undefined",
            "reason": "non-finite values in distributional sample",
        }

    diff = float(np.mean(a_f) - np.mean(b_f))
    v1 = float(np.var(a_f, ddof=1)) / float(n_a)
    v2 = float(np.var(b_f, ddof=1)) / float(n_b)
    se = math.sqrt(v1 + v2)
    if se == 0.0:
        df = float(n_a + n_b - 2)
        t1 = math.inf if diff > -delta_f else (-math.inf if diff < -delta_f else 0.0)
        t2 = -math.inf if diff < delta_f else (math.inf if diff > delta_f else 0.0)
        p1 = 0.0 if diff > -delta_f else (1.0 if diff < -delta_f else 0.5)
        p2 = 0.0 if diff < delta_f else (1.0 if diff > delta_f else 0.5)
        p_val = max(p1, p2)
        ci_low = diff
        ci_high = diff
    else:
        denom_df = (v1 * v1) / float(n_a - 1) + (v2 * v2) / float(n_b - 1)
        df = ((v1 + v2) ** 2) / denom_df
        t1 = (diff + delta_f) / se
        t2 = (diff - delta_f) / se
        p1 = float(scipy_stats.t.sf(t1, df))
        p2 = float(scipy_stats.t.cdf(t2, df))
        p_val = max(p1, p2)
        t_crit = float(scipy_stats.t.ppf(1.0 - alpha_f, df))
        ci_low = diff - t_crit * se
        ci_high = diff + t_crit * se

    return {
        "procedure": "tost",
        "mean_diff": diff,
        "se": se,
        "df": df,
        "t1": t1,
        "t2": t2,
        "p1": p1,
        "p2": p2,
        "p_value": p_val,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "delta": delta_f,
        "alpha": alpha_f,
        "ci_level": 1.0 - 2.0 * alpha_f,
        "n_ours": n_a,
        "n_ref": n_b,
        "undefined": False,
        "status": "ok",
        "reason": "",
    }
