"""Tests for Track A sidecar & runner hardening (#6870, #3619, #6872)."""

from __future__ import annotations

import hashlib
import json
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.checker import check_output_sha_drift
from bathos.linter import IssueSeverity, lint_project
from bathos.mcp import check_tool, run_tool
from bathos.output_tiers.adopt import hash_outputs
from bathos.output_tiers.reference import expand_roots, run_end_payload
from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar
from bathos.query import get_run, list_runs
from bathos.runner import run_script, run_uuid_var
from bathos.sidecar import SidecarError, evaluate_outcome, parse_sidecar
from bathos.validate import validate_sidecar


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _init_project_repo(root: Path, slug: str = "testproj") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\nroot = "{root}"\n')


# ---------------------------------------------------------------------------
# #6870: Scoped [outputs] include/exclude patterns + write-isolation guard
# ---------------------------------------------------------------------------


def test_outputs_include_exclude_parse_and_reject_invalid(tmp_path: Path):
    base = '[experiment]\nhypothesis = "h"\n[result_schema]\nx = "float"\n'
    good = tmp_path / "good.bth.toml"
    good.write_text(
        base
        + textwrap.dedent("""
            [outputs]
            roots = ["outputs/exp1"]
            include = ["*.json", "checkpoints/*.pt"]
            exclude = ["*.tmp", "logs/**"]
        """)
    )
    sc = parse_sidecar(good)
    assert sc.outputs is not None
    assert sc.outputs.roots == ("outputs/exp1",)
    assert sc.outputs.include == ("*.json", "checkpoints/*.pt")
    assert sc.outputs.exclude == ("*.tmp", "logs/**")

    bad_cases = [
        ('[outputs]\nroots = ["a"]\nincludes = ["*.json"]\n', "unknown key"),
        ('[outputs]\nroots = ["a"]\ninclude = "*.json"\n', "list"),
        ('[outputs]\nroots = ["a"]\nexclude = "*.tmp"\n', "list"),
        ('[outputs]\nroots = ["a"]\ninclude = [123]\n', "non-empty string"),
        ('[outputs]\nroots = ["a"]\nexclude = [""]\n', "non-empty string"),
        ('[outputs]\nroots = ["a"]\ninclude = ["   "]\n', "non-empty string"),
        ('[outputs]\nroots = ["a"]\nexclude = ["/abs/*.log"]\n', "relative"),
        ('[outputs]\nroots = ["a"]\ninclude = ["../escape/*.json"]\n', "relative"),
        ('[outputs]\nroots = ["a"]\nexclude = ["win\\\\*.log"]\n', "backslash"),
    ]
    for i, (extra, needle) in enumerate(bad_cases):
        p = tmp_path / f"bad_{i}.bth.toml"
        p.write_text(base + extra)
        with pytest.raises(SidecarError, match=needle):
            parse_sidecar(p)


def test_expand_roots_and_run_end_payload_filter_include_exclude(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "outputs" / "exp1" / "checkpoints").mkdir(parents=True)
    (wt / "outputs" / "exp1" / "logs" / "nested").mkdir(parents=True)
    (wt / "outputs" / "exp1" / "metrics.json").write_text("m")
    (wt / "outputs" / "exp1" / "notes.tmp.json").write_text("t")
    (wt / "outputs" / "exp1" / "checkpoints" / "model.pt").write_text("pt")
    (wt / "outputs" / "exp1" / "checkpoints" / "scratch.tmp").write_text("s")
    (wt / "outputs" / "exp1" / "raw.bin").write_text("bin")
    (wt / "outputs" / "exp1" / "logs" / "run.log").write_text("log1")
    (wt / "outputs" / "exp1" / "logs" / "nested" / "trace.json").write_text("logjson")

    inc = ["*.json", "checkpoints/*.pt"]
    exc = ["*.tmp*", "logs/**"]
    files, missing = expand_roots(["outputs/exp1"], wt, include=inc, exclude=exc)
    assert missing == []
    assert [f.relpath for f in files] == [
        "outputs/exp1/checkpoints/model.pt",
        "outputs/exp1/metrics.json",
    ]

    # Exclude overrides include (notes.tmp.json and logs/nested/trace.json match *.json AND exclude)
    payload = run_end_payload([], ["outputs/exp1"], fs_root=wt, cwd=wt, include=inc, exclude=exc)
    rels = [e["relpath"] for e in payload["output_metadata"]]
    assert rels == [
        "outputs/exp1/checkpoints/model.pt",
        "outputs/exp1/metrics.json",
    ]


