"""Tests for WP49c: statistical parity metrics (association, ci_within_margin, tost) and guards."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.metrics import (
    AssociationComparisonResult,
    DistributionalComparisonResult,
    ParityMetricError,
    compare_association,
    compare_ci_within_margin,
    compare_distributional,
    compare_kendall,
    compare_pearson,
    compare_spearman,
    compare_tost,
    get_stats_backend_info,
    load_sealed_reference_array,
    load_sealed_reference_arrays,
    resolve_sealed_reference_sha256,
)
from bathos.parity.npy_stdlib import StringArray, encode_npz
from bathos.parity.sealed_dump import SealedDumpError, ingest_sealed_dump
from bathos.parity.store import ParityStore

WORKTREE_SRC = str(Path(__file__).resolve().parent.parent / "src")


class TestAssociationMetrics:
    @pytest.mark.parametrize("method", ["pearson", "spearman", "kendall"])
    def test_matches_scipy_and_returns_interval(self, method: str) -> None:
        sp_stats = pytest.importorskip("scipy.stats")
        rng = np.random.default_rng(42)
        x = rng.normal(size=40)
        y = 0.85 * x + 0.25 * rng.normal(size=40)
        res = compare_association(x, y, method=method, alpha=0.05, min_n=3, threshold=0.5)
        assert isinstance(res, AssociationComparisonResult)
        assert res.undefined is False
        assert res.status == "ok"
        assert res.n == 40
        assert res.n_total == 40
        assert res.value is not None
        assert res.ci_low is not None and res.ci_high is not None
        assert -1.0 <= res.ci_low <= res.value <= res.ci_high <= 1.0
        assert res.meets_threshold is (res.ci_low >= 0.5)

        if method == "pearson":
            expected = float(sp_stats.pearsonr(x, y).statistic)
        elif method == "spearman":
            expected = float(sp_stats.spearmanr(x, y).statistic)
        else:
            expected = float(sp_stats.kendalltau(x, y).statistic)
        assert res.value == pytest.approx(expected, abs=1e-12)
        assert res.to_dict()["value"] == res.value
        assert res.to_dict()["status"] == "ok"

    def test_hand_computed_association_without_scipy(self) -> None:
        # Exact linear correlation = 1.0, reverse = -1.0, and known tied Kendall tau-b
        x = np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64)
        y = np.array([2.0, 4.0, 6.0, 8.0, 10.0], dtype=np.float64)
        for fn in (compare_pearson, compare_spearman, compare_kendall):
            r_pos = fn(x, y, threshold=0.9)
            assert r_pos.status == "ok"
            assert r_pos.value == pytest.approx(1.0, abs=1e-12)
            assert r_pos.ci_low == pytest.approx(1.0, abs=1e-12)
            assert r_pos.meets_threshold is True

            r_neg = fn(x, -y)
            assert r_neg.value == pytest.approx(-1.0, abs=1e-12)

        # Tied ranks example: x=[1, 2, 2, 4], y=[1, 2, 3, 4]
        # n0=6, n1=1 (2 tied in x), n2=0 -> denom=sqrt(5*6)=sqrt(30)
        # concordant pairs: (1,1) with 3, (2,2) with (4,4), (2,3) with (4,4) -> C=5, D=0 -> tau=5/sqrt(30)
        xt = np.array([1.0, 2.0, 2.0, 4.0], dtype=np.float64)
        yt = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
        rk = compare_kendall(xt, yt, ci_method="bootstrap", n_bootstrap=200, seed=0)
        assert rk.value == pytest.approx(5.0 / np.sqrt(30.0), abs=1e-12)
        assert rk.ci_low is not None and rk.ci_high is not None
        assert rk.ci_low <= rk.value <= rk.ci_high

    def test_per_metric_convenience_wrappers_and_ties(self) -> None:
        sp_stats = pytest.importorskip("scipy.stats")
        x = np.array([1.0, 2.0, 2.0, 4.0, 5.0, 5.0, 7.0], dtype=np.float64)
        y = np.array([2.0, 1.0, 3.0, 4.0, 5.0, 5.0, 6.0], dtype=np.float64)
        rp = compare_pearson(x, y)
        rs = compare_spearman(x, y)
        rk = compare_kendall(x, y)
        assert rp.value == pytest.approx(float(sp_stats.pearsonr(x, y).statistic), abs=1e-12)
        assert rs.value == pytest.approx(float(sp_stats.spearmanr(x, y).statistic), abs=1e-12)
        assert rk.value == pytest.approx(float(sp_stats.kendalltau(x, y).statistic), abs=1e-12)

    @pytest.mark.parametrize("method", ["pearson", "spearman", "kendall"])
    def test_nc_all_tied_ranks_returns_undefined_never_number(self, method: str) -> None:
        const = np.array([3.14, 3.14, 3.14, 3.14, 3.14], dtype=np.float64)
        other = np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64)
        res = compare_association(const, other, method=method, threshold=0.0)
        assert res.value is None
        assert res.estimate is None
        assert res.statistic is None
        assert res.ci_low is None
        assert res.ci_high is None
        assert res.undefined is True
        assert res.status == "undefined"
        assert res.meets_threshold is False

    def test_nc_fewer_than_min_n_finite_pairs_is_undefined(self) -> None:
        x = np.array([1.0, 2.0, np.nan, 4.0], dtype=np.float64)
        y = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
        res = compare_association(x, y, method="spearman", min_n=4, threshold=0.5)
        assert res.value is None
        assert res.status == "undefined"
        assert res.undefined is True
        assert res.n == 3
        assert res.meets_threshold is False

    def test_nc_association_rejects_bad_thresholds_alpha_and_dtypes(self) -> None:
        x = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
        y = np.array([1.0, 2.0, 3.0, 5.0], dtype=np.float64)
        for bad_thresh in (float("nan"), float("inf"), float("-inf"), 1.5, -1.5, True):
            with pytest.raises(ParityMetricError):
                compare_association(x, y, method="spearman", threshold=bad_thresh)  # type: ignore[arg-type]
        for bad_alpha in (float("nan"), float("inf"), 0.0, 1.0, -0.1, True):
            with pytest.raises(ParityMetricError):
                compare_association(x, y, method="spearman", alpha=bad_alpha)  # type: ignore[arg-type]
        with pytest.raises(ParityMetricError):
            compare_association(x, y, method="spearman", min_n=2)

        # Guard 2: int64, uint64, complex, bool, StringArray refused cleanly
        with pytest.raises(ParityMetricError):
            compare_association(
                np.array([2**53 + 1, 2, 3, 4], dtype=np.int64),
                np.array([2**53, 2, 3, 4], dtype=np.int64),
            )
        with pytest.raises(ParityMetricError):
            compare_association(
                np.array([1, 2, 3, 4], dtype=np.uint64),
                np.array([1, 2, 3, 4], dtype=np.uint64),
            )
        with pytest.raises(ParityMetricError):
            compare_association(
                np.array([1 + 1j, 2 + 2j, 3 + 3j, 4 + 4j], dtype=np.complex128),
                np.array([1 + 0j, 2 + 0j, 3 + 0j, 4 + 0j], dtype=np.complex128),
            )
        with pytest.raises(ParityMetricError):
            compare_association(
                np.array([True, False, True, False]),
                np.array([True, False, True, False]),
            )
        with pytest.raises(ParityMetricError):
            compare_association(
                StringArray.from_sequence(["a", "b", "c", "d"]),
                StringArray.from_sequence(["a", "b", "c", "d"]),
            )


class TestDistributionalMetrics:
    def test_ci_within_margin_symmetric_and_asymmetric(self) -> None:
        rng = np.random.default_rng(7)
        ref = rng.normal(loc=0.0, scale=0.1, size=200)
        ours_close = rng.normal(loc=0.01, scale=0.1, size=200)
        res_in = compare_ci_within_margin(
            ours_close, ref, delta=0.2, alpha=0.05, n_bootstrap=1000, seed=0
        )
        assert isinstance(res_in, DistributionalComparisonResult)
        assert res_in.procedure == "ci_within_margin"
        assert res_in.status == "ok"
        assert res_in.undefined is False
        assert res_in.equivalent is True
        assert res_in.delta_low == pytest.approx(-0.2)
        assert res_in.delta_high == pytest.approx(0.2)
        assert res_in.ci_low is not None and res_in.ci_high is not None
        assert -0.2 < res_in.ci_low <= res_in.mean_diff <= res_in.ci_high < 0.2

        # Asymmetric [delta_low, delta_high]
        res_asym_pass = compare_ci_within_margin(
            ours_close, ref, delta_low=-0.1, delta_high=0.25, alpha=0.05, n_bootstrap=1000, seed=0
        )
        assert res_asym_pass.equivalent is True
        res_asym_fail = compare_ci_within_margin(
            ours_close, ref, delta_low=0.05, delta_high=0.25, alpha=0.05, n_bootstrap=1000, seed=0
        )
        assert res_asym_fail.equivalent is False

        ours_far = rng.normal(loc=1.0, scale=0.1, size=200)
        res_out = compare_ci_within_margin(
            ours_far, ref, delta=0.2, alpha=0.05, n_bootstrap=1000, seed=0
        )
        assert res_out.equivalent is False
        assert res_out.ci_low is not None and res_out.ci_low > 0.2

    @pytest.mark.parametrize(
        "bad_method", ["difference_test", "t_test", "ttest", "welch_t_test", "unknown_proc"]
    )
    def test_nc_rejects_difference_test_as_equivalence_evidence(self, bad_method: str) -> None:
        x = np.array([0.0, 0.1, -0.1, 0.05, -0.05], dtype=np.float64)
        with pytest.raises(ParityMetricError, match="equivalence"):
            compare_distributional(x, x, procedure=bad_method, delta=0.2)
        with pytest.raises(ParityMetricError, match="equivalence"):
            compare_ci_within_margin(x, x, delta=0.2, method=bad_method)
        with pytest.raises(ParityMetricError, match="equivalence"):
            compare_tost(x, x, delta=0.2, method=bad_method)

    def test_tost_matches_scipy_welch_tost(self) -> None:
        sp_stats = pytest.importorskip("scipy.stats")
        rng = np.random.default_rng(99)
        ours = rng.normal(loc=0.02, scale=0.1, size=80)
        ref = rng.normal(loc=0.00, scale=0.12, size=75)
        delta = 0.25
        alpha = 0.05

        res = compare_tost(ours, ref, delta=delta, alpha=alpha)
        assert isinstance(res, DistributionalComparisonResult)
        assert res.procedure == "tost"
        assert res.status == "ok"
        assert res.undefined is False
        assert res.equivalent is True
        assert res.p_value is not None and res.p_value < alpha

        diff = float(np.mean(ours) - np.mean(ref))
        v1 = float(np.var(ours, ddof=1)) / len(ours)
        v2 = float(np.var(ref, ddof=1)) / len(ref)
        se = float(np.sqrt(v1 + v2))
        df = (v1 + v2) ** 2 / ((v1**2) / (len(ours) - 1) + (v2**2) / (len(ref) - 1))
        p1 = float(sp_stats.t.sf((diff + delta) / se, df))
        p2 = float(sp_stats.t.cdf((diff - delta) / se, df))
        assert res.mean_diff == pytest.approx(diff, abs=1e-12)
        assert res.p1 == pytest.approx(p1, abs=1e-12)
        assert res.p2 == pytest.approx(p2, abs=1e-12)
        assert res.p_value == pytest.approx(max(p1, p2), abs=1e-12)

        # Dispatch via compare_distributional
        res2 = compare_distributional(ours, ref, procedure="tost", delta=delta, alpha=alpha)
        assert res2 == res

    def test_nc_tost_underpowered_non_rejecting_diff_is_not_equivalent(self) -> None:
        pytest.importorskip("scipy.stats")
        # Mean diff is 0.0 (standard t-test p=1.0!), but huge variance relative to small delta -> TOST does NOT certify equivalence!
        ours = np.array([-1.0, 1.0, -1.0, 1.0, 0.0], dtype=np.float64)
        ref = np.array([-1.0, 1.0, -1.0, 1.0, 0.0], dtype=np.float64)
        res = compare_tost(ours, ref, delta=0.1, alpha=0.05)
        assert res.status == "ok"
        assert res.equivalent is False
        assert res.p_value is not None and res.p_value > 0.05

    def test_nc_tost_missing_scipy_names_bathos_stats_extra_in_subprocess(self) -> None:
        script = (
            "import sys\n"
            "import numpy as np\n"
            "sys.modules['scipy'] = None\n"
            "sys.modules['scipy.stats'] = None\n"
            "from bathos.parity.metrics import MissingStatsExtraError, compare_tost\n"
            "x = np.array([0.0, 0.1, -0.1, 0.05], dtype=np.float64)\n"
            "try:\n"
            "    compare_tost(x, x, delta=0.2)\n"
            "except MissingStatsExtraError as exc:\n"
            "    msg = str(exc)\n"
            "    assert 'bathos[stats]' in msg, msg\n"
            "    assert isinstance(exc, ImportError)\n"
            "    print('OK:' + msg)\n"
            "else:\n"
            "    raise AssertionError('Expected MissingStatsExtraError')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = WORKTREE_SRC + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "bathos[stats]" in proc.stdout

    def test_nc_distributional_guards_nan_inf_and_dtypes(self) -> None:
        x = np.array([1.0, 2.0, 3.0], dtype=np.float64)
        for bad_delta in (float("nan"), float("inf"), float("-inf"), 0.0, -0.5, True):
            with pytest.raises(ParityMetricError):
                compare_ci_within_margin(x, x, delta=bad_delta)  # type: ignore[arg-type]
            with pytest.raises(ParityMetricError):
                compare_tost(x, x, delta=bad_delta)  # type: ignore[arg-type]
        with pytest.raises(ParityMetricError):
            compare_ci_within_margin(x, x, delta_low=0.5, delta_high=0.5)
        with pytest.raises(ParityMetricError):
            compare_ci_within_margin(x, x, delta_low=float("nan"), delta_high=0.5)

        for bad_a, bad_b in (
            (np.array([1, 2, 3], dtype=np.int64), np.array([1, 2, 3], dtype=np.int64)),
            (np.array([1, 2, 3], dtype=np.uint64), np.array([1, 2, 3], dtype=np.uint64)),
            (
                np.array([1 + 1j, 2 + 2j, 3 + 3j], dtype=np.complex128),
                np.array([1 + 0j, 2 + 0j, 3 + 0j], dtype=np.complex128),
            ),
        ):
            with pytest.raises(ParityMetricError):
                compare_ci_within_margin(bad_a, bad_b, delta=1.0)
            with pytest.raises(ParityMetricError):
                compare_tost(bad_a, bad_b, delta=1.0)


class TestDelegationFallbackAndSealedReferenceGuard:
    def test_delegation_when_cisternal_core_is_importable(self) -> None:
        try:
            import cisternal_core.compare  # noqa: F401
        except ImportError:
            pytest.skip("cisternal_core not on PYTHONPATH")
        info = get_stats_backend_info()
        assert info["provider"] == "cisternal-core"

    def test_offline_fallback_without_cisternal_core_in_subprocess(self) -> None:
        script = (
            "import sys\n"
            "import numpy as np\n"
            "sys.modules['cisternal_core'] = None\n"
            "sys.modules['cisternal_core.compare'] = None\n"
            "from bathos.parity.metrics import (\n"
            "    compare_association, compare_ci_within_margin, compare_tost, get_stats_backend_info\n"
            ")\n"
            "assert get_stats_backend_info()['provider'] == 'bathos-fallback'\n"
            "rng = np.random.default_rng(11)\n"
            "x = rng.normal(loc=0.0, scale=0.1, size=200)\n"
            "y = 0.9 * x + 0.05 * rng.normal(size=200)\n"
            "ra = compare_association(x, y, method='spearman')\n"
            "assert ra.status == 'ok' and ra.value > 0.8\n"
            "rt = compare_association(np.ones(5), np.arange(5, dtype=float), method='kendall')\n"
            "assert rt.value is None and rt.status == 'undefined'\n"
            "rc = compare_ci_within_margin(x, x + 0.001, delta=0.2, n_bootstrap=500, seed=0)\n"
            "assert rc.equivalent is True\n"
            "try:\n"
            "    import scipy.stats\n"
            "    has_scipy = True\n"
            "except ImportError:\n"
            "    has_scipy = False\n"
            "if has_scipy:\n"
            "    rtost = compare_tost(x, x + 0.001, delta=0.1)\n"
            "    assert rtost.equivalent is True\n"
            "print('FALLBACK_OK')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = WORKTREE_SRC
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "FALLBACK_OK" in proc.stdout

    def test_sealed_reference_guard_overrides_manifest_and_refuses_mismatch(
        self, tmp_path: Path
    ) -> None:
        store = ParityStore(tmp_path / "store")
        real_arr = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        real_npz = encode_npz({"scores": real_arr})
        real_sha = hashlib.sha256(real_npz).hexdigest()
        real_path = tmp_path / "real.npz"
        real_path.write_bytes(real_npz)
        ingest_sealed_dump(real_path, expected_sha256=real_sha, store=store, stem="real")

        fake_arr = np.array([99.0, 99.0, 99.0, 99.0], dtype=np.float32)
        fake_npz = encode_npz({"scores": fake_arr})
        fake_sha = hashlib.sha256(fake_npz).hexdigest()
        fake_path = tmp_path / "fake.npz"
        fake_path.write_bytes(fake_npz)
        ingest_sealed_dump(fake_path, expected_sha256=fake_sha, store=store, stem="fake")

        # Valid matching call + ignores unsealed reference_bundle_sha256
        resolved = resolve_sealed_reference_sha256(
            real_sha, manifest={"reference_dump_sha256": real_sha.upper(), "reference_bundle_sha256": fake_sha}
        )
        assert resolved == real_sha
        loaded = load_sealed_reference_arrays(
            store,
            recorded_dump_sha256=real_sha,
            manifest={"reference_bundle_sha256": fake_sha},
        )
        np.testing.assert_array_equal(loaded["scores"], real_arr)
        np.testing.assert_array_equal(
            load_sealed_reference_array(store, "scores", recorded_dump_sha256=real_sha),
            real_arr,
        )

        # NC: Mismatched self-reported manifest hash is refused even if that hash exists in store
        with pytest.raises(SealedDumpError, match="mismatch"):
            load_sealed_reference_arrays(
                store,
                recorded_dump_sha256=real_sha,
                manifest_dump_sha256=fake_sha,
            )
        with pytest.raises(SealedDumpError, match="mismatch"):
            load_sealed_reference_arrays(
                store,
                recorded_dump_sha256=real_sha,
                manifest={"reference_dump_sha256": fake_sha},
            )
        with pytest.raises(SealedDumpError):
            resolve_sealed_reference_sha256("not-a-sha")

    def test_new_exceptions_registered_in_errors_py(self) -> None:
        assert EXCEPTION_TO_CODE["ParityMetricError"] is BathosErrorCode.INVALID_PARAM
        assert EXCEPTION_TO_CODE["MissingStatsExtraError"] is BathosErrorCode.INTERNAL
