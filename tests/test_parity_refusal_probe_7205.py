"""Tests for Backlog #7205: out-of-range refusal probe & pure-AST silent clamping detector."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from bathos.cli_cyclopts import app
from bathos.parity.refusal_probe import (
    PARITY_SILENT_CLAMPING_CODE,
    RefusalProbeCase,
    check_declaration_parameter_clamping,
    detect_silent_clamping_in_source,
    run_out_of_range_refusal_probe,
    scan_file_for_silent_clamping,
    verify_verbatim_parameter_forwarding,
)
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_judgements import render_test_declaration

runner = CyclopticRunner()


class TestASTSilentClampingDetector:
    def test_flags_min_max_np_jnp_torch_and_method_clamps_on_parameters(self) -> None:
        src = """
import numpy as np
import jax.numpy as jnp
import torch

def run_bench(BREP_BENCH_PARAMS, radius):
    r = float(BREP_BENCH_PARAMS["radius"])
    r = max(0.01, min(10.0, r))
    a = np.clip(radius, 0.0, 1.0)
    b = jnp.clip(radius, 0.0, 1.0)
    c = torch.clamp(radius, min=0.0, max=1.0)
    d = radius.clamp_(0.0, 1.0)
    return r, a, b, c, d
"""
        findings = detect_silent_clamping_in_source(
            src,
            parameter_names=("BREP_BENCH_PARAMS", "radius"),
            entrypoint_names=("run_bench",),
        )
        callees = {f.callee for f in findings}
        assert "max" in callees
        assert "min" in callees
        assert "numpy.clip" in callees
        assert "jax.numpy.clip" in callees
        assert "torch.clamp" in callees
        assert ".clamp_" in callees
        assert all(f.function_name == "run_bench" for f in findings)

    def test_does_not_import_target_modules_or_ml_backends(self) -> None:
        src = """
import nonexistent_c_ext_that_would_fail_import
import torch

def kernel(eps):
    return torch.clamp(eps, 1e-6, 1.0)
"""
        before_modules = set(sys.modules)
        findings = detect_silent_clamping_in_source(src, parameter_names=("eps",))
        assert len(findings) == 1
        assert "nonexistent_c_ext_that_would_fail_import" not in sys.modules
        assert set(sys.modules) == before_modules

    def test_allows_single_arg_reductions_and_fail_closed_validation(self) -> None:
        src = """
def run_bench(BREP_BENCH_PARAMS, scores):
    radius = BREP_BENCH_PARAMS["radius"]
    if radius <= 0.0:
        raise ValueError(f"radius must be > 0, got {radius}")
    peak = max(scores)
    trough = min(scores)
    return radius, peak, trough
"""
        findings = detect_silent_clamping_in_source(
            src,
            parameter_names=("BREP_BENCH_PARAMS",),
            entrypoint_names=("run_bench",),
        )
        assert findings == []

    def test_ignores_unrelated_local_min_max_when_parameter_names_scoped(self) -> None:
        src = """
def run_bench(BREP_BENCH_PARAMS):
    retry_budget = max(1, 3)
    return BREP_BENCH_PARAMS["n"], retry_budget
