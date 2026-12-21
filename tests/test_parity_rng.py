"""Tests for WP09a: draw sites, C-RNG0 per side, generator interception, discovered-gen diff, and uncovered paths."""

from __future__ import annotations

import contextlib
import random
import subprocess
import sys
import types
from typing import Any

import numpy as np
import pytest
from numpy.random import default_rng as imported_default_rng

from bathos.parity.compared_call import compared_call
from bathos.parity.rng import (
    DrawSiteTracker,
    RngCheckError,
    monitor_rng_call,
    parse_rng_declaration,
    resolve_rng_for_use,
)

# Module-level pre-built generator (used for discovered-generator NC)
_PREBUILT_MODULE_NP_RNG = np.random.default_rng(1234)
_PREBUILT_MODULE_PY_RNG = random.Random(5678)


def _torch_installed() -> bool:
    try:
        import torch  # noqa: F401

        return True
    except ImportError:
        return False


def _torch_cuda_available() -> bool:
    if not _torch_installed():
        return False
    import torch

    return bool(torch.cuda.is_available())


class TestImportIsolation:
    def test_importing_rng_module_does_not_import_torch_or_jax(self) -> None:
        code = (
            "import sys, bathos.parity.rng as r\n"
            "print(sorted(k for k in ('torch', 'jax') if k in sys.modules))\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        assert out.stdout.strip() == "[]", out.stdout


class TestDrawSiteSchemaAndReferenceCRng0:
    def test_parse_and_resolve_rng_declaration_per_use(self) -> None:
        decl = {
            "rng": {
                "strategy": "deterministic",
                "uses": {
                    "sample": {
                        "strategy": "injected_stream",
                        "stream_bundle_sha256": "a" * 64,
                        "draw_sites": [
                            {
                                "id": "dropout_0",
                                "distribution": "bernoulli",
                                "shape": [2, 4],
                                "dtype": "float32",
                            }
                        ],
                        "scheme_mapping": [
                            {
                                "reference_site": "ref_drop",
                                "our_site": "dropout_0",
                                "transform": "identity",
                            }
                        ],
                    }
                },
            }
        }
        parsed = parse_rng_declaration(decl)
        assert parsed.default.strategy == "deterministic"
        sample_cfg = resolve_rng_for_use(decl, "sample")
        assert sample_cfg.strategy == "injected_stream"
        assert len(sample_cfg.draw_sites) == 1
        assert sample_cfg.draw_sites[0].id == "dropout_0"
        assert sample_cfg.draw_sites[0].shape == (2, 4)

        other_cfg = resolve_rng_for_use(decl, "eval_det")
        assert other_cfg.strategy == "deterministic"

    def test_reference_recording_c_rng0_recorded_equals_consumed(self) -> None:
        sites = [
            {"id": "noise_0", "distribution": "normal", "shape": [4], "dtype": "float32"},
            {"id": "drop_0", "distribution": "bernoulli", "shape": [4], "dtype": "bool"},
        ]
        tracker = DrawSiteTracker(sites)
        tracker.record_draw("noise_0", shape=(4,), dtype="float32")
        tracker.record_draw("drop_0", shape=(4,), dtype="bool")
        tracker.consume_draw("noise_0", shape=(4,), dtype="float32")
        tracker.consume_draw("drop_0", shape=(4,), dtype="bool")
        res = tracker.verify_reference_recording()
        assert res.passed is True
        assert res.violations == ()

        # NC: recorded != consumed (STREAM_UNUSED / STREAM_EXHAUSTED / undeclared site)
        tracker_unused = DrawSiteTracker(sites)
        tracker_unused.record_draw("noise_0")
        tracker_unused.record_draw("drop_0")
        tracker_unused.consume_draw("noise_0")
        res_unused = tracker_unused.verify_reference_recording()
        assert res_unused.passed is False
        assert any(
            v.code == "STREAM_UNUSED" and v.site_id == "drop_0" for v in res_unused.violations
        )

        tracker_exhausted = DrawSiteTracker(sites)
        tracker_exhausted.record_draw("noise_0")
        tracker_exhausted.consume_draw("noise_0")
        tracker_exhausted.consume_draw("noise_0")
        res_exh = tracker_exhausted.verify_reference_recording()
        assert res_exh.passed is False
        assert any(
            v.code == "STREAM_EXHAUSTED" and v.site_id == "noise_0" for v in res_exh.violations
        )

        with pytest.raises(RngCheckError, match="undeclared"):
            tracker.record_draw("undeclared_site")


class TestDeterministicCRng0AndInterception:
    def test_clean_deterministic_call_passes_and_emits_uncovered_paths(self) -> None:
        def pure_fn(x: np.ndarray) -> np.ndarray:
            return x * 2.0 + 1.0

        arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        out, report = monitor_rng_call(pure_fn, arr, strategy="deterministic")
        assert np.array_equal(out, arr * 2.0 + 1.0)
        assert report.passed is True
        assert report.violations == ()
        assert report.c_rng0_passed is True
        uncovered_names = {entry["path"] for entry in report.uncovered_paths}
        assert {"os.urandom", "secrets", "foreign_runtimes"} <= uncovered_names

    def test_nc_global_python_random_and_numpy_legacy_detected(self) -> None:
        def uses_py_random() -> float:
            return random.random()

        _, r_py = monitor_rng_call(uses_py_random, strategy="deterministic")
        assert r_py.passed is False
        assert r_py.c_rng0_passed is False
        assert any("python_random" in v.code for v in r_py.violations)

        def uses_np_global() -> np.ndarray:
            return np.random.rand(3)

        _, r_np = monitor_rng_call(uses_np_global, strategy="deterministic")
        assert r_np.passed is False
        assert r_np.c_rng0_passed is False
        assert any("numpy_legacy" in v.code for v in r_np.violations)

    def test_nc_default_rng_built_inside_call_caught_by_interception(self) -> None:
        def builds_via_attr() -> float:
            rng = np.random.default_rng(0)
            return float(rng.random())

        _, r1 = monitor_rng_call(builds_via_attr, strategy="deterministic")
        assert r1.passed is False
        assert any("default_rng" in v.detail or "default_rng" in v.code for v in r1.violations)

        # Also catch `from numpy.random import default_rng` bound in fn.__globals__
        def builds_via_imported() -> float:
            rng = imported_default_rng(0)
            return float(rng.random())

        _, r2 = monitor_rng_call(builds_via_imported, strategy="deterministic")
        assert r2.passed is False
        assert any("default_rng" in v.detail or "default_rng" in v.code for v in r2.violations)

    def test_nc_numpy_generator_class_built_inside_call_caught(self) -> None:
        def builds_generator() -> float:
            rng = np.random.Generator(np.random.PCG64(0))
            assert isinstance(rng, np.random.Generator)
            return float(rng.random())

        _, r = monitor_rng_call(builds_generator, strategy="deterministic")
        assert r.passed is False
        assert any("Generator" in v.detail or "Generator" in v.code for v in r.violations)

    def test_nc_random_Random_constructed_inside_call_caught(self) -> None:
        def builds_py_rng() -> float:
            rng = random.Random(0)
            assert isinstance(rng, random.Random)
            return rng.random()

        _, r = monitor_rng_call(builds_py_rng, strategy="deterministic")
        assert r.passed is False
        assert any("Random" in v.detail or "Random" in v.code for v in r.violations)

    def test_nc_prebuilt_module_level_generator_drawn_inside_call_caught_by_state_diff(
        self,
    ) -> None:
        def draws_from_module_np_rng() -> float:
            return float(_PREBUILT_MODULE_NP_RNG.random())

        _, r_np = monitor_rng_call(draws_from_module_np_rng, strategy="deterministic")
        assert r_np.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r_np.violations)

        def draws_from_module_py_rng() -> float:
            return _PREBUILT_MODULE_PY_RNG.random()

        _, r_py = monitor_rng_call(draws_from_module_py_rng, strategy="deterministic")
        assert r_py.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r_py.violations)

    def test_nc_closure_captured_generator_drawn_inside_call_caught_by_state_diff(self) -> None:
        closed_rng = np.random.default_rng(99)

        def draws_from_closure() -> float:
            return float(closed_rng.random())

        _, r = monitor_rng_call(draws_from_closure, strategy="deterministic")
        assert r.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r.violations)

    def test_nc_large_module_loader_does_not_starve_generator_discovery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _HugeLoader:
            def __init__(self) -> None:
                self.modules = {f"mod_{i}": {"nested": [i, i + 1]} for i in range(2000)}

        monkeypatch.setattr(sys.modules[__name__], "__loader__", _HugeLoader(), raising=False)
        closed_rng = np.random.default_rng(314)

        def draws_from_module_rng() -> float:
            return float(_PREBUILT_MODULE_NP_RNG.random())

        _, r_mod = monitor_rng_call(draws_from_module_rng, strategy="deterministic")
        assert r_mod.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r_mod.violations)

        def draws_from_closure_rng() -> float:
            return float(closed_rng.random())

        _, r_clos = monitor_rng_call(draws_from_closure_rng, strategy="deterministic")
        assert r_clos.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r_clos.violations)


