"""WP13 tests and negative controls for bathos.adapters.torch_env and compared_call plugin wiring."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bathos.adapters.torch_env import capture_compared_call_env, capture_env
from bathos.env_capture import _screen_plugins
from bathos.parity.compared_call import (
    COMPARED_CALL_ENV_ENTRY_POINT_GROUP,
    compared_call,
    discover_compared_call_env_plugins,
    runtime_snapshot,
)
from tests.test_import_contracts_wp27 import find_forbidden_imports

ROOT = Path(__file__).resolve().parents[1]


def _assert_bathos_plugin_shape(payload: dict) -> None:
    assert isinstance(payload, dict)
    valid_statuses = {"captured", "absent", "not_applicable"}
    for key, entry in payload.items():
        assert isinstance(key, str)
        assert isinstance(entry, dict)
        assert "value" in entry
        status = entry.get("status")
        assert isinstance(status, str)
        assert status in valid_statuses or status.startswith("failed:")
        json.dumps(entry["value"])


def _make_torch_stub(
    *,
    version: str = "2.10.0+cu128",
    cuda_version: str | None = "12.8",
    cudnn_version: int | None = 90800,
    deterministic: bool = True,
    warn_only: bool = False,
    allow_tf32_matmul: bool = False,
    allow_tf32_cudnn: bool = False,
    default_dtype: str = "torch.float32",
    cuda_initialized: bool = False,
    device_names: list[str] | None = None,
    cudnn_deterministic: bool = True,
    cudnn_benchmark: bool = False,
    num_threads: int = 8,
) -> SimpleNamespace:
    names = device_names if device_names is not None else ["NVIDIA H200"]
    cuda_ns = SimpleNamespace(
        is_initialized=lambda: cuda_initialized,
        current_device=lambda: 0,
        device_count=lambda: len(names),
        get_device_name=lambda idx: names[idx],
    )
    return SimpleNamespace(
        __version__=version,
        version=SimpleNamespace(cuda=cuda_version),
        are_deterministic_algorithms_enabled=lambda: deterministic,
        is_deterministic_algorithms_warn_only_enabled=lambda: warn_only,
        get_default_dtype=lambda: default_dtype,
        get_num_threads=lambda: num_threads,
        backends=SimpleNamespace(
            cuda=SimpleNamespace(matmul=SimpleNamespace(allow_tf32=allow_tf32_matmul)),
            cudnn=SimpleNamespace(
                allow_tf32=allow_tf32_cudnn,
                version=lambda: cudnn_version,
                deterministic=cudnn_deterministic,
                benchmark=cudnn_benchmark,
            ),
        ),
        cuda=cuda_ns,
    )


def test_torch_env_entry_points_registered_in_pyproject_and_resolvable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ep_tables = pyproject["project"]["entry-points"]
    assert ep_tables["bathos.env_capture"]["torch"] == "bathos.adapters.torch_env:capture_env"
    assert (
        ep_tables["bathos.compared_call_env"]["torch"]
        == "bathos.adapters.torch_env:capture_compared_call_env"
    )

    for group, expected_fn in (
        ("bathos.env_capture", capture_env),
        ("bathos.compared_call_env", capture_compared_call_env),
    ):
        eps = [ep for ep in importlib.metadata.entry_points(group=group) if ep.name == "torch"]
        if not eps:
            dist_info = tmp_path / "bathos_wp13_test-0.0.0.dist-info"
            dist_info.mkdir(exist_ok=True)
            (dist_info / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: bathos-wp13-test\nVersion: 0.0.0\n",
                encoding="utf-8",
            )
            (dist_info / "entry_points.txt").write_text(
                "[bathos.env_capture]\n"
                f"torch = {ep_tables['bathos.env_capture']['torch']}\n"
                "[bathos.compared_call_env]\n"
                f"torch = {ep_tables['bathos.compared_call_env']['torch']}\n",
                encoding="utf-8",
            )
            monkeypatch.syspath_prepend(str(tmp_path))
            eps = [ep for ep in importlib.metadata.entry_points(group=group) if ep.name == "torch"]
        assert len(eps) >= 1
        assert eps[0].load() is expected_fn


def test_torch_env_has_zero_forbidden_static_or_dynamic_imports() -> None:
    assert find_forbidden_imports(ROOT / "src" / "bathos") == []


def test_capture_env_does_not_import_torch_or_initialize_cuda_subprocess() -> None:
    script = """