"""
        findings = detect_silent_clamping_in_source(
            src,
            parameter_names=("BREP_BENCH_PARAMS",),
            entrypoint_names=("run_bench",),
        )
        assert findings == []

    def test_scan_file_and_declaration_integration_plus_cli(self, tmp_path: Path) -> None:
        impl_dir = tmp_path / "src" / "impl"
        impl_dir.mkdir(parents=True)
        bad_py = impl_dir / "bench.py"
        bad_py.write_text(
            "def eval_kernel(x):\n    return max(0.0, x)\n",
            encoding="utf-8",
        )
        assert len(scan_file_for_silent_clamping(bad_py)) == 1

        decl_text = render_test_declaration("probe-clamp-v1").replace(
            "third_party = false",
            'third_party = false\npaths = ["src/impl"]',
        )
        decl_path = tmp_path / "probe-clamp-v1.parity.bth.toml"
        decl_path.write_text(decl_text, encoding="utf-8")

        import tomllib

        decl_data = tomllib.loads(decl_text)
        issues = check_declaration_parameter_clamping(decl_data, repo_root=tmp_path)
        assert len(issues) == 1
        assert issues[0].code == PARITY_SILENT_CLAMPING_CODE

        # Default `bth parity validate` stays backward-compatible unless `--check-clamping` is passed
        res_default = runner.invoke(app, ["parity", "validate", str(decl_path), "--json"])
        assert res_default.exit_code == 0, res_default.output

        res_checked = runner.invoke(
            app, ["parity", "validate", str(decl_path), "--check-clamping", "--json"]
        )
        assert res_checked.exit_code == 1
        payload = json.loads(res_checked.output)
        assert payload["ok"] is False
        assert any(i["code"] == PARITY_SILENT_CLAMPING_CODE for i in payload["issues"])


class TestOutOfRangeRefusalProbe:
    def test_passes_when_harness_fails_closed_and_forwards_verbatim(self) -> None:
        seen: list[dict[str, Any]] = []

        def strict_harness(params: dict[str, Any]) -> float:
            seen.append(dict(params))
            if params["radius"] <= 0.0:
                raise ValueError("out-of-range geometry: radius must be > 0")
            if params["n_segments"] < 3:
                raise ValueError("out-of-range geometry: n_segments must be >= 3")
            return float(params["radius"]) * int(params["n_segments"])

        baseline = {"radius": 1.5, "n_segments": 8}
        ok_fwd, msg_fwd = verify_verbatim_parameter_forwarding(
            strict_harness,
            {"radius": -0.25, "n_segments": 8},
            spy_reader=lambda: seen[-1],
        )
        assert ok_fwd, msg_fwd

        report = run_out_of_range_refusal_probe(
            strict_harness,
            cases=[
                RefusalProbeCase(
                    name="negative_radius",
                    params={"radius": -1.0, "n_segments": 8},
                    expected_message_pattern=r"radius",
                ),
                RefusalProbeCase(
                    name="degenerate_segments",
                    params={"radius": 1.0, "n_segments": 1},
                    expected_message_pattern=r"n_segments",
                ),
            ],
            baseline_params=baseline,
        )
        assert report.ok is True
        assert report.baseline_ok is True
        assert len(report.cases) == 2
        assert all(c.passed and c.refused for c in report.cases)

    def test_fails_when_harness_silently_clamps_out_of_range_input(self, tmp_path: Path) -> None:
        observed: dict[str, Any] = {}

        def clamping_wrapper(params: dict[str, Any]) -> float:
            clamped = max(1e-3, float(params["radius"]))
            observed["radius"] = clamped
            return clamped * 2.0

        ok_fwd, msg_fwd = verify_verbatim_parameter_forwarding(
            clamping_wrapper,
            {"radius": -5.0},
            spy_reader=lambda: observed,
        )
        assert ok_fwd is False
        assert "modified in transit" in msg_fwd

        src_file = tmp_path / "clamping_harness.py"
        src_file.write_text(
            "def clamping_wrapper(params):\n    return max(1e-3, float(params['radius']))\n",
            encoding="utf-8",
        )
        report = run_out_of_range_refusal_probe(
            clamping_wrapper,
            cases=[
                RefusalProbeCase(name="negative_radius", params={"radius": -5.0}),
            ],
            source_files=[src_file],
            parameter_names=("params",),
        )
        assert report.ok is False
        assert report.cases[0].passed is False
        assert report.cases[0].refused is False
        assert report.verbatim_forwarding_ok is False
        assert len(report.clamping_findings) == 1
        assert report.to_dict()["ok"] is False

    def test_signature_mismatch_type_error_is_not_classified_as_refusal(self) -> None:
        def wrong_arity_harness(radius: float, missing_required: float) -> float:
            return radius + missing_required

        report = run_out_of_range_refusal_probe(
            wrong_arity_harness,
            cases=[
                RefusalProbeCase(name="wrong_kw", params={"radius": -1.0, "n_segments": 8}),
            ],
        )
        assert report.ok is False
        assert report.verbatim_forwarding_ok is False
        assert len(report.cases) == 1
        assert report.cases[0].passed is False
        assert report.cases[0].refused is False
        assert "signature mismatch" in report.cases[0].reason

        def single_arg_harness(expected_only_this: float) -> float:
            return expected_only_this

        report_kw = run_out_of_range_refusal_probe(
            single_arg_harness,
            cases=[RefusalProbeCase(name="wrong_kw_explicit", params={"radius": -1.0})],
            call_mode="kwargs",
        )
        assert report_kw.ok is False
        assert report_kw.cases[0].refused is False
        assert "signature mismatch" in report_kw.cases[0].reason

    def test_clamp_min_max_methods_and_branch_taint_merging(self) -> None:
        src = """
def kernel(params, flag):
    if flag:
        val = params["r"]
    else:
        val = 1.0
    a = val.clamp_min(0.0)
    b = val.clamp_max_(1.0)
    return a, b
"""
        findings = detect_silent_clamping_in_source(
            src,
            parameter_names=("params",),
            entrypoint_names=("kernel",),
        )
        callees = {f.callee for f in findings}
        assert ".clamp_min" in callees
        assert ".clamp_max_" in callees

    def test_nested_declaration_catches_helper_module_clamping_via_cli(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        impl_dir = tmp_path / "src" / "impl"
        impl_dir.mkdir(parents=True)
        (impl_dir / "helpers.py").write_text(
            "def clamp_radius(r):\n    return max(0.01, r)\n",
            encoding="utf-8",
        )
        (impl_dir / "api.py").write_text(
            "from .helpers import clamp_radius\n\n"
            "def run_bench(radius):\n"
            "    return clamp_radius(radius)\n",
            encoding="utf-8",
        )

        decl_dir = tmp_path / "parity" / "sub"
        decl_dir.mkdir(parents=True)
        decl_text = (
            render_test_declaration("nested-clamp-v1")
            .replace("third_party = false", 'third_party = false\npaths = ["src/impl"]')
            .replace(
                'id = "main"',
                'id = "main"\nimplementation_seam = "src/impl/api.py:run_bench"',
            )
        )
        decl_path = decl_dir / "rec.parity.bth.toml"
        decl_path.write_text(decl_text, encoding="utf-8")

        res = runner.invoke(
            app, ["parity", "validate", str(decl_path), "--check-clamping", "--json"]
        )
        assert res.exit_code == 1, res.output
        payload = json.loads(res.output)
        assert payload["ok"] is False
        assert any(
            i["code"] == PARITY_SILENT_CLAMPING_CODE and "helpers.py" in i["path"]
            for i in payload["issues"]
        ), payload

        # Non-existent [implementation].paths must fail rather than silent false pass
        missing_decl = decl_dir / "missing.parity.bth.toml"
        missing_decl.write_text(
            decl_text.replace('paths = ["src/impl"]', 'paths = ["src/does_not_exist"]'),
            encoding="utf-8",
        )
        res_missing = runner.invoke(
            app, ["parity", "validate", str(missing_decl), "--check-clamping", "--json"]
        )
        assert res_missing.exit_code == 1
        missing_payload = json.loads(res_missing.output)
        assert any(i["code"] == PARITY_SILENT_CLAMPING_CODE for i in missing_payload["issues"])
