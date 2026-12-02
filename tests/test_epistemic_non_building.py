"""Tests for downstream non-building enforcement, blocked_scope isolation,
--deciding-check-for discharge rules, log-mode claim_validate, linter checks,
and bth submit enforcement (#3097)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import conclude_campaign, create_campaign, review_campaign
from bathos.catalog import init_catalog, read_runs, write_run
from bathos.claim import register_claim
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.epistemic import create_escalation_packet, resolve_escalation_packet
from bathos.errors import (
    EpistemicScopeBlockedError,
    EpistemicUndecidableBlockedError,
)
from bathos.linter import check_epistemic_outcomes, lint_project
from bathos.mcp import claim_validate_tool, run_tool
from bathos.runlog.migrate import migrate_to_log
from bathos.runner import run_script
from bathos.schema import Run
from bathos.stepback.brief import render_advisor_brief
from tests._cyclopts_runner import CyclopticRunner


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
    (root / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{root}"\n', encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


def _write_claim(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        textwrap.dedent("""
        [claim]
        headline = "Primary beats null"
        kill_condition = "delta <= 0"
        kill_condition_satisfiable_by_null = false

        [[hypotheses]]
        id = "H_primary"
        label = "Primary"

        [[hypotheses]]
        id = "H_null"
        label = "Null"

        [claim.union_gate]
        """),
        encoding="utf-8",
    )
    return path


def _write_exp_script(repo: Path, stem: str, *, hypothesis: str = "H1", body: str = "") -> tuple[Path, Path]:
    exp_dir = repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    script = exp_dir / f"{stem}.py"
    script.write_text(
        body
        or textwrap.dedent("""
        import json, os
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump({"score": 2.0}, f)
        """),
        encoding="utf-8",
    )
    sc = exp_dir / f"{stem}.bth.toml"
    sc.write_text(
        textwrap.dedent(f"""
        [experiment]
        hypothesis = "{hypothesis}"
        stage_name = "exploration"

        [observe]
        outputs = ["results.json"]
        sanity = ["score >= 0"]

        [outcomes.pass]
        condition = "score > 1.0"
        decision = "proceed"
        reasoning = "passed"
        source = "provisional:test"

        [outcomes.fail]
        condition = "score <= 1.0"
        decision = "stop"
        reasoning = "failed"
        source = "provisional:test"

        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true

        [result_schema]
        score = "float"
        """),
        encoding="utf-8",
    )
    return script, sc


def test_open_escalation_blocks_downstream_and_allows_independent_work(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(repo)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        blocked_camp = create_campaign(db, name="BlockedCamp", project_slug="testproj", mode="confirmation")
        indep_camp = create_campaign(db, name="IndepCamp", project_slug="testproj", mode="exploration")
    finally:
        db.close()

    blocked_script, _ = _write_exp_script(repo, "blocked_arm")
    indep_script, _ = _write_exp_script(repo, "independent_arm")
    claim_path = _write_claim(repo / ".bth" / "claims" / "blocked.claim.toml")

    pkt = create_escalation_packet(
        packet_id="esc-block-1",
        campaign_id=blocked_camp.id,
        decision_question="Choose whether to re-collect data for blocked_arm",
        what_was_tried=["Ran blocked_arm pilot"],
        evidence_paths=["reports/p.md"],
        options=[
            {"id": "opt_a", "label": "Option A", "description": "Collect new split"},
            {"id": "opt_b", "label": "Option B", "description": "Abandon blocked_arm"},
        ],
        cost_per_option={"opt_a": "4 GPU-hours", "opt_b": "0 GPU-hours"},
        recommendation="opt_a",
        recommendation_basis="Pilot variance requires fresh split",
        blocked_scope={
            "description": "Blocks blocked_arm and BlockedCamp",
            "campaigns": [blocked_camp.id],
            "stems": ["blocked_arm"],
            "claims": [str(claim_path)],
        },
        workspace_root=repo,
    )

    # 1. Blocked run_tool refuses (even with --no-sidecar!)
    res_blk = run_tool(
        script_path=str(blocked_script),
        project_slug="testproj",
        catalog_dir=str(cat),
        no_sidecar=True,
    )
    assert res_blk["ok"] is False
    assert res_blk["error_code"] == "epistemic_scope_blocked"

    # 2. bth submit refuses inside blocked_scope
    cli_runner = CyclopticRunner()
    sub_res = cli_runner.invoke(
        app, ["submit", "--no-push-first", "--", "python", str(blocked_script), "--campaign", blocked_camp.id]
    )
    assert sub_res.exit_code != 0
    assert "epistemic_scope_blocked" in sub_res.output

    # 3. claim register & claim validate refuse
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        with pytest.raises(EpistemicScopeBlockedError):
            register_claim(claim_path, blocked_camp.id, db, repo, catalog_dir=cat)
        val_res = claim_validate_tool(str(claim_path), catalog_dir=str(cat))
        assert val_res["ok"] is False

        # 4. conclude_campaign refuses non-'escalated' even with force_verdict=True
        with pytest.raises(EpistemicScopeBlockedError):
            conclude_campaign(
                db, blocked_camp.id, "pass", "Premature", workspace_root=repo, catalog_dir=cat, force_verdict=True
            )

        # 5. review_campaign and advisor brief surface open escalation packet
        review_campaign(db, blocked_camp.id, catalog_dir=cat, workspace_root=repo)
        # Note: rev may have error if no runs yet; add a run or check brief directly
        brief = render_advisor_brief(blocked_camp.id, catalog_dir=cat, db=db, workspace_root=repo)
        assert "esc-block-1" in brief
    finally:
        db.close()

    # 6. Independent script & independent campaign outside blocked_scope succeed!
    rc_indep = run_script(
        [sys.executable, str(indep_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        campaign_id=indep_camp.id,
    )
    assert rc_indep == 0

    indep_claim = _write_claim(repo / ".bth" / "claims" / "indep.claim.toml")
    compact(cat)
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        register_claim(indep_claim, indep_camp.id, db, repo, catalog_dir=cat)
        conclude_campaign(db, indep_camp.id, "pass", "Independent work passes", workspace_root=repo, catalog_dir=cat)
    finally:
        db.close()

    # 7. Resolving the packet unblocks blocked_arm!
    for var in ("BTH_AGENT_MODE", "CLAUDE_AGENT", "CLAUDE_AGENT_ID", "AGENT_NAME", "SUBAGENT_ID", "ANTIGRAVITY_AGENT"):
        monkeypatch.delenv(var, raising=False)
    resolve_escalation_packet(
        pkt["id"],
        chosen_option="opt_a",
        resolution_note="Human chair approves split rerun",
        workspace_root=repo,
        interactive_tty=True,
    )
    rc_unblocked = run_script(
        [sys.executable, str(blocked_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        campaign_id=blocked_camp.id,
    )
    assert rc_unblocked == 0


def test_undecidable_non_building_and_deciding_check_negative_controls(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(repo)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, name="UndecCamp", project_slug="testproj", mode="confirmation")
    finally:
        db.close()

    undec_script, _ = _write_exp_script(
        repo,
        "test_abstain",
        body=textwrap.dedent("""
        import json, os
        payload = {
            "score": 0.5,
            "epistemic_outcome": {
                "outcome_label": "undecidable_with_this_data",
                "deciding_check": "Run test_abstain with confirmatory validation sidecar",
                "deciding_check_cost": "3 GPU-hours",
            },
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        """),
    )
    rc1 = run_script(
        [sys.executable, str(undec_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        campaign_id=camp.id,
    )
    assert rc1 == 0
    r_undec = [r for r in read_runs(cat) if r.outcome == "undecidable_with_this_data"][0]

    # Downstream run without --deciding-check-for is blocked
    res_blk = run_tool(
        script_path=str(undec_script),
        project_slug="testproj",
        catalog_dir=str(cat),
        campaign_id=camp.id,
    )
    assert res_blk["ok"] is False
    assert res_blk["error_code"] == "epistemic_undecidable_blocked"

    # Conclude as 'pass' is blocked
    compact(cat)
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        with pytest.raises(EpistemicUndecidableBlockedError):
            conclude_campaign(db, camp.id, "pass", "Blocked", workspace_root=repo, catalog_dir=cat)
    finally:
        db.close()

    # Negative control 1: --no-sidecar --deciding-check-for <R> on an enforced run MUST fail closed
    rc_noop = run_script(
        [sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        no_sidecar=True,
        deciding_check_for=r_undec.id,
    )
    assert rc_noop == 1

    # Negative control 2: unrelated script with --deciding-check-for <R> MUST NOT discharge R
    unrel_script, _ = _write_exp_script(repo, "unrelated_other")
    # Make unrelated_other confirmatory so it evaluates to pass
    (repo / "scripts" / "experiments" / "unrelated_other.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Unrelated"
        stage_name = "validation"
        [outcomes.pass]
        condition = "score > 1.0"
        decision = "go"
        reasoning = "ok"
        source = "provisional:test"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "residual"
        is_residual = true
        [result_schema]
        score = "float"
        """),
        encoding="utf-8",
    )
    rc_unrel = run_script(
        [sys.executable, str(unrel_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        deciding_check_for=r_undec.id,
    )
    assert rc_unrel == 0

    # R must STILL be blocked because neither noop nor unrelated_other discharged it
    res_still_blk = run_tool(
        script_path=str(undec_script),
        project_slug="testproj",
        catalog_dir=str(cat),
        campaign_id=camp.id,
    )
    assert res_still_blk["ok"] is False
    assert res_still_blk["error_code"] == "epistemic_undecidable_blocked"

    # Real scope-linked non-neutral deciding check DOES discharge R!
    (repo / "scripts" / "experiments" / "test_abstain.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "H1"
        stage_name = "validation"
        [outcomes.pass]
        condition = "score > 1.0"
        decision = "go"
        reasoning = "ok"
        source = "provisional:test"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "residual"
        is_residual = true
        [result_schema]
        score = "float"
        """),
        encoding="utf-8",
    )
    undec_script.write_text(
        textwrap.dedent("""
        import json, os
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump({"score": 2.0}, f)
        """),
        encoding="utf-8",
    )
    rc_real = run_script(
        [sys.executable, str(undec_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        campaign_id=camp.id,
        deciding_check_for=r_undec.id,
    )
    assert rc_real == 0

    # Now downstream run and campaign conclude succeed!
    rc_after = run_script(
        [sys.executable, str(undec_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        campaign_id=camp.id,
    )
    assert rc_after == 0


def test_stopped_no_decision_change_blocks_until_hypothesis_changes(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(repo)

    script, sc = _write_exp_script(
        repo,
        "stop_arm",
        hypothesis="Original hypothesis H1",
        body=textwrap.dedent("""
        import json, os
        payload = {
            "score": 0.5,
            "epistemic_outcome": {
                "outcome_label": "stopped_no_decision_change",
                "stop_basis": {
                    "decision": "Keep baseline V1",
                    "remaining_options": ["sweep lr"],
                    "why_unchanged": "Max delta < 0.005 across all lr values cannot beat baseline",
                },
            },
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        """),
    )
    assert run_script([sys.executable, str(script)], project_slug="testproj", catalog_dir=cat, output_paths=[], tags=[], cwd=repo) == 0

    # Re-running same hypothesis/sidecar is blocked
    res_blk = run_tool(script_path=str(script), project_slug="testproj", catalog_dir=str(cat))
    assert res_blk["ok"] is False
    assert res_blk["error_code"] == "epistemic_scope_blocked"

    # Revising hypothesis & sidecar unblocks!
    sc.write_text(sc.read_text(encoding="utf-8").replace("Original hypothesis H1", "Revised hypothesis H2"), encoding="utf-8")
    script.write_text(
        textwrap.dedent("""
        import json, os
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump({"score": 2.0}, f)
        """),
        encoding="utf-8",
    )
    assert run_script([sys.executable, str(script)], project_slug="testproj", catalog_dir=cat, output_paths=[], tags=[], cwd=repo) == 0


def test_log_mode_claim_validate_and_linter_downstream_violation(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    cat = repo / ".bth" / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(repo)

    r_undec = Run(
        project_slug="testproj",
        command="python scripts/experiments/abstain_line.py",
        argv=["python", "scripts/experiments/abstain_line.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="undecidable_with_this_data",
        sidecar_path="scripts/experiments/abstain_line.bth.toml",
        metadata=json.dumps(
            {
                "epistemic_outcome": {
                    "outcome_label": "undecidable_with_this_data",
                    "deciding_check": "Run held-out check on split B",
                    "deciding_check_cost": "2 GPU-hours",
                    "blocked_scope": {"claims": ["abstain.claim.toml"], "stems": ["abstain_line"]},
                }
            }
        ),
    )
    r_downstream = Run(
        project_slug="testproj",
        command="python scripts/experiments/abstain_line.py",
        argv=["python", "scripts/experiments/abstain_line.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        sidecar_path="scripts/experiments/abstain_line.bth.toml",
    )
    write_run(r_undec, cat)
    write_run(r_downstream, cat)

    # Migrate to log mode (index.db) and verify claim_validate_tool reads index.db cleanly
    migrate_to_log(cat, no_scheduler=True)
    claim_path = _write_claim(repo / ".bth" / "claims" / "abstain.claim.toml")
    val = claim_validate_tool(str(claim_path), catalog_dir=str(cat))
    assert val["ok"] is False
    assert any("undecidable_with_this_data" in e for e in val["errors"])

    # Linter detects downstream run & claim violation
    issues = check_epistemic_outcomes(repo, catalog_dir=cat)
    assert any(i.issue == "epistemic_downstream_violation" for i in issues)
    assert any(i.issue == "epistemic_downstream_violation" for i in lint_project(repo))