import json
import sys
import time
from bathos.adapters.torch_env import capture_env

assert "torch" not in sys.modules
t0 = time.monotonic()
res = capture_env()
elapsed = time.monotonic() - t0
assert elapsed < 10.0, f"capture_env took {elapsed:.2f}s"
assert "torch" not in sys.modules, "capture_env imported torch"
print(json.dumps(res))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    res = json.loads(proc.stdout)
    _assert_bathos_plugin_shape(res)
    screened = _screen_plugins({"torch": {"status": "captured", "fields": res}})
    assert screened["torch"]["status"] == "captured"
    assert res["torch_backend"]["status"] == "not_applicable"
    assert res["device_kinds"]["status"] == "not_applicable"
    assert res["torch_version"]["status"] in {"captured", "not_applicable"}


def test_capture_env_does_not_call_cuda_device_queries_when_uninitialized() -> None:
    stub = _make_torch_stub(cuda_initialized=False)
    stub.cuda.current_device = lambda: (_ for _ in ()).throw(AssertionError("must not query cuda"))
    stub.cuda.device_count = lambda: (_ for _ in ()).throw(AssertionError("must not query cuda"))
    stub.cuda.get_device_name = lambda _i: (_ for _ in ()).throw(
        AssertionError("must not query cuda")
    )
    with patch.dict(sys.modules, {"torch": stub}):
        t0 = time.monotonic()
        res = capture_env()
        assert time.monotonic() - t0 < 10.0
    _assert_bathos_plugin_shape(res)
    assert res["cuda_initialized"] == {"status": "captured", "value": False}
    assert res["torch_backend"]["status"] == "not_applicable"
    assert res["torch_backend"]["reason"] == "cuda_not_initialised"
    assert res["device_kinds"] == {
        "status": "not_applicable",
        "value": None,
        "reason": "cuda_not_initialised",
    }


def test_nc_torch_absent_returns_not_applicable_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_version = importlib.metadata.version

    def _no_torch_version(name: str) -> str:
        if name == "torch":
            raise importlib.metadata.PackageNotFoundError("torch")
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", _no_torch_version)
    with patch.dict(sys.modules, {"torch": None}):
        res = capture_env()
    _assert_bathos_plugin_shape(res)
    for key in ("torch_version", "cuda_version", "cudnn_version", "torch_backend", "device_kinds"):
        assert res[key] == {
            "status": "not_applicable",
            "value": None,
            "reason": "torch_absent",
        }


def test_capture_env_never_raises_on_internal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import bathos.adapters.torch_env as mod

    monkeypatch.setattr(
        mod,
        "_torch_install_state",
        lambda: (_ for _ in ()).throw(RuntimeError("probe boom")),
    )
    res = capture_env()
    _assert_bathos_plugin_shape(res)
    assert res["torch_backend"]["status"] == "failed:RuntimeError"
    assert res["device_kinds"]["status"] == "failed:RuntimeError"


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("NVIDIA GH200 480GB", "gh200_480gb"),
        ("GH200", "gh200"),
        ("NVIDIA GH200", "gh200"),
        ("NVIDIA H200", "h200"),
        ("NVIDIA RTX PRO 6000 Blackwell", "rtx_pro_6000_blackwell"),
    ],
)
def test_capture_compared_call_env_normalizes_gpu_device_kind_never_collapsing_gh200(
    raw_name: str,
    expected: str,
) -> None:
    stub = _make_torch_stub(
        cuda_initialized=True,
        device_names=[raw_name, "NVIDIA H200"],
        deterministic=True,
        warn_only=True,
        allow_tf32_matmul=False,
        allow_tf32_cudnn=True,
        default_dtype="torch.float64",
    )
    with patch.dict(sys.modules, {"torch": stub}):
        res = capture_compared_call_env()

    _assert_bathos_plugin_shape(res)
    assert res["default_dtype"] == {"status": "captured", "value": "torch.float64"}
    assert res["deterministic_algorithms"] == {"status": "captured", "value": True}
    assert res["deterministic_algorithms_warn_only"] == {"status": "captured", "value": True}
    assert res["tf32_matmul"] == {"status": "captured", "value": False}
    assert res["tf32_cudnn"] == {"status": "captured", "value": True}
    assert res["cuda_initialized"] == {"status": "captured", "value": True}
    assert res["device_kind"] == {"status": "captured", "value": expected}
    assert res["raw_device_kind"] == {"status": "captured", "value": raw_name}
    assert res["device_kinds"] == {"status": "captured", "value": [expected, "h200"]}
    assert res["device_names"] == {"status": "captured", "value": [raw_name, "NVIDIA H200"]}
    if "gh200" in raw_name.lower():
        assert res["device_kind"]["value"].startswith("gh200")
        assert res["device_kind"]["value"] != "h200"


