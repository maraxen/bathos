"""Tests for session_start epistemic alerts & priority ordering (#3097)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from bathos.catalog import init_catalog, write_run
from bathos.epistemic import create_escalation_packet
from bathos.findings import create_finding
from bathos.schema import Run
from bathos.session_start import generate_session_start_cache


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
    (root / ".bth.toml").write_text('[project]\nslug = "testproj"\n', encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


def test_session_start_orders_escalation_alerts_before_undecidable_and_settled(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    create_escalation_packet(
        packet_id="esc-sess-1",
        decision_question="Choose between estimator A and B?",
        what_was_tried=["Ran calibration check"],
        evidence_paths=["reports/cal.md"],
        options=[
            {"id": "opt_a", "label": "A", "description": "Use A"},
            {"id": "opt_b", "label": "B", "description": "Use B"},
        ],
        cost_per_option={"opt_a": "2 GPU-hours", "opt_b": "4 GPU-hours"},
        recommendation="opt_a",
        recommendation_basis="A is calibrated",
        blocked_scope={"description": "Blocks estimator comparison", "stems": ["est_cmp"]},
        workspace_root=repo,
    )

    r_undec = Run(
        project_slug="testproj",
        command="python u.py",
        argv=["python", "u.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="undecidable_with_this_data",
        metadata=json.dumps(
            {
                "epistemic_outcome": {
                    "outcome_label": "undecidable_with_this_data",
                    "deciding_check": "Run held-out split C check",
                    "deciding_check_cost": "1 GPU-hour",
                }
            }
        ),
    )
    r_pass = Run(
        project_slug="testproj",
        command="python p.py",
        argv=["python", "p.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        stage_name="validation",
        epistemic_class="confirmatory",
    )
    write_run(r_undec, cat)
    write_run(r_pass, cat)

    create_finding(
        question_slug="settled-q",
        question="Settled question?",
        answer="Yes",
        supporting_runs=[r_pass.id],
        status="settled",
        catalog_dir=cat,
        workspace_root=repo,
    )
    create_finding(
        question_slug="open-q",
        question="Open question?",
        answer="",
        status="open",
        catalog_dir=cat,
        workspace_root=repo,
    )

    res = generate_session_start_cache(catalog_dir=cat, workspace_root=repo, byte_cap=2048)
    text = res["hookSpecificOutput"]["additionalContext"]

    esc_pos = text.find("! ESCALATION OPEN:")
    und_pos = text.find("? UNDECIDABLE:")
    set_pos = text.find("* SETTLED:")
    open_pos = text.find("o OPEN:")

    assert esc_pos != -1
    assert und_pos != -1
    assert set_pos != -1
    assert open_pos != -1
    assert esc_pos < und_pos < set_pos < open_pos
    assert res["byte_count"] <= 2048
