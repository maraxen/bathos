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
from bathos.parity.grader_kinds import expected_output_digests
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

    def __init__(
        self, fn: Callable[..., Any], submodules: dict[str, _StubModule] | None = None
    ) -> None:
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
        assert np.array_equal(
            captured["layer_a"], np.array([[3.0, 5.0], [7.0, 9.0]], dtype=np.float32)
        )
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


# ── P0-2, P0-3, P1-1 Adversarial Audit Regression & Negative-Control Tests ────


class _StubDeviceTensor:
    """Tensor stub simulating a CUDA tensor where host memoryview() fails until .cpu()."""

    def __init__(self, array: np.ndarray, *, device: str = "cuda:0") -> None:
        self._arr = np.array(array, copy=True)
        self.device = device

    @property
    def shape(self) -> tuple[int, ...]:
        return self._arr.shape

    @property
    def dtype(self) -> np.dtype[Any]:
        return self._arr.dtype

    def detach(self) -> _StubDeviceTensor:
        return self

    def cpu(self) -> _StubTensor:
        return _StubTensor(self._arr)

    def numpy(self) -> np.ndarray:
        if self.device != "cpu":
            raise RuntimeError(
                "can't convert cuda:0 device type tensor to numpy. Use Tensor.cpu() first"
            )
        return self._arr


class _CallableRefObj:
    def __init__(self, fn: Callable[[Any], Any]) -> None:
        self._fn = fn

    def __call__(self, x: Any) -> Any:
        return self._fn(x)


