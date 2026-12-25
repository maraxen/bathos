"""Tests for Debt #4024: anti-dilution diagnostics, seams AST fixes, and decomposition advisories."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.invariants.config import InvariantsConfig
from bathos.invariants.seams import derive_seams, propose_orthogonal_axes
from bathos.linter import check_anti_dilution_and_decomposition
from bathos.runner import run_script
from bathos.sidecar import parse_sidecar
from bathos.validate import compute_anti_dilution_diagnostics, validate_sidecar


def test_seams_captures_relative_imports_ast_import_and_deferred_imports(tmp_path: Path) -> None:
    pkg = tmp_path / "my_pkg"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    other = tmp_path / "other_pkg"
    other.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (sub / "local_cfg.py").write_text("class LocalConfig: pass\n", encoding="utf-8")
    (other / "__init__.py").write_text("", encoding="utf-8")
    (other / "net.py").write_text("class NetOptions: pass\n", encoding="utf-8")

    (sub / "worker.py").write_text(
        textwrap.dedent("""
            from . import local_cfg
            from ..other_pkg import net
            import ext_pkg.scheduler as sched_mod

            def run_step() -> None:
                from other_pkg.net import NetOptions
                _ = (local_cfg, net, sched_mod, NetOptions)
        """),
        encoding="utf-8",
    )

    cfg = InvariantsConfig(
        target_package="my_pkg", target_source_root=tmp_path, max_seams_threshold=50
    )
    seams = derive_seams(cfg)
    symbols = {p[0] for s in seams for p in s["member_pairs"]}
    assert "local_cfg" in symbols
    assert "net" in symbols
    assert "ext_pkg.scheduler" in symbols
    assert "NetOptions" in symbols

    axes = propose_orthogonal_axes(tmp_path, target_package="my_pkg")
    assert axes
    assert any(a["axis"] == "ext_pkg.scheduler" for a in axes)


def test_anti_dilution_diagnostics_without_result_schema_boilerplate(tmp_path: Path) -> None:
    sc_path = tmp_path / "comp.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
            [experiment]
            hypothesis = "Composite benchmark does not hide diluted sub-components"

            [factors.declared_levels]
            length_bin = ["short", "long"]
            dtype = ["fp32", "bf16"]

            [excluded_levels]
            "per_component.exempt_const" = "deliberately pinned baseline scalar"

            [outcomes.pass]
            condition = "score > 0.5"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "score <= 0.5"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            score = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    val = validate_sidecar(sc, sc_path)
    assert val.ok, val.errors

    diag = compute_anti_dilution_diagnostics(
        {
            "score": 0.9,
            "n_units": 20,
            "n_units_informative": 4,
            "per_component": {
                "active_head": {"values": [0.1, 0.4, 0.8]},
                "collapsed_head": {"values": [0.0, 0.0, 0.0]},
                "exempt_const": {"values": [1.0, 1.0, 1.0]},
                "pinned_const": {"values": [2.0, 2.0, 2.0], "allow_constant": True},
            },
        },
        sidecar=sc,
        probe_records=[
            {"probe_id": "p1", "metrics": {"grad_norm": 0.0}},
            {"probe_id": "p2", "metrics": {"grad_norm": 0.0}},
        ],
    )
    assert diag["dilution_ratio"] == 0.2
    assert diag["dilution_status"] == "diluted"
    assert "collapsed_head" in diag["degenerate_components"]
    assert "probe_metric:grad_norm" in diag["degenerate_components"]
    assert diag["component_nondegeneracy"]["exempt_const"] == "exempt"
    assert diag["component_nondegeneracy"]["pinned_const"] == "exempt"
    assert diag["component_nondegeneracy"]["active_head"] == "nondegenerate"


@pytest.mark.usefixtures(
    "no_remote_repo"
)  # the sidecar stage is invalid, so it gates as validation (#4272)
def test_runner_records_anti_dilution_and_linter_advises_on_composite_sidecar(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".bth.toml").write_text(
        f'[project]\nslug = "dilute"\nroot = "{tmp_path}"\n', encoding="utf-8"
    )
    src_pkg = tmp_path / "src" / "demo_pkg"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "runner_impl.py").write_text(
        textwrap.dedent("""
            from ext_cfg import ModelConfig
            from ext_data import TokenAlphabet
            _ = (ModelConfig, TokenAlphabet)
        """),
        encoding="utf-8",
    )

    exp_dir = tmp_path / "scripts" / "explore"
    exp_dir.mkdir(parents=True)
    script = exp_dir / "comp_exp.py"
    script.write_text(
        textwrap.dedent("""
            import json, os
            payload = {
                "score": 0.85,
                "n_units": 10,
                "n_units_informative": 2,
                "per_component": {"encoder": {"values": [1.0, 1.0, 1.0]}},
            }
            with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
                json.dump(payload, f)
        """),
        encoding="utf-8",
    )
    (exp_dir / "comp_exp.bth.toml").write_text(
        textwrap.dedent("""
            [experiment]
            hypothesis = "Composite experiment emits runtime dilution metrics"
            stage_name = "legacy"

            [factors.declared_levels]
            length_bin = ["short", "long"]
            precision = ["fp32", "bf16"]

            [outcomes.pass]
            condition = "score > 0.5"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "score <= 0.5"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            score = "float"
        """),
        encoding="utf-8",
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="dilute",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "dilution_ratio=20.0%" in err
    assert "encoder" in err

    runs = read_runs(cat)
    assert len(runs) == 1
    meta = json.loads(runs[0].metadata)
    assert meta["anti_dilution"]["dilution_ratio"] == 0.2
    assert meta["anti_dilution"]["dilution_status"] == "diluted"
    assert "encoder" in meta["anti_dilution"]["degenerate_components"]

    issues = check_anti_dilution_and_decomposition(tmp_path)
    issue_codes = {i.issue for i in issues}
    assert "anti_dilution_decomposition_advisory" in issue_codes
    assert "orthogonal_seam_decomposition_advisory" in issue_codes


def test_seams_handles_non_utf8_and_linter_respects_per_factor(tmp_path: Path) -> None:
    (tmp_path / ".bth.toml").write_text(
        f'[project]\nslug = "nonutf8"\nroot = "{tmp_path}"\n', encoding="utf-8"
    )
    src_pkg = tmp_path / "src" / "pkg"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "bad_bytes.py").write_bytes(b"\xff\xfe\x00\x00")
    (src_pkg / "good.py").write_text(
        "from ext_cfg import ModelConfig\nfrom ext_data import TokenAlphabet\n_ = (ModelConfig, TokenAlphabet)\n",
        encoding="utf-8",
    )

    assert propose_orthogonal_axes(src_pkg) == []

    # Valid UTF-8 dir with per_<factor> in result_schema suppresses orthogonal_seam_decomposition_advisory
    (src_pkg / "bad_bytes.py").unlink()
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    (exp_dir / "decomposed.bth.toml").write_text(
        textwrap.dedent("""
            [experiment]
            hypothesis = "Already decomposed by factor"
            stage_name = "exploration"

            [factors.declared_levels]
            length_bin = ["short", "long"]
            precision = ["fp32", "bf16"]

            [outcomes.pass]
            condition = "score > 0.5"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "score <= 0.5"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            score = "float"
            per_length_bin = "str"
        """),
        encoding="utf-8",
    )
    issues = check_anti_dilution_and_decomposition(tmp_path)
    assert not any(i.issue == "orthogonal_seam_decomposition_advisory" for i in issues)