def test_capture_compared_call_env_when_torch_not_loaded_and_error() -> None:
    with patch.dict(sys.modules, {"torch": None}):
        absent = capture_compared_call_env()
    _assert_bathos_plugin_shape(absent)
    assert absent["torch_backend"]["status"] == "not_applicable"
    assert absent["device_kind"]["status"] == "not_applicable"
    assert absent["device_kinds"]["status"] == "not_applicable"

    broken = SimpleNamespace(
        __version__="2.10.0",
        cuda=SimpleNamespace(
            is_initialized=lambda: True,
            current_device=lambda: 0,
            device_count=lambda: 1,
            get_device_name=lambda _i: (_ for _ in ()).throw(RuntimeError("cuda query failed")),
        ),
    )
    with patch.dict(sys.modules, {"torch": broken}):
        failed = capture_compared_call_env()
    _assert_bathos_plugin_shape(failed)
    assert failed["torch_backend"]["status"] == "failed:RuntimeError"
    assert failed["device_kind"]["status"] == "failed:RuntimeError"


def test_compared_call_discovers_and_invokes_plugins_preserving_core_and_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "cc_plugins_mod.py").write_text(
        "def ok_plugin():\n"
        "    return {'extra_flag': {'status': 'captured', 'value': 'ok_val'}}\n"
        "def failing_plugin():\n"
        "    raise RuntimeError('plugin exploded')\n"
        "def bad_shape_plugin():\n"
        "    return 'not-a-mapping'\n"
        "def secret_plugin():\n"
        "    return {\n"
        "        'api_token': {'status': 'captured', 'value': 'plain'},\n"
        "        'part_a': {'status': 'captured', 'value': 'ghp_1234567890'},\n"
        "        'part_b': {'status': 'captured', 'value': 'abcdefghij'},\n"
        "    }\n",
        encoding="utf-8",
    )
    has_torch_ep = any(ep.name == "torch" for ep in discover_compared_call_env_plugins())
    torch_ep_line = (
        ""
        if has_torch_ep
        else "torch = bathos.adapters.torch_env:capture_compared_call_env\n"
    )
    dist = site / "cc_plugins-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: cc-plugins\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text(
        f"[{COMPARED_CALL_ENV_ENTRY_POINT_GROUP}]\n"
        f"{torch_ep_line}"
        "z_ok = cc_plugins_mod:ok_plugin\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site))

    stub = _make_torch_stub(cuda_initialized=True, device_names=["NVIDIA GH200 480GB"])
    monkeypatch.setitem(sys.modules, "torch", stub)

    eps = discover_compared_call_env_plugins()
    assert [ep.name for ep in eps] == ["torch", "z_ok"]

    with compared_call(side="ours", frameworks=["torch"]) as cc:
        assert cc.call(lambda x: x + 1, 41) == 42

    (rec,) = cc.records
    assert rec["outcome"] == "returned"
    # Core runtime['torch'] is untouched and unmasked!
    assert rec["runtime"]["torch"]["fields"]["device_kind"] == {
        "status": "captured",
        "value": "NVIDIA GH200 480GB",
    }
    assert rec["runtime"]["plugin:torch"]["status"] == "captured"
    assert rec["runtime"]["plugin:torch"]["fields"]["device_kind"] == {
        "status": "captured",
        "value": "gh200_480gb",
    }
    assert rec["runtime"]["plugin:z_ok"]["fields"]["extra_flag"] == {
        "status": "captured",
        "value": "ok_val",
    }
    assert rec["runtime_complete"] is True

    # Now add failing, bad-shape, and secret-leaking plugins: core capture stays intact,
    # wrapped call succeeds, secrets never appear in output, and runtime_complete becomes False.
    (dist / "entry_points.txt").write_text(
        f"[{COMPARED_CALL_ENV_ENTRY_POINT_GROUP}]\n"
        "bad = cc_plugins_mod:bad_shape_plugin\n"
        "boom = cc_plugins_mod:failing_plugin\n"
        "leak = cc_plugins_mod:secret_plugin\n"
        f"{torch_ep_line}",
        encoding="utf-8",
    )
    importlib.invalidate_caches()
    snap = runtime_snapshot(["torch"])
    assert snap["torch"]["fields"]["device_kind"]["value"] == "NVIDIA GH200 480GB"
    assert snap["plugin:boom"]["status"] == "failed:plugin_raised:RuntimeError"
    assert snap["plugin:bad"]["status"] == "failed:plugin_bad_return"
    assert snap["plugin:leak"]["fields"]["api_token"] == {"status": "failed:secret_in_api_token"}
    assert snap["plugin:leak"]["fields"]["part_a"] == {"status": "failed:secret_in_part_a"}
    assert "ghp_1234567890" not in json.dumps(snap)

    with compared_call(side="ours", frameworks=["torch"]) as cc_bad:
        assert cc_bad.call(lambda x: x * 2, 3) == 6
    assert cc_bad.records[0]["outcome"] == "returned"
    assert cc_bad.records[0]["runtime_complete"] is False


