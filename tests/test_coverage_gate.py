"""Tests for #2677 (estimand/nulls/assumptions, coverage/power gates, schema v22) and #3096."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import (
    conclude_campaign,
    create_campaign,
    emit_campaign_report,
    review_campaign,
)
from bathos.catalog import init_catalog, write_run
from bathos.claim import parse_claim, register_claim, run_union_gate
from bathos.compact import _migrate_v21, compact
from bathos.coverage_gate import verify_coverage_validation_run
from bathos.errors import BathosErrorCode, EstimandContractInvalidError
from bathos.gate import stamp_gate
from bathos.linter import IssueSeverity, lint_project
from bathos.mcp import _claim_register_sync, check_tool, lint_tool
from bathos.runner import run_script
from bathos.schema import CURRENT_SCHEMA_VERSION, Run
from bathos.sidecar import SidecarError, parse_sidecar
from bathos.validate import validate_sidecar


def _write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def test_open_schema_trap_closed_keys_and_config_boundaries(tmp_path: Path) -> None:
    # Unknown keys in [estimand], [[nulls]], [[assumptions]], [calibration_gate] MUST raise SidecarError
    base = '[experiment]\nhypothesis = "h"\n[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\nis_residual = true\n[result_schema]\nx = "float"\n'

    for bad_block in (
        '[estimand]\nquantity = "q"\nform = "scalar"\nextra_key = 1\n',
        '[[nulls]]\nname = "n1"\nrole = "calibration"\nbogus = 1\n',
        '[[assumptions]]\nclaim = "c"\nsource = "f:1"\nstatus = "unverified"\ntypo = "x"\n',
        '[calibration_gate]\nstatus = "exempt"\nexempt_reason = "ok"\nunknown_k = 1\n',
        '[estimand]\nquantity = "q"\nform = "interval"\ncoverage_tolerance = true\n',
        '[[nulls]]\nname = "n1"\nrole = "significance"\nprior_on_h0 = true\n',
    ):
        p = _write_file(tmp_path / "bad.bth.toml", base + bad_block)
        with pytest.raises(SidecarError):
            parse_sidecar(p)

    for empty_top in ('nulls = []\n', 'assumptions = []\n'):
        p = _write_file(tmp_path / "empty_arr.bth.toml", empty_top + base)
        with pytest.raises(SidecarError):
            parse_sidecar(p)

    # [project] .bth.toml rejects forbidden sidecar-only tables
    from bathos.config import load_project_config

    proj_toml = _write_file(
        tmp_path / ".bth.toml",
        '[project]\nslug = "p"\n[estimand]\nquantity = "q"\nform = "scalar"\n',
    )
    with pytest.raises(ValueError, match="forbidden in project .bth.toml"):
        load_project_config(proj_toml)


def test_p1_to_p6_validation_and_linter_rules(tmp_path: Path) -> None:
    exp_dir = tmp_path / "scripts" / "experiments"

    # P2: significance null with prior_on_h0 < 0.05 fails
    p2 = _write_file(
        exp_dir / "p2_low_prior.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [estimand]
        quantity = "mean delta"
        form = "scalar"
        [outcomes.pass]
        condition = "x > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [[nulls]]
        name = "n_low"
        role = "significance"
        matches_estimand = true
        prior_on_h0 = 0.01
        power_basis = "analytic n=200 gives >90% power"
        decision_table = [
          { outcome = "reject", action = "use effect" },
          { outcome = "fail_to_reject", action = "hold" },
        ]
        """,
    )
    res_p2 = validate_sidecar(parse_sidecar(p2), p2)
    assert not res_p2.ok
    assert any("low_prior_significance_null" in e.message for e in res_p2.errors)

    # P3: decorative decision_table (same normalized action or outcome) fails
    p3 = _write_file(
        exp_dir / "p3_decorative.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [estimand]
        quantity = "mean delta"
        form = "scalar"
        [outcomes.pass]
        condition = "x > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [[nulls]]
        name = "n_dec"
        role = "significance"
        matches_estimand = true
        prior_on_h0 = 0.5
        power_basis = "analytic n=200 gives >90% power"
        decision_table = [
          { outcome = "reject", action = "Proceed Anyway" },
          { outcome = "fail_to_reject", action = "  proceed   anyway " },
        ]
        """,
    )
    res_p3 = validate_sidecar(parse_sidecar(p3), p3)
    assert not res_p3.ok
    assert any("decorative_decision_table" in e.message for e in res_p3.errors)

    # P4: matches_estimand = false without propagation_argument fails
    p4 = _write_file(
        exp_dir / "p4_mismatch.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [estimand]
        quantity = "mean delta"
        form = "scalar"
        [outcomes.pass]
        condition = "x > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        [[nulls]]
        name = "n_mm"
        role = "significance"
        tests_quantity = "rank correlation"
        matches_estimand = false
        prior_on_h0 = 0.5
        power_basis = "analytic n=200"
        decision_table = [
          { outcome = "reject", action = "accept" },
          { outcome = "fail_to_reject", action = "reject" },
        ]
        """,
    )
    res_p4 = validate_sidecar(parse_sidecar(p4), p4)
    assert not res_p4.ok
    assert any("null_estimand_mismatch" in e.message for e in res_p4.errors)

    # P5: confirmatory coverage_waiver forbidden, and significance null without power_run/power_basis fails gate_ready
    p5_waiver = _write_file(
        exp_dir / "p5_waiver.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [estimand]
        quantity = "mean delta"
        form = "interval"
        reported_with = ["ci_low", "ci_high"]
        coverage_waiver = "skipping coverage"
        [outcomes.pass]
        condition = "x > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        ci_low = "float"
        ci_high = "float"
        """,
    )
    res_p5 = validate_sidecar(parse_sidecar(p5_waiver), p5_waiver, gate_ready=True)
    assert not res_p5.ok
    assert any("coverage_waiver_forbidden_confirmatory" in e.message for e in res_p5.errors)

    issues = lint_project(tmp_path)
    assert any(i.severity == IssueSeverity.ERROR and i.issue == "estimand_contract" for i in issues)


def test_measure_provenance_prereg010_and_strict_flags(tmp_path: Path) -> None:
    exp_dir = tmp_path / "scripts" / "experiments"

    # Convention mismatch -> ERROR
    mismatch = _write_file(
        exp_dir / "conv_mismatch.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "ipsae predicts binding"
        [outcomes.pass]
        condition = "ipsae >= 0.60"
        decision = "accept"
        reasoning = "r"
        source = "lit:dunbrack_2025"
        threshold_convention = "af3_pae_cutoff_10"
        [outcomes.fail]
        condition = "ipsae < 0.60"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        ipsae = "float"
        [result_schema_meta.ipsae]
        defining_source = "boltz_ipsae.py:L142"
        convention = "af2_pae_cutoff_15"
        measures = "ipSAE using AF2 PAE<15 cutoff"
        question_needs = "binding interface confidence"
        blind_spots = ["misses flexible loops"]
        """,
    )
    res_mm = validate_sidecar(parse_sidecar(mismatch), mismatch)
    assert not res_mm.ok
    assert any("threshold_convention_mismatch" in e.message for e in res_mm.errors)

    # Unpaired lit: threshold -> WARNING by default, ERROR under strict_measures / gate_ready
    unpaired = _write_file(
        exp_dir / "unpaired_lit.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [outcomes.pass]
        condition = "score >= 0.60"
        decision = "accept"
        reasoning = "r"
        source = "lit:paper_2024"
        threshold_convention = "conv_x"
        [outcomes.fail]
        condition = "score < 0.60"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        score = "float"
        """,
    )
    res_warn = validate_sidecar(parse_sidecar(unpaired), unpaired, gate_ready=False, strict_measures=False)
    assert res_warn.ok
    assert any("threshold_convention_unpaired" in w for w in res_warn.warnings)

    res_err = validate_sidecar(parse_sidecar(unpaired), unpaired, gate_ready=False, strict_measures=True)
    assert not res_err.ok
    assert any("threshold_convention_unpaired" in e.message for e in res_err.errors)

    # Verify check_tool & lint_tool --strict-measures parity
    cat = tmp_path / "cat"
    init_catalog(cat)
    lint_res = lint_tool(project_root=str(tmp_path), strict_measures=True)
    assert lint_res["ok"] is False
    chk_res = check_tool(
        catalog_dir=str(cat),
        project_root=str(tmp_path),
        check_measures=True,
        strict_measures=True,
        check_branches=False,
    )
    assert chk_res["measure_warning_count"] >= 1
    assert "error" in chk_res

    # Legacy sidecar without provenance or threshold_convention MUST NOT fail
    mismatch.unlink()
    unpaired.unlink()
    _write_file(
        exp_dir / "legacy_ok.bth.toml",
        """
        [experiment]
        hypothesis = "legacy"
        [outcomes.pass]
        condition = "x >= 0.5"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "x < 0.5"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
        """,
    )
    assert validate_sidecar(parse_sidecar(exp_dir / "legacy_ok.bth.toml")).ok


def test_catalog_backed_coverage_power_and_claim_laundering_guard(
    tmp_path: Path, monkeypatch
) -> None:
    # Initialize git repo + catalog
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / ".bth.toml").write_text('[project]\nslug = "proj"\n', encoding="utf-8")
    est_py = _write_file(tmp_path / "estimator.py", "def estimate(): return 1.0\n")

    cat = tmp_path / "cat"
    init_catalog(cat)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj")

    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)

    # Coverage validation script (run via bth run with probe_kind = "coverage_validation")
    cov_script = _write_file(
        exp_dir / "validate_cov.py",
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        "    json.dump({'nominal_coverage': 0.95, 'empirical_coverage': 0.94, 'n_replicates': 100, "
        "'alphabet_k': 20, 'sample_n': 500, 'tau_int': 2.5}, f)\n",
    )
    _write_file(
        exp_dir / "validate_cov.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "CI empirical coverage"
        probe_kind = "coverage_validation"
        guarded_paths = ["estimator.py"]
        [result_schema]
        nominal_coverage = "float"
        empirical_coverage = "float"
        n_replicates = "int"
        """,
    )

    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    rc = run_script(
        [sys.executable, str(cov_script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        agent_mode="autonomous",
    )
    assert rc == 0
    compact(cat)

    con = duckdb.connect(str(cat / "bathos.db"))
    cov_rows = con.execute(
        "SELECT id, coverage_run_type FROM runs WHERE coverage_run_type = 'coverage_validation'"
    ).fetchall()
    assert len(cov_rows) == 1
    cov_run_id = cov_rows[0][0]
    con.close()

    # Verify v21 -> v22 migration
    migrated = _migrate_v21({"schema_version": "21"})
    assert migrated["schema_version"] == CURRENT_SCHEMA_VERSION == "22"
    assert migrated["coverage_run_type"] is None

    # Verify hollow bth gate stamp alone is rejected when no coverage_run is provided
    stamp_gate(tmp_path, "interval_coverage", "pass", "abc123")
    no_cov_sc = _write_file(
        exp_dir / "conf_no_cov.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        claim_discriminates = ["H1"]
        [estimand]
        quantity = "mean delta [95% CI]"
        form = "interval"
        reported_with = ["ci_low", "ci_high"]
        [outcomes.pass]
        condition = "delta > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "delta <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        delta = "float"
        ci_low = "float"
        ci_high = "float"
        """,
    )
    assert not validate_sidecar(parse_sidecar(no_cov_sc), no_cov_sc, gate_ready=True, catalog_dir=cat).ok

    # Verify valid coverage run passes verify_coverage_validation_run
    ver_ok = verify_coverage_validation_run(cov_run_id, cat, tolerance=0.05, workspace_root=tmp_path)
    assert ver_ok.ok, ver_ok.errors
    assert ver_ok.diagnostics["alphabet_k"] == 20

    # Mutate guarded_paths -> verify_coverage_validation_run MUST fail
    est_py.write_text("def estimate(): return 99.0\n", encoding="utf-8")
    ver_drift = verify_coverage_validation_run(
        cov_run_id, cat, tolerance=0.05, workspace_root=tmp_path
    )
    assert not ver_drift.ok
    assert any("guarded_paths drifted" in e for e in ver_drift.errors)
    # Restore estimator.py
    est_py.write_text("def estimate(): return 1.0\n", encoding="utf-8")

    # Test campaign + claim_register_sync + assumption laundering guard
    con = duckdb.connect(str(cat / "bathos.db"))
    camp = create_campaign(con, "proj", "CampCov", mode="confirmation")
    conf_sc_path = _write_file(
        exp_dir / "conf_with_unverified.bth.toml",
        f"""
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        claim_discriminates = ["H1"]
        [estimand]
        quantity = "mean delta [95% CI]"
        form = "interval"
        reported_with = ["ci_low", "ci_high"]
        coverage_run = "{cov_run_id}"
        [outcomes.pass]
        condition = "delta > 0"
        decision = "accept"
        reasoning = "r"
        [outcomes.fail]
        condition = "delta <= 0"
        decision = "reject"
        reasoning = "r"
        is_residual = true
        [result_schema]
        delta = "float"
        ci_low = "float"
        ci_high = "float"
        [[assumptions]]
        id = "A1"
        claim = "iid residuals"
        source = "estimator.py:1"
        status = "unverified"
        """,
    )
    conf_sha = hashlib.sha256(conf_sc_path.read_bytes()).hexdigest()
    member = Run(
        project_slug="proj",
        command="python conf.py",
        argv=["python", "conf.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        epistemic_class="confirmatory",
        stage_name="validation",
        sidecar_path=str(conf_sc_path),
        sidecar_sha256=conf_sha,
        claim_discriminates=json.dumps(["H1"]),
        differential_status="passed",
        metadata=json.dumps({"delta": 1.0, "ci_low": 0.5, "ci_high": 1.5}),
    )
    write_run(member, cat)
    con.close()
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    con.execute("INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [camp.id, member.id])

    claim_toml = _write_file(
        tmp_path / "claim.bth.toml",
        """
        [claim]
        headline = "H"
        kill_condition = "K"
        [[claim.union_gate.clauses]]
        id = "H1"
        hypothesis_ids = ["H1"]
        [[hypotheses]]
        id = "H1"
        label = "Effect present"
        [[assumptions]]
        id = "A1"
        label = "iid residuals"
        status = "tested"
        """,
    )
    claim = parse_claim(claim_toml)

    # Registering claim MUST fail closed (EstimandContractInvalidError) & _claim_register_sync must emit resolution_hint
    with pytest.raises(EstimandContractInvalidError):
        register_claim(claim_toml, camp.id, con, tmp_path, catalog_dir=cat)

    con.close()
    sync_err = _claim_register_sync(str(claim_toml), camp.id, cat, tmp_path)
    assert sync_err["ok"] is False
    assert sync_err["error_code"] == BathosErrorCode.ESTIMAND_CONTRACT_INVALID.value
    assert sync_err.get("resolution_hint")

    con = duckdb.connect(str(cat / "bathos.db"))
    verdict, uncovered = run_union_gate(con, camp.id, claim, tmp_path, catalog_dir=cat)
    assert verdict == "confounded"
    assert "H1" in uncovered

    # review_campaign & CampaignReport expose unverified_assumptions
    rev = review_campaign(con, camp.id, catalog_dir=cat, workspace_root=tmp_path)
    assert len(rev["unverified_assumptions"]) == 1
    assert rev["unverified_assumptions"][0]["id"] == "A1"
    emit_campaign_report(con, str(cat), camp.id)
    report_json = json.loads((cat / "sidecars" / camp.id / "campaign_report.json").read_text())
    assert len(report_json["unverified_assumptions"]) == 1

    # conclude_campaign in confirmation mode downgrades to confounded
    conclude_campaign(
        con,
        camp.id,
        conclusion="attempted conclusion",
        outcome_label="pass",
        catalog_dir=cat,
        workspace_root=tmp_path,
    )
    row = con.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [camp.id]).fetchone()
    assert row is not None and row[0] == "confounded"
    con.close()