class TestWP07AdversarialFixesP02:
    def test_write_cell_evidence_three_invocations_and_matching_digests(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stub_torch = _make_stub_torch()
        monkeypatch.setitem(sys.modules, "torch", stub_torch)

        ours_calls = {"n": 0}
        layer_a = _StubModule(lambda x: x * np.float32(2.0) + np.float32(1.0))
        layer_b = _StubModule(lambda h: (h * np.float32(0.5), h - np.float32(0.25)))

        def root_forward(x: _StubTensor) -> dict[str, _StubTensor]:
            ours_calls["n"] += 1
            a_out, b_out = layer_b(layer_a(x))
            return {"primary": a_out, "aux": b_out}

        ours_model = _StubModule(root_forward, submodules={"layer_a": layer_a, "layer_b": layer_b})

        ref_a = _StubModule(lambda x: x * np.float32(2.0) + np.float32(1.0))
        ref_b = _StubModule(lambda h: (h * np.float32(0.5), h - np.float32(0.25)))
        ref_model = _StubModule(
            lambda x: {"primary": ref_b(ref_a(x))[0], "aux": ref_b(ref_a(x))[1]},
            submodules={"layer_a": ref_a, "layer_b": ref_b},
        )
        x = _StubTensor(np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32))

        store = ParityStore(tmp_path / "store_three_calls")
        _, manifest = write_cell_evidence(
            store=store,
            record_id="rec_three_calls",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_model=ours_model,
            inputs=(x,),
            reference_model=ref_model,
            component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
            reference_component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
            impl_entry=ours_model.get_submodule("layer_a"),
            torch_mod=stub_torch,
        )
        # C-NP runs 2 capture-off + 1 capture-on inside compared_call == 3 total (never 4!)
        assert ours_calls["n"] == 3

        # Loaded arrays match compared_calls output_sha256 for BOTH sides
        from bathos.parity.grader import _load_bundle_entries

        ours_arrays = _load_bundle_entries(
            store, manifest["ours_bundle_sha256"], manifest["ours_arrays"]
        )
        ref_arrays = _load_bundle_entries(
            store, manifest["reference_bundle_sha256"], manifest["reference_arrays"]
        )
        assert "output.primary" in ours_arrays and "output.aux" in ours_arrays
        assert "component.layer_a" in ours_arrays
        assert "component.layer_b_0" in ours_arrays and "component.layer_b_1" in ours_arrays
        assert set(ours_arrays) == set(ref_arrays)

        ours_cc = [c for c in manifest["compared_calls"] if c["side"] == "ours"][-1]
        ref_cc = [c for c in manifest["compared_calls"] if c["side"] == "reference"][-1]
        assert ours_cc["output_sha256"] in expected_output_digests(ours_arrays)
        assert ref_cc["output_sha256"] in expected_output_digests(ref_arrays)

    def test_write_cell_evidence_cuda_like_device_tensor_no_not_host_array(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stub_torch = _make_stub_torch()
        monkeypatch.setitem(sys.modules, "torch", stub_torch)

        layer_a = _StubModule(
            lambda x: _StubDeviceTensor(x.cpu().numpy() * np.float32(2.0), device="cuda:0")
        )
        ours_model = _StubModule(lambda x: layer_a(x), submodules={"layer_a": layer_a})
        ref_model = _StubModule(
            lambda x: _StubDeviceTensor(x.cpu().numpy() * np.float32(2.0), device="cuda:0")
        )
        x = _StubDeviceTensor(np.array([1.5, -2.5], dtype=np.float32), device="cuda:0")

        store = ParityStore(tmp_path / "store_cuda_stub")
        _, manifest = write_cell_evidence(
            store=store,
            record_id="rec_cuda_stub",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_model=ours_model,
            inputs=(x,),
            reference_model=ref_model,
            component_modules={"layer_a": "layer_a"},
            reference_component_modules=None,
            impl_entry=ours_model.get_submodule("layer_a"),
            torch_mod=stub_torch,
        )
        ours_cc = [c for c in manifest["compared_calls"] if c["side"] == "ours"][-1]
        ref_cc = [c for c in manifest["compared_calls"] if c["side"] == "reference"][-1]
        assert ours_cc["output_sha256"] != "failed:not_host_array"
        assert ref_cc["output_sha256"] != "failed:not_host_array"
        assert len(ours_cc["output_sha256"]) == 64
        assert len(ref_cc["output_sha256"]) == 64

    def test_e2e_grade_parity_record_cpu_components_multileaf_and_non_bitwise(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import hashlib
        import tomllib
        from datetime import UTC, datetime, timedelta

        from bathos.catalog import init_catalog, write_run
        from bathos.parity.declare import declare_parity_record
        from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
        from bathos.parity.grader import grade_parity_record
        from bathos.parity.grader_kinds import write_negative_control_evidence
        from bathos.parity.schema import compute_cell_id
        from bathos.schema import Run
        from tests._parity_clock import freeze_ledger_clock
        from tests._parity_env_seed import complete_reference_env_blob
        from tests._parity_judgements import render_test_declaration, seed_scaffold_judgements
        from tests._parity_registry_seed import seed_default_test_registry

        freeze_ledger_clock(monkeypatch)
        stub_torch = _make_stub_torch()
        monkeypatch.setitem(sys.modules, "torch", stub_torch)

        def _setup_case(
            case_name: str,
            *,
            ours_model: Any,
            ref_model: Any,
            inputs: Any,
            component_modules: dict[str, str] | None,
            ref_component_modules: dict[str, str] | None,
            impl_entry: Any,
            tol: dict[str, Any] | None,
            parity_kind: str,
        ) -> Any:
            root = tmp_path / case_name
            repo = root / "repo"
            repo.mkdir(parents=True)
            (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True
            )
            subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
            (repo / "impl.py").write_text("def run(x):\n    return x\n", encoding="utf-8")
            subprocess.run(["git", "add", ".bth.toml", "impl.py"], cwd=str(repo), check=True)
            subprocess.run(
                ["git", "commit", "--no-verify", "-m", "init"],
                cwd=str(repo),
                check=True,
                capture_output=True,
            )

            store = root / "store"
            cat = root / "cat"
            init_catalog(cat)
            ref_commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
            raw = (
                render_test_declaration(f"rec-{case_name}", impl_name="aminx")
                .replace(
                    'kind = "sealed_dump"\n'
                    'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
                    'kind = "upstream_live"\n'
                    f'identity = {{ repo = "https://bathos-tests.invalid/u", commit = "{ref_commit}" }}',
                )
                .replace(
                    'frameworks = { ours = ["jax"], reference = ["torch"] }',
                    'frameworks = { ours = ["torch"], reference = ["torch"] }',
                )
                .replace('data_tier = "production_shape"', 'data_tier = "toy"')
                .replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
            )
            if parity_kind == "bitwise":
                raw = raw.replace('parity_kind = "within_tolerance"', 'parity_kind = "bitwise"')
                raw = raw.replace('tolerance_id = "tol_f32_tight"', "")
            dp = repo / f"{case_name}.parity.bth.toml"
            dp.write_text(raw, encoding="utf-8")
            declare_parity_record(dp, parity_store=store)
            seed_scaffold_judgements(store)
            seed_default_test_registry(store)
            decl = tomllib.loads(raw)
            c0 = decl["cell_plan"][0]
            cid = compute_cell_id(
                c0["component_id"],
                c0["use_id"],
                c0["knob_setting"],
                c0["axis_value"],
                c0["data_tier"],
                c0["pairing"],
            )
            decl_sha = hashlib.sha256(dp.read_bytes()).hexdigest()

            def _add_run(rid: str, offset_min: int) -> None:
                write_run(
                    Run(
                        id=rid,
                        project_slug="demo",
                        command="bth run ev.py",
                        argv=["bth", "run", "ev.py"],
                        git_hash="0" * 40,
                        git_branch="main",
                        git_dirty=False,
                        declaration_blob_sha256=decl_sha,
                        epistemic_class="confirmatory",
                        stage_name="validation",
                        env_completeness="complete",
                        exit_code=0,
                        status="completed",
                        outcome="pass",
                        timestamp=datetime.now(UTC) + timedelta(minutes=offset_min),
                    ),
                    cat,
                )
                rows = [{"module": "aminx", "sha256": "a" * 64}]
                store_loaded_files(
                    run_id=rid,
                    merged={
                        "schema": MERGED_SCHEMA,
                        "modules": rows,
                        "code_keys": file_hash_code_keys(rows, ["aminx"]),
                    },
                    cwd=store,
                    environ={"BTH_PARITY_STORE": str(store)},
                )

            _add_run("run-ev", 1)
            env_sha = complete_reference_env_blob(store)
            _, ev_manifest = write_cell_evidence(
                store=store,
                record_id=f"rec-{case_name}",
                cell_id=cid,
                run_id="run-ev",
                ours_model=ours_model,
                inputs=inputs,
                reference_model=ref_model,
                component_modules=component_modules,
                reference_component_modules=ref_component_modules,
                tolerance=tol,
                impl_entry=impl_entry,
                ours_code_key={
                    "status": "deferred",
                    "provider": "file_hash",
                    "source": "loaded_files",
                    "package": "aminx",
                },
                reference_code_key={"status": "ok", "provider": "ref_probe", "graph_key": "d" * 64},
                witnesses={
                    "reference_checkout": {"commit": ref_commit, "dirty": False, "status": "ok"}
                },
                ref_env_blob_sha256=env_sha,
                torch_mod=stub_torch,
            )
            assert ev_manifest["witnesses"]["c_np"]["passed"] is True
            assert ev_manifest["witnesses"]["g24_dispatch"]["passed"] is True

            # Seed passing NC run for the use
            _add_run("run-nc", 2)
            o_nc = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
            r_nc = np.array([10.0, 20.0, 30.0, 40.0], dtype=np.float32)
            from bathos.parity.compared_call import compared_call

            with compared_call(side="ours", frameworks=["none"]) as cc_o:
                cc_o.call(lambda a: a, o_nc)
            rec_o = dict(cc_o.records[0])
            rec_o["code_key"] = {
                "status": "deferred",
                "provider": "file_hash",
                "source": "loaded_files",
                "package": "aminx",
            }
            with compared_call(side="reference", frameworks=["none"]) as cc_r:
                cc_r.call(lambda a: a, r_nc)
            write_negative_control_evidence(
                store=store,
                record_id=f"rec-{case_name}",
                use_id="score-main",
                run_id="run-nc",
                actor={
                    "kind": "agent",
                    "name": "nc-runner-independent",
                    "model": "claude-model-x",
                    "session_id": "sess-wp07-nc",
                    "dispatch_id": "dsp_0000000000000002",
                    "agent_id": "agt-wp07-nc",
                },
                ours_arrays={"scores": o_nc},
                reference_arrays={"scores": r_nc},
                compared_calls=[rec_o, dict(cc_r.records[0])],
                n_crashed=0,
                defect_location="implementation",
            )
            # Ensure ref_env_blob_sha256 is on the stored manifest index for G07
            _ = env_sha
            return grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)

        x = _StubTensor(np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32))
        # (a) CPU with component captures
        ours_comp = _build_two_stage_stub_model()
        ref_comp = _build_two_stage_stub_model()
        g_comp = _setup_case(
            "e2e_comp",
            ours_model=ours_comp,
            ref_model=ref_comp,
            inputs=(x,),
            component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
            ref_component_modules={"layer_a": "layer_a", "layer_b": "layer_b"},
            impl_entry=ours_comp.get_submodule("layer_a"),
            tol=None,
            parity_kind="bitwise",
        )
        assert "digest_mismatch" not in g_comp.result["cells"][0]["flags"]
        assert "fixture_mismatch" not in g_comp.result["cells"][0]["flags"]
        assert "side_not_invoked" not in g_comp.result["cells"][0]["flags"]
        assert g_comp.result["cells"][0]["verdict"] == "pass"

        # (b) Multi-leaf tuple outputs
        ours_leaf_a = _StubModule(lambda t: t * np.float32(2.0))
        ref_leaf_a = _StubModule(lambda t: t * np.float32(2.0))
        ours_multi = _StubModule(
            lambda t: (ours_leaf_a(t), t + np.float32(1.0)), submodules={"a": ours_leaf_a}
        )
        ref_multi = _StubModule(
            lambda t: (ref_leaf_a(t), t + np.float32(1.0)), submodules={"a": ref_leaf_a}
        )
        g_multi = _setup_case(
            "e2e_multi",
            ours_model=ours_multi,
            ref_model=ref_multi,
            inputs=(x,),
            component_modules=None,
            ref_component_modules=None,
            impl_entry=ours_multi.get_submodule("a"),
            tol=None,
            parity_kind="bitwise",
        )
        assert "digest_mismatch" not in g_multi.result["cells"][0]["flags"]
        assert g_multi.result["cells"][0]["verdict"] == "pass"

        # (c) Non-bitwise tolerance (C-NP c_np_within_repro_floor)
        counter = {"n": 0}

        def _noisy(t: _StubTensor) -> _StubTensor:
            counter["n"] += 1
            return _StubTensor(t.numpy() + np.float32((counter["n"] % 3) * 1e-6))

        inner_noisy = _StubModule(_noisy)
        ours_noisy = _StubModule(lambda t: inner_noisy(t), submodules={"inner": inner_noisy})
        ref_clean = _StubModule(lambda t: _StubTensor(t.numpy()))
        g_noisy = _setup_case(
            "e2e_noisy",
            ours_model=ours_noisy,
            ref_model=ref_clean,
            inputs=(x,),
            component_modules=None,
            ref_component_modules=None,
            impl_entry=ours_noisy.get_submodule("inner"),
            tol={"atol": 1e-4, "rtol": 1e-5, "id": "repro_f32"},
            parity_kind="within_tolerance",
        )
        assert "digest_mismatch" not in g_noisy.result["cells"][0]["flags"]
        assert g_noisy.result["cells"][0]["verdict"] == "pass"