class TestTorchRngInterceptionWithStubAndRealTorch:
    def test_torch_stub_global_generator_fork_rng_and_discovered_generator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FakeTensor:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def cpu(self) -> FakeTensor:
                return self

            def tolist(self) -> list[int]:
                return list(self._data)

        class FakeGenerator:
            def __init__(self, device: str = "cpu") -> None:
                self.device = device
                self._counter = 0

            def get_state(self) -> FakeTensor:
                return FakeTensor(self._counter.to_bytes(4, "little"))

            def draw(self) -> int:
                self._counter += 1
                return self._counter

        stub = types.ModuleType("torch")
        stub._cpu_state = 0
        stub._cuda_state = 0
        stub.Generator = FakeGenerator
        stub.get_rng_state = lambda: FakeTensor(stub._cpu_state.to_bytes(4, "little"))

        @contextlib.contextmanager
        def fake_fork_rng(*_args: Any, **_kwargs: Any):
            yield

        stub.random = types.SimpleNamespace(fork_rng=fake_fork_rng)
        stub.cuda = types.SimpleNamespace(
            is_available=lambda: True,
            is_initialized=lambda: True,
            get_rng_state_all=lambda: [FakeTensor(stub._cuda_state.to_bytes(4, "little"))],
        )
        monkeypatch.setitem(sys.modules, "torch", stub)

        # 1. Clean call passes
        _, clean = monitor_rng_call(lambda x: x + 1, 1, strategy="deterministic")
        assert clean.passed is True

        # 2. Global CPU torch state change caught
        def global_cpu_draw() -> None:
            stub._cpu_state += 1

        _, r_cpu = monitor_rng_call(global_cpu_draw, strategy="deterministic")
        assert r_cpu.passed is False
        assert any("torch_cpu" in v.code for v in r_cpu.violations)

        # 3. Global CUDA state change caught
        def global_cuda_draw() -> None:
            stub._cuda_state += 1

        _, r_cuda = monitor_rng_call(global_cuda_draw, strategy="deterministic")
        assert r_cuda.passed is False
        assert any("torch_cuda" in v.code for v in r_cuda.violations)

        # 4. torch.Generator() constructed inside call caught
        def local_torch_gen() -> int:
            g = stub.Generator(device="cuda")
            return g.draw()

        _, r_gen = monitor_rng_call(local_torch_gen, strategy="deterministic")
        assert r_gen.passed is False
        assert any("torch.Generator" in v.detail for v in r_gen.violations)

        # 5. torch.random.fork_rng caught
        def uses_fork_rng() -> None:
            with stub.random.fork_rng():
                stub._cpu_state += 1

        _, r_fork = monitor_rng_call(uses_fork_rng, strategy="deterministic")
        assert r_fork.passed is False
        assert any("fork_rng" in v.detail for v in r_fork.violations)

        # 6. Pre-built torch.Generator in closure caught by state diff
        prebuilt_tgen = FakeGenerator(device="cuda")

        def draws_prebuilt_torch() -> int:
            return prebuilt_tgen.draw()

        _, r_pre = monitor_rng_call(draws_prebuilt_torch, strategy="deterministic")
        assert r_pre.passed is False
        assert any(v.code == "discovered_generator_state_changed" for v in r_pre.violations)

    @pytest.mark.skipif(not _torch_installed(), reason="torch not installed in venv")
    def test_real_torch_cpu_ncs(self) -> None:
        import torch
        import torch.nn.functional as F

        probs = torch.tensor([0.25, 0.75])
        _, r_mult = monitor_rng_call(lambda: torch.multinomial(probs, 1), strategy="deterministic")
        assert r_mult.passed is False and r_mult.c_rng0_passed is False

        t = torch.zeros(4)
        _, r_norm = monitor_rng_call(lambda: t.normal_(), strategy="deterministic")
        assert r_norm.passed is False and r_norm.c_rng0_passed is False

        x = torch.ones(8)
        _, r_drop = monitor_rng_call(
            lambda: F.dropout(x, p=0.5, training=True), strategy="deterministic"
        )
        assert r_drop.passed is False and r_drop.c_rng0_passed is False

        _, r_gen = monitor_rng_call(lambda: torch.Generator(), strategy="deterministic")
        assert r_gen.passed is False

        def _fork() -> None:
            with torch.random.fork_rng():
                _ = torch.rand(2)

        _, r_fork = monitor_rng_call(_fork, strategy="deterministic")
        assert r_fork.passed is False

    @pytest.mark.skipif(not _torch_cuda_available(), reason="CUDA GPU not present on this host")
    def test_real_torch_cuda_s20_ncs(self) -> None:
        import torch

        def explicit_cuda_gen() -> Any:
            g = torch.Generator(device="cuda")
            return torch.rand(4, device="cuda", generator=g)

        _, r = monitor_rng_call(explicit_cuda_gen, strategy="deterministic")
        assert r.passed is False
        assert any("torch.Generator" in v.detail for v in r.violations)