@pytest.mark.usefixtures("bathos_test_home")
def test_outputs_hash_and_check_outputs_respect_include_exclude(
    tmp_path: Path, tmp_catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    init_catalog(tmp_catalog)

    wt = tmp_path / "wt"
    _init_project_repo(wt)
    scripts = wt / "scripts" / "explore"
    scripts.mkdir(parents=True)
    (scripts / "gen.py").write_text(
        textwrap.dedent("""
        import json, os
        from pathlib import Path
        out_dir = Path("outputs/exp1")
        (out_dir / "logs").mkdir(parents=True, exist_ok=True)
        (out_dir / "metrics.json").write_text("v1")
        (out_dir / "debug.log").write_text("log1")
        (out_dir / "logs" / "detail.json").write_text("ignored")
        p = os.environ.get("BTH_RESULTS_PATH")
        if p:
            json.dump({"x": 1.0}, open(p, "w"))
    """)
    )
    (scripts / "gen.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "x > 0"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [outputs]
        roots = ["outputs/exp1"]
        include = ["*.json"]
        exclude = ["logs/**"]
    """)
    )

    rc = run_script(
        argv=[sys.executable, str(scripts / "gen.py")],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc == 0

    runs = list_runs(tmp_catalog)
    assert len(runs) == 1
    run = runs[0]

    # Mutate excluded files; outputs hash & check --check-outputs must stay clean
    (wt / "outputs" / "exp1" / "debug.log").write_text("mutated-log")
    (wt / "outputs" / "exp1" / "logs" / "detail.json").write_text("mutated-excluded-json")

    hashed = hash_outputs(tmp_catalog, run.id)
    assert hashed["all_match"] is True
    assert [f["relpath"] for f in hashed["files"]] == ["outputs/exp1/metrics.json"]
    assert hashed["files"][0]["status"] == "match"

    drifts = check_output_sha_drift(run, worktree_root=wt, catalog_dir=tmp_catalog)
    assert len(drifts) == 1
    assert drifts[0].status == "OK"

    # Negative control: mutating an included file triggers drift
    (wt / "outputs" / "exp1" / "metrics.json").write_text("v2-tampered")
    hashed_after = hash_outputs(tmp_catalog, run.id)
    assert hashed_after["all_match"] is False
    assert hashed_after["files"][0]["status"] == "drift"

    drifts_after = check_output_sha_drift(run, worktree_root=wt, catalog_dir=tmp_catalog)
    assert len(drifts_after) == 1
    assert drifts_after[0].status == "DRIFT"

    chk = check_tool(catalog_dir=str(tmp_catalog), project_root=str(wt), check_outputs=True)
    assert chk["drift_count"] == 1


def test_runner_write_isolation_refuses_redirected_logs_and_runner_paths(
    tmp_path: Path, tmp_catalog: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    init_catalog(tmp_catalog)
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    scripts = wt / "scripts" / "explore"
    scripts.mkdir(parents=True)
    marker = wt / "ran.marker"
    (scripts / "probe.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
    )
    (scripts / "probe.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "x > 0"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [outputs]
        roots = ["outputs/exp1"]
    """)
    )

    # 1. Redirected stdout inside declared [outputs] root must fail closed before launching script
    out_dir = wt / "outputs" / "exp1"
    out_dir.mkdir(parents=True)
    log_target = out_dir / "stdout.log"
    with open(log_target, "w") as logf:
        monkeypatch.setattr(sys, "stdout", logf)
        rc = run_script(
            argv=[sys.executable, str(scripts / "probe.py")],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=wt,
        )
    assert rc == 1
    assert not marker.exists()
    assert "output_write_isolation" in capsys.readouterr().err

    # 2. CLI --log-file pointing inside declared [outputs] root fails closed before launching
    rc_cli = run_script(
        argv=[sys.executable, str(scripts / "probe.py"), "--log-file", "outputs/exp1/run.log"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_cli == 1
    assert not marker.exists()
    assert "output_write_isolation" in capsys.readouterr().err

    # 3. Runner-managed catalog_dir inside declared [outputs] root fails closed before launching
    bad_cat = out_dir / "catalog"
    init_catalog(bad_cat)
    rc_cat = run_script(
        argv=[sys.executable, str(scripts / "probe.py")],
        project_slug="testproj",
        catalog_dir=bad_cat,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_cat == 1
    assert not marker.exists()
    assert "output_write_isolation" in capsys.readouterr().err


def test_validate_and_linter_static_write_isolation(tmp_path: Path):
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    (wt / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{wt}"\n[slurm]\nlog_dir = "outputs/exp1/slurm"\n'
    )
    exp = wt / "scripts" / "experiments"
    exp.mkdir(parents=True)
    (exp / "run_probe.py").write_text("# script\n")
    sc_path = exp / "run_probe.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "x > 0"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [outputs]
        roots = ["outputs/exp1"]
        [sanity]
        argv_suffix = ["--synthetic", "--log-file=outputs/exp1/sanity.log"]
        [sanity.assertions.ok]
        condition = "x > 0"
        reasoning = "r"
        [cluster]
        log_dir = "outputs/exp1/cluster_logs"
    """)
    )
    slurm_dir = wt / "scripts" / "slurm"
    slurm_dir.mkdir(parents=True)
    (slurm_dir / "run_probe.slurm").write_text("#!/bin/bash\n#SBATCH --output=outputs/exp1/%j.out\n")

    val_res = validate_sidecar(parse_sidecar(sc_path), sc_path)
    assert not val_res.ok
    assert any(e.field == "sanity.argv_suffix" for e in val_res.errors)
    assert any(e.field == "cluster.log_dir" for e in val_res.errors)

    issues = lint_project(wt)
    iso_issues = [i for i in issues if i.issue == "OUTPUT_WRITE_ISOLATION"]
    assert iso_issues
    assert all(i.severity == IssueSeverity.ERROR for i in iso_issues)
    assert any("slurm" in i.detail.lower() for i in iso_issues)


# ---------------------------------------------------------------------------
# #3619: Lint [outcomes] columns vs [result_schema] + NULL binding on refusals
# ---------------------------------------------------------------------------


def test_validate_and_lint_reject_undeclared_outcome_columns(tmp_path: Path):
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    exp = wt / "scripts" / "experiments"
    exp.mkdir(parents=True)
    (exp / "check_model.py").write_text("# script\n")
    sc_path = exp / "check_model.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_mean < 10 AND typo_col > 0"
        adversarial_check = "bad_adv_col = 1"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "TRUE"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        temp_mean = "float"
    """)
    )
    res = validate_sidecar(parse_sidecar(sc_path), sc_path)
    assert not res.ok
    assert any(e.field == "outcomes.pass.condition" for e in res.errors)
    assert not any(e.field == "outcomes.pass.adversarial_check" for e in res.errors)
    assert any("outcomes.pass.adversarial_check" in w for w in res.warnings)

    issues = lint_project(wt)
    col_issues = [i for i in issues if i.issue == "OUTCOME_UNDECLARED_COLUMN"]
    assert len(col_issues) == 2
    cond_issues = [i for i in col_issues if "outcomes.pass.condition" in i.detail]
    adv_issues = [i for i in col_issues if "outcomes.pass.adversarial_check" in i.detail]
    assert len(cond_issues) == 1 and cond_issues[0].severity == IssueSeverity.ERROR
    assert len(adv_issues) == 1 and adv_issues[0].severity == IssueSeverity.WARNING


def test_null_binding_on_refusal_payload_and_missing_field_warning(
    tmp_path: Path, tmp_catalog: Path, capsys
):
    init_catalog(tmp_catalog)
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    scripts = wt / "scripts" / "explore"
    scripts.mkdir(parents=True)
    script = scripts / "eval_refusal.py"
    script.write_text(
        textwrap.dedent("""
        import json, os, sys
        payload = json.loads(sys.argv[1])
        p = os.environ.get("BTH_RESULTS_PATH")
        if p:
            json.dump(payload, open(p, "w"))
    """)
    )
    sc_path = scripts / "eval_refusal.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "temp_std < 5 AND metrics.loss < 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.refused]
        condition = "refused = true"
        decision = "handle refusal"
        reasoning = "script refused cleanly"
        [outcomes.fail]
        condition = "TRUE"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        temp_std = "float"
        refused = "bool"
        [result_schema.metrics]
        loss = "float"
    """)
    )
    sc = parse_sidecar(sc_path)
    # Direct evaluation binds omitted temp_std and metrics.loss as NULL instead of BinderException
    assert evaluate_outcome(sc, {"refused": True}) == "refused"
    # Nested struct partially emitted: metrics.loss omitted, bound as NULL
    assert evaluate_outcome(sc, {"refused": False, "metrics": {}}) == "fail"

    # Negative control: undeclared typo column still fails closed
    bad_sc_path = scripts / "bad_typo.bth.toml"
    bad_sc_path.write_text(
        sc_path.read_text().replace("temp_std < 5", "undeclared_typo < 5")
    )
    with pytest.raises(SidecarError, match="undeclared_typo"):
        evaluate_outcome(parse_sidecar(bad_sc_path), {"refused": True})

    # End-to-end runner grading records outcome='refused' AND structured missing_field warning
    rc = run_script(
        argv=[sys.executable, str(script), json.dumps({"refused": True})],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "missing_field" in err or "omitted declared [result_schema]" in err
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "refused"
    meta = json.loads(runs[0].metadata)
    warnings = meta.get("warnings", [])
    mf = [w for w in warnings if isinstance(w, dict) and w.get("code") == "missing_field"]
    assert len(mf) == 1
    assert set(mf[0]["fields"]) == {"temp_std", "metrics"}


def test_mcp_run_tool_records_missing_field_warning(
    tmp_path: Path, tmp_catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    from bathos import mcp as mcp_module
    from bathos.runner import run_script as real_run_script

    init_catalog(tmp_catalog)
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    scripts = wt / "scripts" / "explore"
    scripts.mkdir(parents=True)
    script = scripts / "refuse.py"
    script.write_text(
        textwrap.dedent("""
        import json, os
        p = os.environ.get("BTH_RESULTS_PATH")
        if p:
            json.dump({"refused": True}, open(p, "w"))
    """)
    )
    (scripts / "refuse.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "score > 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.refused]
        condition = "refused = true"
        decision = "refused"
        reasoning = "r"
        is_residual = true
        [result_schema]
        score = "float"
        refused = "bool"
    """)
    )
    monkeypatch.chdir(wt)

    def in_wt(**kwargs):
        kwargs["cwd"] = wt
        return real_run_script(**kwargs)

    with patch.object(mcp_module, "run_script", side_effect=in_wt):
        res = run_tool(
            script_path=str(script),
            project_slug="testproj",
            catalog_dir=str(tmp_catalog),
        )
    assert res["success"] is True
    assert res["outcome"] == "refused"
    mf_warns = [w for w in res["warnings"] if w.get("code") == "missing_field"]
    assert len(mf_warns) == 1
    assert mf_warns[0]["fields"] == ["score"]


