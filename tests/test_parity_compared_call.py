"""Compared-call records and the runtime snapshot (WP12c; spec 261123 §3.11.1, §6.1)."""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
import types
import warnings
from pathlib import Path

import numpy as np
import pytest

from bathos.parity.compared_call import (
    COMPARED_CALL_SCHEMA,
    compared_call,
    digest_value,
    runtime_snapshot,
    torch_default_dtype_guard,
)
from bathos.parity.npy_stdlib import canonical_array_digest


def _double(x):
    return x * 2


def _boom(x):
    raise KeyError(f"planted:{x}")


def _echo(x):
    return x


def test_import_is_standard_library_only_in_a_fresh_interpreter() -> None:
    code = (
        "import sys, bathos.parity.compared_call as m\n"
        "print(sorted(k for k in ('jax', 'torch', 'numpy') if k in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout


def test_returned_value_passes_through_and_record_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)  # the absent marker is the shim-inactive case
    with compared_call(side="ours", frameworks=["none"]) as cc:
        out = cc.call(_double, 3)
    assert out == 6
    (rec,) = cc.records
    assert rec["schema"] == COMPARED_CALL_SCHEMA
    assert rec["side"] == "ours"
    assert rec["outcome"] == "returned"
    assert rec["output_sha256"] == digest_value(6)
    assert rec["input_sha256"] == digest_value({"args": [3], "kwargs": {}})
    assert rec["entry"]["qualname"].split(".")[-1] == "_double"
    assert rec["entry"]["file_sha256"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    assert rec["call_count"] == 1
    assert rec["pid"] > 0
    assert rec["code_key"] == {"status": "absent", "reason": "no_provider"}


def test_entry_exception_is_reraised_unchanged_and_recorded() -> None:
    with compared_call(side="reference", frameworks=None) as cc, pytest.raises(KeyError, match="planted"):
        cc.call(_boom, 1)
    (rec,) = cc.records
    assert rec["outcome"] == "raised"
    assert rec["exception"] == "KeyError"
    assert rec["output_sha256"] is None


def test_call_count_is_per_entry() -> None:
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(_double, 1)
        cc.call(_double, 2)
        cc.call(_echo, 3)
    counts = [(r["entry"]["qualname"].split(".")[-1], r["call_count"]) for r in cc.records]
    assert counts == [("_double", 1), ("_double", 2), ("_echo", 1)]


def test_recording_failure_never_fails_the_wrapped_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.parity import compared_call as mod

    def broken(_declared):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(mod, "runtime_snapshot", broken)
    with compared_call(side="ours", frameworks=["none"]) as cc:
        assert cc.call(_double, 5) == 10
    (rec,) = cc.records
    assert rec["outcome"] == "failed:RuntimeError"


def test_secret_in_defining_path_is_not_stored(tmp_path: Path) -> None:
    secret_name = "ghp_" + "A" * 24
    path = tmp_path / f"{secret_name}.py"
    path.write_text("def worker(x):\n    return x + 1\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("planted_worker", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with compared_call(side="ours", frameworks=["none"]) as cc:
        assert cc.call(mod.worker, 1) == 2
    (rec,) = cc.records
    assert rec["entry"]["file"] == "redacted:secret_pattern"
    assert rec["outcome"] == "returned"  # the record is kept; only the path is redacted
    assert secret_name not in repr(rec)
    assert rec["entry"]["file_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def _make_torch_stub(
    *,
    deterministic: bool = True,
    warn_only: bool = False,
    allow_tf32_matmul: bool = False,
    allow_tf32_cudnn: bool = False,
    default_dtype: str = "torch.float32",
    cuda_initialized: bool = False,
    device_name: str = "NVIDIA H200",
) -> types.ModuleType:
    stub = types.ModuleType("torch")
    stub.deterministic = deterministic
    stub.default_dtype = default_dtype
    stub.are_deterministic_algorithms_enabled = lambda: stub.deterministic
    stub.is_deterministic_algorithms_warn_only_enabled = lambda: warn_only
    stub.get_default_dtype = lambda: stub.default_dtype
    stub.set_default_dtype = lambda dt: setattr(stub, "default_dtype", dt)
    stub.backends = types.SimpleNamespace(
        cuda=types.SimpleNamespace(matmul=types.SimpleNamespace(allow_tf32=allow_tf32_matmul)),
        cudnn=types.SimpleNamespace(allow_tf32=allow_tf32_cudnn),
    )
    stub.cuda = types.SimpleNamespace(
        is_initialized=lambda: cuda_initialized,
        current_device=lambda: 0,
        get_device_name=lambda _idx: device_name,
    )
    return stub


def test_stub_framework_flag_set_after_import_is_recorded_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.parity.compared_call import _RUNTIME_FIELDS

    stub = _make_torch_stub(deterministic=False)  # set after import, the way a script would
    monkeypatch.setitem(sys.modules, "torch", stub)
    stub.deterministic = True
    with compared_call(side="ours", frameworks=["torch"]) as cc:
        cc.call(_double, 1)
    (rec,) = cc.records
    torch_block = rec["runtime"]["torch"]
    fields = torch_block["fields"]
    assert torch_block["status"] == "captured"
    assert torch_block["attribute_names"] == "verified_against_real_torch"
    assert set(fields) == set(_RUNTIME_FIELDS["torch"])
    assert fields["deterministic_algorithms"] == {"status": "captured", "value": True}
    assert fields["deterministic_algorithms_warn_only"] == {"status": "captured", "value": False}
    assert fields["default_dtype"] == {"status": "captured", "value": "torch.float32"}
    assert fields["cuda_initialized"] == {"status": "captured", "value": False}
    assert fields["device_kind"] == {"status": "not_applicable", "reason": "cuda_not_initialised"}
    assert rec["runtime_complete"] is True


def test_declared_framework_not_loaded_gives_absent_and_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "jax", raising=False)
    with compared_call(side="ours", frameworks=["jax"]) as cc:
        cc.call(_double, 1)
    (rec,) = cc.records
    assert rec["runtime"]["jax"]["status"] == "absent"
    assert rec["runtime"]["jax"]["fields"]["x64_enabled"] == {"status": "absent"}
    assert rec["runtime_complete"] is False


def test_undeclared_framework_gives_not_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = types.ModuleType("torch")
    stub.are_deterministic_algorithms_enabled = lambda: True
    monkeypatch.setitem(sys.modules, "torch", stub)
    snap = runtime_snapshot(["jax"])
    assert snap["torch"] == {"status": "not_applicable"}
    assert snap["jax"]["status"] == "absent"


def test_jax_fields_read_without_initialising_a_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    jax = types.ModuleType("jax")
    jax.config = types.SimpleNamespace(jax_enable_x64=True, jax_default_matmul_precision="high")
    xla_bridge = types.ModuleType("jax._src.xla_bridge")
    xla_bridge._backends = {}
    monkeypatch.setitem(sys.modules, "jax", jax)
    monkeypatch.setitem(sys.modules, "jax._src.xla_bridge", xla_bridge)
    monkeypatch.delenv("XLA_FLAGS", raising=False)
    fields = runtime_snapshot(["jax"])["jax"]["fields"]
    assert fields["x64_enabled"] == {"status": "captured", "value": True}
    assert fields["default_matmul_precision"] == {"status": "captured", "value": "high"}
    assert fields["xla_flags"] == {"status": "captured", "value": None}
    assert fields["platform"] == {"status": "absent", "reason": "backend_not_initialised"}
    assert fields["device_kind"] == {"status": "absent", "reason": "backend_not_initialised"}


def test_jax_xla_flags_unset_is_captured_none_and_distinct_from_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    jax = types.ModuleType("jax")
    jax.config = types.SimpleNamespace(jax_enable_x64=False, jax_default_matmul_precision=None)
    xla_bridge = types.ModuleType("jax._src.xla_bridge")
    xla_bridge._backends = {"cpu": object()}
    jax.default_backend = lambda: "cpu"
    jax.devices = lambda: [types.SimpleNamespace(device_kind="cpu")]
    monkeypatch.setitem(sys.modules, "jax", jax)
    monkeypatch.setitem(sys.modules, "jax._src.xla_bridge", xla_bridge)

    monkeypatch.delenv("XLA_FLAGS", raising=False)
    with compared_call(side="ours", frameworks=["jax"]) as cc_unset:
        cc_unset.call(_double, 1)
    unset_rec = cc_unset.records[0]
    assert unset_rec["runtime"]["jax"]["fields"]["xla_flags"] == {"status": "captured", "value": None}
    assert unset_rec["runtime_complete"] is True

    monkeypatch.setenv("XLA_FLAGS", "")
    with compared_call(side="ours", frameworks=["jax"]) as cc_empty:
        cc_empty.call(_double, 1)
    empty_rec = cc_empty.records[0]
    assert empty_rec["runtime"]["jax"]["fields"]["xla_flags"] == {"status": "captured", "value": ""}
    assert empty_rec["runtime_complete"] is True
    assert unset_rec["runtime"] != empty_rec["runtime"]


def test_secret_in_xla_flags_is_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    jax = types.ModuleType("jax")
    jax.config = types.SimpleNamespace(jax_enable_x64=False, jax_default_matmul_precision=None)
    xla_bridge = types.ModuleType("jax._src.xla_bridge")
    xla_bridge._backends = {}
    monkeypatch.setitem(sys.modules, "jax", jax)
    monkeypatch.setitem(sys.modules, "jax._src.xla_bridge", xla_bridge)
    monkeypatch.setenv("XLA_FLAGS", "--token=sk-abcdefghijklmnop")
    fields = runtime_snapshot(["jax"])["jax"]["fields"]
    assert fields["xla_flags"] == {"status": "failed:secret_in_xla_flags"}


def test_invalid_declaration_is_refused() -> None:
    with pytest.raises(ValueError, match="frameworks"), compared_call(side="ours", frameworks=["tensorflow"]):
        pass
    with pytest.raises(ValueError, match="side"), compared_call(side="  "):
        pass


def test_array_digest_matches_cell_evidence_canonical_digest() -> None:
    arr = np.arange(6, dtype="<f8").reshape(2, 3)
    expected = canonical_array_digest(arr.dtype.str, arr.shape, arr.tobytes(order="C"))
    assert digest_value(arr) == hashlib.sha256(
        b'["array","' + expected.encode("ascii") + b'"]'
    ).hexdigest()


def test_digest_is_order_independent_for_mappings_and_exact_for_floats() -> None:
    assert digest_value({"a": 1, "b": 2}) == digest_value({"b": 2, "a": 1})
    assert digest_value(0.0) != digest_value(-0.0)
    assert digest_value(float("nan")) == digest_value(float("nan"))
    assert digest_value(True) != digest_value(1)


def test_generator_result_is_recorded_as_deferred_and_still_returned() -> None:
    def gen():
        yield 1

    with compared_call(side="ours", frameworks=["none"]) as cc:
        out = cc.call(lambda: gen())
    assert list(out) == [1]
    (rec,) = cc.records
    assert rec["outcome"] == "deferred"
    assert rec["output_sha256"] is None


def test_big_endian_array_digests_like_its_little_endian_values() -> None:
    values = np.arange(5, dtype="<f8")
    big = values.astype(">f8")
    assert digest_value(big) == digest_value(values)


def test_non_host_array_is_refused_not_copied() -> None:
    class DeviceLike:
        """Has dtype and shape and tobytes, but no host buffer: stands in for a device array."""

        dtype = np.dtype("<f4")
        shape = (2,)

        def tobytes(self, *_args, **_kwargs):  # pragma: no cover - must not be reached
            raise AssertionError("a device array must not be copied to the host")

    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(lambda: DeviceLike())
    (rec,) = cc.records
    assert rec["output_sha256"] == "failed:not_host_array"


def test_non_contiguous_host_array_is_digested_once() -> None:
    base = np.arange(12, dtype="<f8").reshape(3, 4)
    view = base[:, ::2]
    assert digest_value(view) == digest_value(np.ascontiguousarray(view))


def test_entry_path_under_home_collapses_to_tilde(monkeypatch: pytest.MonkeyPatch) -> None:
    home = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("HOME", str(home))
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(_double, 1)
    path = cc.records[0]["entry"]["file"]
    assert path.startswith("~/"), path
    assert str(home) not in path


def test_torch_warn_only_unavailable_on_pre_2_0_is_not_applicable_and_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _make_torch_stub()
    del stub.is_deterministic_algorithms_warn_only_enabled
    monkeypatch.setitem(sys.modules, "torch", stub)
    with compared_call(side="ours", frameworks=["torch"]) as cc:
        cc.call(_double, 1)
    (rec,) = cc.records
    fields = rec["runtime"]["torch"]["fields"]
    assert fields["deterministic_algorithms_warn_only"] == {
        "status": "not_applicable",
        "reason": "attr_unavailable",
    }
    assert rec["runtime_complete"] is True


def test_torch_fp32_precision_precedence_and_scoped_warning_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. PyTorch 2.9+ fp32_precision takes precedence over allow_tf32
    stub = _make_torch_stub(allow_tf32_matmul=True, allow_tf32_cudnn=True)
    stub.backends.cuda.matmul.fp32_precision = "ieee"
    stub.backends.cudnn.conv = types.SimpleNamespace(fp32_precision="highest")
    monkeypatch.setitem(sys.modules, "torch", stub)
    fields = runtime_snapshot(["torch"])["torch"]["fields"]
    assert fields["tf32_matmul"] == {"status": "captured", "value": False}
    assert fields["tf32_cudnn"] == {"status": "captured", "value": False}

    stub.backends.cuda.matmul.fp32_precision = "tf32"
    stub.backends.cudnn.fp32_precision = "tf32"
    fields_tf32 = runtime_snapshot(["torch"])["torch"]["fields"]
    assert fields_tf32["tf32_matmul"] == {"status": "captured", "value": True}
    assert fields_tf32["tf32_cudnn"] == {"status": "captured", "value": True}

    # 2. Fallback to allow_tf32 suppresses deprecation warning locally without mutating process filters
    class DeprecatedBackends:
        @property
        def allow_tf32(self) -> bool:
            warnings.warn("allow_tf32 is deprecated", UserWarning, stacklevel=2)
            return False

    stub2 = _make_torch_stub()
    stub2.backends = types.SimpleNamespace(
        cuda=types.SimpleNamespace(matmul=DeprecatedBackends()),
        cudnn=DeprecatedBackends(),
    )
    monkeypatch.setitem(sys.modules, "torch", stub2)
    filters_before = list(warnings.filters)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        snap = runtime_snapshot(["torch"])["torch"]["fields"]
    assert snap["tf32_matmul"] == {"status": "captured", "value": False}
    assert snap["tf32_cudnn"] == {"status": "captured", "value": False}
    assert caught == []
    assert list(warnings.filters) == filters_before


def test_torch_cuda_initialized_controls_device_kind_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    # False -> never queries current_device() or get_device_name()
    stub_cpu = _make_torch_stub(cuda_initialized=False)
    stub_cpu.cuda.current_device = lambda: (_ for _ in ()).throw(AssertionError("must not query cuda"))
    stub_cpu.cuda.get_device_name = lambda _i: (_ for _ in ()).throw(AssertionError("must not query cuda"))
    monkeypatch.setitem(sys.modules, "torch", stub_cpu)
    fields_cpu = runtime_snapshot(["torch"])["torch"]["fields"]
    assert fields_cpu["cuda_initialized"] == {"status": "captured", "value": False}
    assert fields_cpu["device_kind"] == {"status": "not_applicable", "reason": "cuda_not_initialised"}

    # True -> captures device name
    stub_gpu = _make_torch_stub(cuda_initialized=True, device_name="NVIDIA H200")
    monkeypatch.setitem(sys.modules, "torch", stub_gpu)
    fields_gpu = runtime_snapshot(["torch"])["torch"]["fields"]
    assert fields_gpu["cuda_initialized"] == {"status": "captured", "value": True}
    assert fields_gpu["device_kind"] == {"status": "captured", "value": "NVIDIA H200"}


def test_torch_default_dtype_guard_outer_wrapper_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _make_torch_stub(default_dtype="torch.float32")
    monkeypatch.setitem(sys.modules, "torch", stub)

    # Wrapping OUTSIDE compared_call captures torch.float64 and restores torch.float32 on exit
    with torch_default_dtype_guard(stub, "torch.float64"), compared_call(side="ours", frameworks=["torch"]) as cc:
        cc.call(_double, 1)
    assert stub.get_default_dtype() == "torch.float32"
    assert cc.records[0]["runtime"]["torch"]["fields"]["default_dtype"] == {
        "status": "captured",
        "value": "torch.float64",
    }

    # Wrapping INSIDE the called entry exits before runtime_snapshot runs -> captures torch.float32
    def inner_guarded(x: int) -> int:
        with torch_default_dtype_guard(stub, "torch.float64"):
            return x * 2

    with compared_call(side="ours", frameworks=["torch"]) as cc_inner:
        cc_inner.call(inner_guarded, 1)
    assert cc_inner.records[0]["runtime"]["torch"]["fields"]["default_dtype"] == {
        "status": "captured",
        "value": "torch.float32",
    }


def test_jax_default_device_capture_without_backend_init(monkeypatch: pytest.MonkeyPatch) -> None:
    jax = types.ModuleType("jax")
    jax.config = types.SimpleNamespace(
        jax_enable_x64=False,
        jax_default_matmul_precision="highest",
        jax_default_device=types.SimpleNamespace(platform="cpu"),
    )
    xla_bridge = types.ModuleType("jax._src.xla_bridge")
    xla_bridge._backends = {}
    monkeypatch.setitem(sys.modules, "jax", jax)
    monkeypatch.setitem(sys.modules, "jax._src.xla_bridge", xla_bridge)
    fields = runtime_snapshot(["jax"])["jax"]["fields"]
    assert fields["default_device"] == {"status": "captured", "value": "cpu"}
    assert fields["platform"] == {"status": "absent", "reason": "backend_not_initialised"}


def test_real_torch_runtime_snapshot_when_installed() -> None:
    from bathos.parity.compared_call import _RUNTIME_FIELDS

    torch = pytest.importorskip("torch")
    with torch_default_dtype_guard(torch, torch.float64), compared_call(side="ours", frameworks=["torch"]) as cc:
        cc.call(_double, 1)
    (rec,) = cc.records
    torch_block = rec["runtime"]["torch"]
    assert torch_block["status"] == "captured"
    assert torch_block["attribute_names"] == "verified_against_real_torch"
    fields = torch_block["fields"]
    assert set(fields) == set(_RUNTIME_FIELDS["torch"])
    assert fields["default_dtype"] == {"status": "captured", "value": "torch.float64"}
    assert fields["deterministic_algorithms"]["status"] == "captured"
    assert fields["deterministic_algorithms_warn_only"]["status"] == "captured"
    assert fields["tf32_matmul"]["status"] == "captured"
    assert fields["tf32_cudnn"]["status"] == "captured"
    assert fields["cuda_initialized"]["status"] == "captured"
    assert rec["runtime_complete"] is True


def test_callable_instance_resolves_class_defining_file() -> None:
    class _CallableInstance:
        def __call__(self, x: int) -> int:
            return x + 1

    inst = _CallableInstance()
    with compared_call(side="ours", frameworks=["none"]) as cc:
        assert cc.call(inst, 4) == 5
    (rec,) = cc.records
    assert rec["entry"]["file_sha256"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    assert rec["entry"]["qualname"].endswith("_CallableInstance")