class TestComparedCallIntegration:
    def test_compared_call_records_rng_check_when_rng_strategy_set(self) -> None:
        def clean(x: int) -> int:
            return x + 1

        def sneaky(x: int) -> float:
            return float(np.random.default_rng(0).random()) + x

        with compared_call(side="ours", frameworks=["numpy"], rng_strategy="deterministic") as cc:
            assert cc.call(clean, 2) == 3
            _ = cc.call(sneaky, 2)

        recs = cc.records
        assert recs[0]["rng_check"]["passed"] is True
        assert recs[1]["rng_check"]["passed"] is False
        assert recs[1]["rng_check"]["violations"]


_INJECTED_DECL = {
    "rng": {
        "strategy": "injected_stream",
        "stream_bundle_sha256": "ab" * 32,
        "draw_sites": [
            {"id": "dropout_0", "distribution": "bernoulli", "shape": [2, 4], "dtype": "float32"}
        ],
    }
}
_USE_SAMPLE = {"id": "sample"}
_PASSING_RNG_STREAMS = {
    "passed": True,
    "status": "pass",
    "reason": None,
    "stream_bundle_sha256": "AB" * 32,
    "sites": [
        {"site_id": "dropout_0", "cursor": 8, "length": 8, "overflow": False, "status": "ok"}
    ],
    "c_rng0": {
        "passed": True,
        "reason": None,
        "random_primitives": [],
        "generator_constructions": [],
    },
}