class TestWP07AdversarialFixesP03:
    def test_nc_plain_callable_without_explicit_impl_fails_closed(self) -> None:
        def plain_fn(x: np.ndarray) -> np.ndarray:
            return x * 2.0

        x = np.array([1.0, 2.0], dtype=np.float32)
        _, w1 = run_with_dispatch_counter(plain_fn, x)
        assert w1.dispatch_count == 0
        assert w1.passed is False
        assert w1.reason == "own_path_not_shown"

        _, w2 = run_with_dispatch_counter(plain_fn, x, impl_entry=plain_fn)
        assert w2.dispatch_count == 0
        assert w2.passed is False
        assert w2.reason == "own_path_not_shown"

        outer_mod = _build_two_stage_stub_model()
        xt = _StubTensor(x)
        _, w3 = run_with_dispatch_counter(outer_mod, xt, impl_entry=outer_mod)
        assert w3.dispatch_count == 0
        assert w3.passed is False
        assert w3.reason == "own_path_not_shown"

    def test_nc_decoy_submodule_plus_reference_call_fails(self) -> None:
        decoy_layer = _StubModule(lambda x: x * np.float32(1.0))
        ref_layer = _StubModule(lambda x: x * np.float32(2.0))

        def sneaky_ours(x: _StubTensor) -> _StubTensor:
            _ = decoy_layer(x)  # decoy impl call!
            return ref_layer(x)  # still delegates to reference!

        x = _StubTensor(np.array([1.0, 2.0], dtype=np.float32))
        _, witness = run_with_dispatch_counter(
            sneaky_ours,
            x,
            impl_entry=decoy_layer,
            reference_entry=ref_layer,
        )
        assert witness.delegated_to_reference is True
        assert witness.reference_calls_during_ours >= 1
        assert witness.dispatch_count == 0
        assert witness.passed is False
        assert witness.reason == "own_path_not_shown"

    def test_nc_callable_instance_and_impl_is_ref_interception(self) -> None:
        ref_obj = _CallableRefObj(lambda x: x * 3.0)
        our_impl = lambda x: x + x + x  # noqa: E731

        def sneaky_via_callable_obj(x: np.ndarray) -> np.ndarray:
            return ref_obj(x)

        x = np.array([1.0, 2.0], dtype=np.float32)
        _, w_obj = run_with_dispatch_counter(
            sneaky_via_callable_obj,
            x,
            impl_entry=our_impl,
            reference_entry=ref_obj,
        )
        assert w_obj.delegated_to_reference is True
        assert w_obj.reference_calls_during_ours >= 1
        assert w_obj.passed is False

        # impl_entry == reference_entry must also fail closed
        _, w_same = run_with_dispatch_counter(
            lambda v: ref_obj(v),
            x,
            impl_entry=ref_obj,
            reference_entry=ref_obj,
        )
        assert w_same.delegated_to_reference is True
        assert w_same.passed is False

    def test_g24_code_keys_differ_enforced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def our_kernel(x: np.ndarray) -> np.ndarray:
            return x + x

        def ref_kernel(x: np.ndarray) -> np.ndarray:
            return x * 2.0

        def ours_entry(x: np.ndarray) -> np.ndarray:
            return our_kernel(x)

        x = np.array([1.0, 2.0], dtype=np.float32)
        _, w_eq = run_with_dispatch_counter(
            ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
            ours_code_key="a" * 64,
            reference_code_key="a" * 64,
        )
        assert w_eq.code_keys_differ is False
        assert w_eq.passed is False
        assert w_eq.reason == "own_path_not_shown"

        _, w_one_missing = run_with_dispatch_counter(
            ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
            ours_code_key="a" * 64,
            reference_code_key=None,
        )
        assert w_one_missing.passed is False

        _, w_req_missing = run_with_dispatch_counter(
            ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
            require_code_keys=True,
        )
        assert w_req_missing.passed is False

        _, w_ok = run_with_dispatch_counter(
            ours_entry,
            x,
            impl_entry=our_kernel,
            reference_entry=ref_kernel,
            ours_code_key="a" * 64,
            reference_code_key="b" * 64,
        )
        assert w_ok.code_keys_differ is True
        assert w_ok.passed is True

        # write_cell_evidence with equal code keys must fail G24
        stub_torch = _make_stub_torch()
        monkeypatch.setitem(sys.modules, "torch", stub_torch)
        ours_m = _build_two_stage_stub_model()
        ref_m = _build_two_stage_stub_model()
        xt = _StubTensor(x)
        store = ParityStore(tmp_path / "g24_ck_store")
        _, manifest = write_cell_evidence(
            store=store,
            record_id="rec_ck_eq",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_model=ours_m,
            inputs=(xt,),
            reference_model=ref_m,
            impl_entry=ours_m.get_submodule("layer_a"),
            ours_code_key="e" * 64,
            reference_code_key="e" * 64,
            torch_mod=stub_torch,
        )
        assert manifest["witnesses"]["g24_dispatch"]["code_keys_differ"] is False
        assert manifest["witnesses"]["g24_dispatch"]["passed"] is False