def test_env_capture_runs_torch_env_plugin_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bathos.env_capture import capture_env as run_static_capture

    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    site = tmp_path / "site"
    site.mkdir()
    dist = site / "bathos_torch_plugin-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: bathos-torch-plugin\nVersion: 1.0\n"
    )
    (dist / "entry_points.txt").write_text(
        "[bathos.env_capture]\ntorch = bathos.adapters.torch_env:capture_env\n",
        encoding="utf-8",
    )
    script = tmp_path / "noop.py"
    script.write_text("pass\n", encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{site}{os.pathsep}{ROOT / 'src'}"

    cap = run_static_capture(
        argv=[sys.executable, str(script)],
        cwd=tmp_path,
        git=None,
        lock_sha256=None,
        environ=env,
    )
    torch_plugin = cap.blob["plugins"]["plugins"]["torch"]
    assert torch_plugin["status"] == "captured"
    fields = torch_plugin["fields"]
    assert fields["torch_backend"]["status"] == "not_applicable"
    assert fields["device_kinds"]["status"] == "not_applicable"
    assert fields["torch_version"]["status"] in {"captured", "not_applicable"}


def test_compared_call_with_torch_stub_and_missing_torch_dist_stays_runtime_complete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CI without bathos[torch]: stub without __version__ + PackageNotFoundError must stay complete."""
    site = tmp_path / "site"
    site.mkdir()
    (site / "opt_absent_mod.py").write_text(
        "def opt_plugin():\n    return {'opt_field': {'status': 'absent', 'value': None}}\n",
        encoding="utf-8",
    )
    dist = site / "torch_env_ci_test-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: torch-env-ci-test\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text(
        f"[{COMPARED_CALL_ENV_ENTRY_POINT_GROUP}]\n"
        "opt = opt_absent_mod:opt_plugin\n"
        "torch = bathos.adapters.torch_env:capture_compared_call_env\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site))

    stub = _make_torch_stub(cuda_initialized=False)
    del stub.__version__
    monkeypatch.setitem(sys.modules, "torch", stub)

    real_version = importlib.metadata.version

    def _no_torch_version(name: str) -> str:
        if name == "torch":
            raise importlib.metadata.PackageNotFoundError("torch")
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", _no_torch_version)

    direct = capture_compared_call_env()
    assert direct["torch_version"] == {
        "status": "not_applicable",
        "value": None,
        "reason": "torch_version_unavailable",
    }

    with compared_call(side="ours", frameworks=["torch"]) as cc:
        assert cc.call(lambda x: x + 1, 9) == 10

    (rec,) = cc.records
    assert rec["runtime"]["torch"]["status"] == "captured"
    assert rec["runtime"]["plugin:torch"]["fields"]["torch_version"] == {
        "status": "not_applicable",
        "value": None,
        "reason": "torch_version_unavailable",
    }
    assert rec["runtime"]["plugin:opt"]["fields"]["opt_field"]["status"] == "absent"
    assert rec["runtime_complete"] is True
