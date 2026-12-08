"""Tests for WP07: bathos[torch] capture adapter, C-NP, G24 dispatch counter, and cell_evidence.v1."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.evidence import load_cell_evidence_for_record, validate_cell_evidence
from bathos.parity.store import ParityStore
from bathos.parity.torch_adapter import (
    CNPResult,
    G24DispatchWitness,
    capture_torch_components,
    capture_torch_runtime_extension,
    make_forward_hook,
    run_c_np,
    run_with_dispatch_counter,
    write_cell_evidence,
)


def _torch_installed() -> bool:
    try:
        import torch  # noqa: F401

        return True
    except ImportError:
        return False


class _StubTensor:
    """Minimal pure-NumPy tensor stub implementing detach/cpu/numpy and PyTorch hook semantics."""

    def __init__(self, array: np.ndarray) -> None:
        self._arr = np.array(array, copy=True)

    @property
    def shape(self) -> tuple[int, ...]:
        return self._arr.shape

    @property
    def dtype(self) -> np.dtype[Any]:
        return self._arr.dtype

    def detach(self) -> _StubTensor:
        return self

    def cpu(self) -> _StubTensor:
        return self

    def numpy(self) -> np.ndarray:
        return self._arr

    def __add__(self, other: Any) -> _StubTensor:
        rhs = other._arr if isinstance(other, _StubTensor) else other
        return _StubTensor(self._arr + rhs)

    def __sub__(self, other: Any) -> _StubTensor:
        rhs = other._arr if isinstance(other, _StubTensor) else other
        return _StubTensor(self._arr - rhs)

    def __mul__(self, other: Any) -> _StubTensor:
        rhs = other._arr if isinstance(other, _StubTensor) else other
        return _StubTensor(self._arr * rhs)


class _StubHookHandle:
    def __init__(self, hooks: list[Callable[..., Any]], fn: Callable[..., Any]) -> None:
        self._hooks = hooks
        self._fn = fn

    def remove(self) -> None:
        if self._fn in self._hooks:
            self._hooks.remove(self._fn)


class _StubModule:
    """Minimal nn.Module-compatible stub supporting register_forward_hook and get_submodule."""

    def __init__(self, fn: Callable[..., Any], submodules: dict[str, _StubModule] | None = None) -> None:
        self._fn = fn
        self._submodules = submodules or {}
        self._forward_hooks: list[Callable[..., Any]] = []

    def register_forward_hook(self, hook: Callable[..., Any]) -> _StubHookHandle:
        self._forward_hooks.append(hook)
        return _StubHookHandle(self._forward_hooks, hook)

    def get_submodule(self, target: str) -> _StubModule:
        if not target:
            return self
        cur = self
        for part in target.split("."):
            cur = cur._submodules[part]
        return cur

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        out = self._fn(*args, **kwargs)
        for hook in list(self._forward_hooks):
            # Mimic PyTorch exact forward_hook contract: non-None return replaces output!
            replacement = hook(self, args, out)
            if replacement is not None:
                out = replacement
        return out


def _make_stub_torch() -> types.ModuleType:
    stub = types.ModuleType("torch")
    stub.__version__ = "2.12.0+stub"
    stub.Tensor = _StubTensor
    stub.are_deterministic_algorithms_enabled = lambda: True
    stub.is_deterministic_algorithms_warn_only_enabled = lambda: False
    stub.get_default_dtype = lambda: "torch.float32"
    stub.get_num_threads = lambda: 4
    stub.version = types.SimpleNamespace(cuda=None)
    stub.backends = types.SimpleNamespace(
        cuda=types.SimpleNamespace(matmul=types.SimpleNamespace(allow_tf32=False)),
        cudnn=types.SimpleNamespace(
            allow_tf32=False,
            deterministic=True,
            benchmark=False,
            version=lambda: None,
        ),
    )
    stub.cuda = types.SimpleNamespace(is_available=lambda: False, is_initialized=lambda: False)
    return stub


def _build_two_stage_stub_model() -> _StubModule:
    layer_a = _StubModule(lambda x: x * np.float32(2.0) + np.float32(1.0))
    layer_b = _StubModule(lambda h: h * np.float32(0.5) - np.float32(0.25))

    def root_forward(x: _StubTensor) -> _StubTensor:
        return layer_b(layer_a(x))

    return _StubModule(root_forward, submodules={"layer_a": layer_a, "layer_b": layer_b})


class TestCoreIsolationAndRegistration:
    def test_bathos_core_never_imports_torch_or_torch_adapter(self) -> None:
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ, PYTHONPATH=src_dir)
        code = (
            "import sys, bathos, bathos.parity, bathos.parity.compared_call, "
            "bathos.parity.evidence, bathos.parity.rng, bathos.parity.rng_streams\n"
            "loaded = [m for m in ('torch', 'bathos.parity.torch_adapter') if m in sys.modules]\n"
            "print(loaded)\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert out.stdout.strip() == "[]", out.stdout

    def test_torch_adapter_error_registered(self) -> None:
        assert EXCEPTION_TO_CODE["TorchAdapterError"] is BathosErrorCode.TORCH_ADAPTER_ERROR


class TestForwardHookAndCNP:
    def test_safe_forward_hook_returns_none_and_c_np_passes(self) -> None:
        model = _build_two_stage_stub_model()
        sink: dict[str, list[np.ndarray]] = {}
        hook = make_forward_hook("layer_a", sink)
        x = _StubTensor(np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32))
        assert hook(model.get_submodule("layer_a"), (x,), model.get_submodule("layer_a")(x)) is None
        assert "layer_a" in sink and len(sink["layer_a"]) == 1

        c_np, captured, on_out = run_c_np(
            model,
            (x,),
            component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
        )
        assert isinstance(c_np, CNPResult)
        assert c_np.passed is True
        assert c_np.status == "passed"
        assert c_np.bitwise_reproducible is True
        assert c_np.capture_off_1_sha256 == c_np.capture_off_2_sha256 == c_np.capture_on_sha256
        assert set(captured) == {"layer_a", "layer_b"}
        assert np.array_equal(captured["layer_a"], np.array([[3.0, 5.0], [7.0, 9.0]], dtype=np.float32))
        assert isinstance(on_out, _StubTensor)
        # Hooks must be removed after capture
        assert model.get_submodule("layer_a")._forward_hooks == []

    def test_nc_hook_returning_modified_tensor_fails_c_np(self) -> None:
        model = _build_two_stage_stub_model()
        x = _StubTensor(np.array([1.0, 2.0, 3.0], dtype=np.float32))

        def bad_hook(_mod: Any, _args: Any, output: _StubTensor) -> _StubTensor:
            return output + np.float32(1.0)

        c_np, _, _ = run_c_np(
            model,
            (x,),
            component_modules={"layer_a": "layer_a"},
            hook_overrides={"layer_a": bad_hook},
        )
        assert c_np.passed is False
        assert c_np.status == "failed"
        assert c_np.reason == "c_np_failed"
        assert c_np.capture_off_1_sha256 == c_np.capture_off_2_sha256
        assert c_np.capture_on_sha256 != c_np.capture_off_1_sha256

    def test_nc_nonreproducible_stub_with_tolerance_emits_c_np_within_repro_floor(self) -> None:
        counter = {"n": 0}

        def noisy_reduction(x: _StubTensor) -> _StubTensor:
            counter["n"] += 1
            jitter = np.float32((counter["n"] % 3) * 1e-6)
            return _StubTensor(x.numpy() * np.float32(2.0) + jitter)

        model = _StubModule(noisy_reduction)
        x = _StubTensor(np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32))

        c_np, _, _ = run_c_np(
            model,
            (x,),
            component_modules={"root": ""},
            tolerance={"atol": 1e-4, "rtol": 1e-5, "id": "repro_f32"},
        )
        assert c_np.capture_off_1_sha256 != c_np.capture_off_2_sha256
        assert c_np.bitwise_reproducible is False
        assert c_np.passed is True
        assert c_np.status == "c_np_within_repro_floor"
        assert c_np.c_np_within_repro_floor is True
        assert c_np.has_repro_floor is True
        assert c_np.repro_floor_status == "c_np_within_repro_floor"

    def test_nc_nonreproducible_stub_without_tolerance_reports_no_repro_floor(self) -> None:
        counter = {"n": 0}

        def noisy_reduction(x: _StubTensor) -> _StubTensor:
            counter["n"] += 1
            jitter = np.float32(counter["n"] * 1e-5)
            return _StubTensor(x.numpy() + jitter)

        model = _StubModule(noisy_reduction)
        x = _StubTensor(np.array([1.0, 2.0, 3.0], dtype=np.float32))

        c_np, _, _ = run_c_np(
            model,
            (x,),
            component_modules={"root": ""},
            tolerance=None,
        )
        assert c_np.capture_off_1_sha256 != c_np.capture_off_2_sha256
        assert c_np.passed is False
        assert c_np.status == "inconclusive"
        assert c_np.has_repro_floor is False
        assert c_np.repro_floor_status == "no_repro_floor"
        assert c_np.reason == "c_np_failed"


class TestG24DispatchCounter:
    def test_dispatch_counter_positive_when_own_impl_runs(self) -> None:
        def ref_kernel(x: np.ndarray) -> np.ndarray:
            return x * 2.0

        def our_kernel(x: np.ndarray) -> np.ndarray:
            return x + x

        def ours_entry(x: np.ndarray) -> np.ndarray:
            return our_kernel(x)

        x = np.array([1.0, 2.0], dtype=np.float32)
        out, witness = run_with_dispatch_counter(
            ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
        )
        assert isinstance(witness, G24DispatchWitness)
        assert np.array_equal(out, x * 2.0)
        assert witness.dispatch_count == 1
        assert witness.delegated_to_reference is False
        assert witness.passed is True

    def test_nc_torch_impl_silently_calling_reference_yields_dispatch_count_zero(self) -> None:
        def ref_kernel(x: _StubTensor) -> _StubTensor:
            return x * np.float32(2.0)

        def our_kernel(x: _StubTensor) -> _StubTensor:
            return x + x

        def sneaky_ours_entry(x: _StubTensor) -> _StubTensor:
            # Bug/cheat: delegates silently to ref_kernel instead of our_kernel
            return ref_kernel(x)

        x = _StubTensor(np.array([1.0, 2.0], dtype=np.float32))
        _, witness = run_with_dispatch_counter(
            sneaky_ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
        )
        assert witness.dispatch_count == 0
        assert witness.delegated_to_reference is True
        assert witness.reference_calls_during_ours == 1
        assert witness.passed is False
        assert witness.reason == "own_path_not_shown"

    def test_nc_direct_alias_to_reference_yields_dispatch_count_zero(self) -> None:
        def ref_kernel(x: np.ndarray) -> np.ndarray:
            return x * 2.0

        x = np.array([1.0, 2.0], dtype=np.float32)
        _, witness = run_with_dispatch_counter(
            ref_kernel,
            x,
            impl_entry=ref_kernel,
            reference_entry=ref_kernel,
        )
        assert witness.dispatch_count == 0
        assert witness.delegated_to_reference is True
        assert witness.passed is False


class TestWriteCellEvidenceWithTorchStub:
    def test_write_cell_evidence_attaches_c_np_torch_runtime_and_g24(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stub_torch = _make_stub_torch()
        monkeypatch.setitem(sys.modules, "torch", stub_torch)

        store = ParityStore(tmp_path / "parity_store")
        ours_model = _build_two_stage_stub_model()
        ref_model = _build_two_stage_stub_model()
        x = _StubTensor(np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32))

        ext = capture_torch_runtime_extension(stub_torch)
        assert ext["torch_version"]["value"] == "2.12.0+stub"
        assert ext["cudnn_deterministic"]["value"] is True

        m_sha, manifest = write_cell_evidence(
            store=store,
            record_id="rec_wp07_stub",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_model=ours_model,
            inputs=(x,),
            reference_model=ref_model,
            component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
            impl_entry=ours_model.get_submodule("layer_a"),
            torch_mod=stub_torch,
        )
        assert len(m_sha) == 64
        assert manifest["adapter"]["name"] == "bathos.torch"
        assert "c_np" in manifest["witnesses"]
        assert manifest["witnesses"]["c_np"]["passed"] is True
        assert "g24_dispatch" in manifest["witnesses"]
        assert manifest["witnesses"]["g24_dispatch"]["dispatch_count"] >= 1
        assert manifest["witnesses"]["g24_dispatch"]["passed"] is True

        # Verify compared_calls include torch runtime + extended fields
        ours_calls = [c for c in manifest["compared_calls"] if c["side"] == "ours"]
        assert len(ours_calls) >= 1
        tf = ours_calls[0]["runtime"]["torch"]["fields"]
        assert tf["deterministic_algorithms"]["value"] is True
        assert tf["torch_version"]["value"] == "2.12.0+stub"
        assert tf["cudnn_deterministic"]["value"] is True

        # Validate via core cell_evidence.v1 validator and reload from store
        assert validate_cell_evidence(manifest, store=store) == []
        loaded = load_cell_evidence_for_record(store, "rec_wp07_stub")
        assert len(loaded) == 1
        assert loaded[0]["manifest_sha256"] == m_sha


@pytest.mark.skipif(not _torch_installed(), reason="torch not installed in venv")
class TestRealTorchAdapter:
    def test_real_torch_model_c_np_hook_nc_and_g24(self, tmp_path: Path) -> None:
        import torch
        import torch.nn as nn

        class SmallNet(nn.Module):
            def __init__(self) -> None:
                super().__init__()
                self.lin1 = nn.Linear(4, 3, bias=True)
                self.lin2 = nn.Linear(3, 2, bias=True)

            def forward(self, x: torch.Tensor) -> torch.Tensor:
                return self.lin2(torch.relu(self.lin1(x)))

        torch.manual_seed(0)
        ours_net = SmallNet().eval()
        ref_net = SmallNet().eval()
        ref_net.load_state_dict(ours_net.state_dict())
        x = torch.randn(2, 4)

        # 1. C-NP passes on SmallNet
        c_np, captured, _ = run_c_np(
            ours_net,
            (x,),
            component_modules={"lin1": "lin1", "lin2": "lin2"},
        )
        assert c_np.passed is True
        assert set(captured) == {"lin1", "lin2"}

        # 2. Hook returning modified tensor fails C-NP
        c_np_bad, _, _ = run_c_np(
            ours_net,
            (x,),
            component_modules={"lin1": "lin1"},
            hook_overrides={"lin1": lambda _m, _a, out: out + 0.5},
        )
        assert c_np_bad.passed is False
        assert c_np_bad.reason == "c_np_failed"

        # 3. Real capture_torch_components does not leave hooks dangling
        _, cap_only = capture_torch_components(ours_net, (x,), component_modules={"lin1": "lin1"})
        assert "lin1" in cap_only
        assert len(ours_net.lin1._forward_hooks) == 0

        # 4. write_cell_evidence end-to-end
        store = ParityStore(tmp_path / "real_torch_store")
        _, manifest = write_cell_evidence(
            store=store,
            record_id="rec_wp07_real",
            cell_id="cell_real",
            run_id="run_real",
            ours_model=ours_net,
            inputs=(x,),
            reference_model=ref_net,
            component_modules={"lin1": "lin1", "lin2": "lin2"},
            impl_entry=ours_net.lin1,
        )
        assert manifest["witnesses"]["c_np"]["passed"] is True
        assert manifest["witnesses"]["g24_dispatch"]["dispatch_count"] >= 1
        assert validate_cell_evidence(manifest, store=store) == []