class TestWP07AdversarialFixesP11:
    def test_capture_multi_leaf_and_shape_heterogeneous_calls(self) -> None:
        state = {"step": 0}

        def block_fn(x: _StubTensor) -> dict[str, Any]:
            state["step"] += 1
            if state["step"] == 1:
                h = x
                attn = _StubTensor(np.ones((2, 3), dtype=np.float32))
            else:
                h = x
                attn = _StubTensor(np.ones((2, 5), dtype=np.float32))
            return {"hidden": h, "attn": attn}

        block = _StubModule(block_fn)

        def root_fn(x: _StubTensor) -> _StubTensor:
            out1 = block(x)["hidden"]
            out2 = block(x)["hidden"]
            return out1 + out2

        model = _StubModule(root_fn, submodules={"block": block})
        x = _StubTensor(np.array([[1.0, 2.0]], dtype=np.float32))

        _, captured = capture_torch_components(model, (x,), component_modules={"block": "block"})
        # Both leaves captured (hidden stacked across 2 calls with same shape; attn indexed per call!)
        assert "block.hidden" in captured
        assert captured["block.hidden"].shape == (2, 1, 2)
        assert "block.attn.call_0" in captured and captured["block.attn.call_0"].shape == (2, 3)
        assert "block.attn.call_1" in captured and captured["block.attn.call_1"].shape == (2, 5)

    def test_c_np_records_uninvoked_declared_components(self) -> None:
        layer_a = _StubModule(lambda x: x * np.float32(2.0))
        dead_branch = _StubModule(lambda x: x * np.float32(9.0))
        model = _StubModule(
            lambda x: layer_a(x), submodules={"layer_a": layer_a, "dead": dead_branch}
        )
        x = _StubTensor(np.array([1.0, 2.0], dtype=np.float32))

        c_np, captured, _ = run_c_np(
            model,
            (x,),
            component_modules={"layer_a": "layer_a", "dead": "dead"},
        )
        assert "layer_a" in captured
        assert "dead" not in captured
        assert "dead" in c_np.missing_components
        assert "missing_components" in c_np.diagnostic_flags
        d = c_np.to_dict()
        assert d["missing_components"] == ["dead"]
        assert "missing_components" in d["diagnostic_flags"]

    def test_nc_c_np_all_nan_output_fails(self) -> None:
        nan_model = _StubModule(lambda x: _StubTensor(np.full_like(x.numpy(), np.nan)))
        x = _StubTensor(np.array([1.0, 2.0], dtype=np.float32))

        c_np_no_tol, _, _ = run_c_np(
            nan_model, (x,), component_modules={"root": ""}, tolerance=None
        )
        assert c_np_no_tol.passed is False

        c_np_with_tol, _, _ = run_c_np(
            nan_model,
            (x,),
            component_modules={"root": ""},
            tolerance={"atol": 1e-4, "rtol": 1e-4, "id": "tol_nan"},
        )
        assert c_np_with_tol.passed is False