# ---------------------------------------------------------------------------
# #6872: Fail-closed --synthetic guard + gate-time STAT-005 enforcement
# ---------------------------------------------------------------------------


def test_synthetic_guard_blocks_mixed_flags_and_post_run_synthetic_true(
    tmp_path: Path, tmp_catalog: Path, capsys
):
    init_catalog(tmp_catalog)
    wt = tmp_path / "wt"
    _init_project_repo(wt)
    scripts = wt / "scripts" / "explore"
    scripts.mkdir(parents=True)
    marker = wt / "ran.marker"
    script = scripts / "synth_probe.py"
    script.write_text(
        textwrap.dedent(f"""
        import json, os, sys
        from pathlib import Path
        Path({str(marker)!r}).write_text("ran")
        emit_synth = "--emit-synth" in sys.argv
        p = os.environ.get("BTH_RESULTS_PATH")
        if p:
            json.dump({{"synthetic": emit_synth, "score": 0.9}}, open(p, "w"))
    """)
    )
    (scripts / "synth_probe.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "score > 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "score <= 0.5"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        synthetic = "bool"
        score = "float"
    """)
    )

    # Negative control 1: --synthetic paired with real input-path flags refuses before running script
    for flag in ("--real-dir", "--input-dir", "--data-dir", "--inputs"):
        marker.unlink(missing_ok=True)
        rc = run_script(
            argv=[sys.executable, str(script), "--synthetic", flag, "/tmp/data"],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=wt,
        )
        assert rc == 1
        assert not marker.exists()
        assert "synthetic_guard_violated" in capsys.readouterr().err

    # Negative control 2: real input flag + emitted synthetic=True refuses post-run
    marker.unlink(missing_ok=True)
    rc_post = run_script(
        argv=[sys.executable, str(script), "--input-dir=/tmp/real", "--emit-synth"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_post == 1
    assert marker.exists()
    assert "synthetic_guard_violated" in capsys.readouterr().err
    runs = read_runs(tmp_catalog)
    assert runs[-1].outcome == "error"
    assert runs[-1].status == "failed"
    assert "synthetic_guard_violated" in runs[-1].outcome_error_reason

    # Positive control 1: --synthetic alone (no real input flags) succeeds
    rc_synth_only = run_script(
        argv=[sys.executable, str(script), "--synthetic", "--emit-synth"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_synth_only == 0
    synth_run = get_run(run_uuid_var.get() or "", tmp_catalog, allow_cool_fallback=True)
    assert synth_run is not None
    assert synth_run.outcome == "pass"

    # Positive control 2: --real-dir with synthetic=False succeeds
    rc_real_only = run_script(
        argv=[sys.executable, str(script), "--real-dir", "/tmp/real"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_real_only == 0
    real_run = get_run(run_uuid_var.get() or "", tmp_catalog, allow_cool_fallback=True)
    assert real_run is not None
    assert real_run.outcome == "pass"


@pytest.mark.usefixtures("no_remote_repo")
def test_stat_005_confirmatory_fails_closed_while_exploratory_and_waived_preserve_behavior(
    tmp_path: Path, tmp_catalog: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    import duckdb

    from bathos.campaigns import create_campaign
    from bathos.cli_cyclopts import app
    from bathos.compact import compact
    from tests._cyclopts_runner import CyclopticRunner

    cli = CyclopticRunner()
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        conf_camp = create_campaign(
            db, name="ConfGate", project_slug="testproj", mode="confirmation"
        )
    finally:
        db.close()

    wt = tmp_path / "wt"
    _init_project_repo(wt)
    monkeypatch.chdir(wt)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    exp = wt / "scripts" / "experiments"
    exp.mkdir(parents=True)
    marker = wt / "ran.marker"
    script = exp / "check_agg.py"
    script.write_text(
        textwrap.dedent(f"""
        import json, os
        from pathlib import Path
        Path({str(marker)!r}).write_text("ran")
        p = os.environ.get("BTH_RESULTS_PATH")
        if p:
            json.dump(
                {{
                    "e_max_err": 0.2,
                    "e_max_err__worst_unit": "u1",
                    "e_max_err__second": 0.1,
                    "e_max_err__median": 0.05,
                    "e_max_err__n_units": 3,
                }},
                open(p, "w"),
            )
    """)
    )

    uncovered_conf = exp / "check_agg.bth.toml"
    uncovered_conf.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        stage_name = "validation"
        [outcomes.pass]
        condition = "e_max_err <= 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "e_max_err > 0.5"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        e_max_err = "float"
    """)
    )

    # 1a. Default validate_sidecar warns on STAT-005 without failing closed
    default_val = validate_sidecar(parse_sidecar(uncovered_conf), uncovered_conf)
    assert default_val.ok
    assert any("STAT-005" in w and "e_max_err" in w for w in default_val.warnings)

    default_cli = cli.invoke(app, ["validate-sidecar", str(uncovered_conf)])
    assert default_cli.exit_code == 0, default_cli.output
    assert "STAT-005" in default_cli.output

    # 1b. Gate-readiness validate_sidecar / --gate-ready fails closed for confirmatory STAT-005
    strict_val = validate_sidecar(
        parse_sidecar(uncovered_conf), uncovered_conf, enforce_stat005=True
    )
    assert not strict_val.ok
    assert any("STAT-005" in e.message and "e_max_err" in e.message for e in strict_val.errors)

    strict_cli = cli.invoke(app, ["validate-sidecar", str(uncovered_conf), "--gate-ready"])
    assert strict_cli.exit_code == 1, strict_cli.output
    assert "STAT-005" in strict_cli.output

    # 2. gate_check warns by default and fails closed (SIDECAR_INVALID) when enforce_stat005=True
    assert gate_check(
        script, resolve_sidecar(script), mode="collaborative", catalog_dir=tmp_catalog
    ).ok
    gate = gate_check(
        script,
        resolve_sidecar(script),
        mode="collaborative",
        catalog_dir=tmp_catalog,
        enforce_stat005=True,
    )
    assert not gate.ok
    assert gate.error_payload is not None
    assert gate.error_payload.error_code == GateErrorCode.SIDECAR_INVALID

    # 3. bth preflight fails closed on confirmatory STAT-005
    pf = cli.invoke(app, ["preflight", str(script), "--json"])
    assert pf.exit_code == 1, pf.output
    pf_payload = json.loads(pf.stdout)
    assert pf_payload["status"] == "block"
    assert pf_payload["error_code"] == "sidecar_invalid"
    assert any("STAT-005" in e and "e_max_err" in e for e in pf_payload["errors"])

    # 4. lint_project emits ERROR for confirmatory STAT-005
    issues = lint_project(wt)
    agg_issues = [i for i in issues if i.issue == "AGGREGATE_WITHOUT_BREAKDOWN"]
    assert len(agg_issues) == 1
    assert agg_issues[0].severity == IssueSeverity.ERROR

    # 5a. Standalone non-campaign run_script warns only and runs
    marker.unlink(missing_ok=True)
    rc_standalone = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
    )
    assert rc_standalone == 0
    assert marker.exists()
    assert "STAT-005" in capsys.readouterr().err

    # 5b. Confirmatory-campaign run_script refuses before compute
    marker.unlink(missing_ok=True)
    rc_conf = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=wt,
        campaign_id=conf_camp.id,
    )
    assert rc_conf == 1
    assert not marker.exists()
    assert "aggregate_uncovered" in capsys.readouterr().err

    # Positive control A: waived confirmatory sidecar passes validation, gate, preflight, lint, and campaign run
    waived_conf = uncovered_conf.read_text() + '\n[breakdown]\nwaive = "single-system check"\n'
    uncovered_conf.write_text(waived_conf)
    assert validate_sidecar(parse_sidecar(uncovered_conf), uncovered_conf, enforce_stat005=True).ok
    assert cli.invoke(app, ["validate-sidecar", str(uncovered_conf), "--gate-ready"]).exit_code == 0
    assert gate_check(
        script,
        resolve_sidecar(script),
        mode="collaborative",
        catalog_dir=tmp_catalog,
        enforce_stat005=True,
    ).ok
    assert cli.invoke(app, ["preflight", str(script), "--json"]).exit_code == 0
    assert not [i for i in lint_project(wt) if i.issue == "AGGREGATE_WITHOUT_BREAKDOWN"]
    assert (
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=wt,
            campaign_id=conf_camp.id,
        )
        == 0
    )

    # Positive control B: covered confirmatory sidecar passes validation, gate, preflight, lint, and campaign run
    uncovered_conf.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        stage_name = "validation"
        [outcomes.pass]
        condition = "e_max_err <= 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "e_max_err > 0.5"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        e_max_err = "float"
        e_max_err__worst_unit = "str"
        e_max_err__second = "float"
        e_max_err__median = "float"
        e_max_err__n_units = "int"
        [breakdown]
        unit = "sample"
        [breakdown.aggregates.e_max_err]
        direction = "max"
    """)
    )
    assert validate_sidecar(parse_sidecar(uncovered_conf), uncovered_conf, enforce_stat005=True).ok
    assert cli.invoke(app, ["validate-sidecar", str(uncovered_conf), "--gate-ready"]).exit_code == 0
    assert gate_check(
        script,
        resolve_sidecar(script),
        mode="collaborative",
        catalog_dir=tmp_catalog,
        enforce_stat005=True,
    ).ok
    assert cli.invoke(app, ["preflight", str(script), "--json"]).exit_code == 0
    assert not [i for i in lint_project(wt) if i.issue == "AGGREGATE_WITHOUT_BREAKDOWN"]
    assert (
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=wt,
            campaign_id=conf_camp.id,
        )
        == 0
    )

    # Positive control C: exploratory sidecar with uncovered aggregate stays warning-only even with gate-readiness checks
    uncovered_conf.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        stage_name = "exploration"
        [observe]
        outputs = ["metrics.json"]
        looking_for = "worst error"
        sanity = ["e_max_err >= 0"]
        [result_schema]
        e_max_err = "float"
    """)
    )
    exp_val = validate_sidecar(parse_sidecar(uncovered_conf), uncovered_conf, enforce_stat005=True)
    assert exp_val.ok
    assert any("e_max_err" in w and "STAT-005" in w for w in exp_val.warnings)
    assert cli.invoke(app, ["validate-sidecar", str(uncovered_conf), "--gate-ready"]).exit_code == 0
    assert cli.invoke(app, ["preflight", str(script), "--json"]).exit_code == 0
    exp_lint = [i for i in lint_project(wt) if i.issue == "AGGREGATE_WITHOUT_BREAKDOWN"]
    assert len(exp_lint) == 1
    assert exp_lint[0].severity == IssueSeverity.WARNING