class TestG14InjectedStreamFailClosed:
    def test_injected_stream_missing_witnesses_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        ok, flags, detail = evaluate_rng_witnesses(
            {},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is False
        assert flags == ["rng_check_failed"]
        assert detail["present"] is False

    def test_injected_stream_missing_rng_streams_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        ok, flags, _ = evaluate_rng_witnesses(
            {"witnesses": {"c_np": {"passed": True, "status": "passed"}}},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is False
        assert "rng_check_failed" in flags

    def test_injected_stream_omitted_required_site_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        streams = dict(_PASSING_RNG_STREAMS)
        streams["sites"] = []
        ok, flags, detail = evaluate_rng_witnesses(
            {"witnesses": {"rng_streams": streams}},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is False
        assert "rng_check_failed" in flags
        assert any("dropout_0" in str(r) for r in detail.get("reasons", []))

    def test_injected_stream_missing_bundle_sha_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        streams = dict(_PASSING_RNG_STREAMS)
        streams.pop("stream_bundle_sha256")
        ok, flags, _ = evaluate_rng_witnesses(
            {"witnesses": {"rng_streams": streams}},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is False
        assert "rng_check_failed" in flags

    def test_injected_stream_mismatched_bundle_sha_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        streams = dict(_PASSING_RNG_STREAMS)
        streams["stream_bundle_sha256"] = "cd" * 32
        ok, flags, _ = evaluate_rng_witnesses(
            {"witnesses": {"rng_streams": streams}},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is False
        assert "rng_check_failed" in flags

    def test_injected_stream_matching_bundle_sha_passes(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        ok, flags, detail = evaluate_rng_witnesses(
            {"witnesses": {"rng_streams": dict(_PASSING_RNG_STREAMS)}},
            use_obj=_USE_SAMPLE,
            declaration=_INJECTED_DECL,
        )
        assert ok is True
        assert flags == []
        assert detail["present"] is True

    def test_deterministic_missing_witnesses_still_passes(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        ok, flags, detail = evaluate_rng_witnesses(
            {},
            use_obj=_USE_SAMPLE,
            declaration={"rng": {"strategy": "deterministic"}},
        )
        assert ok is True
        assert flags == []
        assert detail["present"] is False

    def test_malformed_rng_config_fails_closed(self) -> None:
        from bathos.parity.grader_checks import evaluate_rng_witnesses

        ok, flags, detail = evaluate_rng_witnesses(
            {"witnesses": {"c_rng0": {"passed": True, "status": "pass"}}},
            use_obj=_USE_SAMPLE,
            declaration={"rng": {"strategy": "not_a_real_strategy"}},
        )
        assert ok is False
        assert flags == ["rng_check_failed"]
        assert detail["present"] is False
