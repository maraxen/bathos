"""Tests for reserved epistemic outcome labels, fail-closed validation, runner interception,
fold_runs folding, and neutral e-value/claim/viz propagation (#3097)."""

from __future__ import annotations

import json
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import (
    _campaign_threshold_met,
    add_run_to_campaign,
    create_campaign,
    review_campaign,
)
from bathos.catalog import init_catalog, read_runs, write_run
from bathos.claim import (
    check_decision_scope,
    differential_confound_check,
    factor_coverage_check,
    parse_claim,
    run_union_gate,
)
from bathos.compact import compact
from bathos.epistemic import (
    create_escalation_packet,
    record_run_epistemic_outcome,
    resolve_escalation_packet,
    validate_epistemic_outcome_payload,
)
from bathos.errors import EpistemicOutcomeInvalidError
from bathos.mcp import run_tool
from bathos.prereg import check_reproduction_prerequisite
from bathos.runlog.fold_campaigns import NEUTRAL_OUTCOMES
from bathos.runlog.fold_runs import fold_run
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import (
    EPISTEMIC_OUTCOME_LABELS,
    NEUTRAL_OUTCOME_LABELS,
    RESERVED_OUTCOME_LABELS,
    compute_evalue,
    derive_pass_labels,
    is_failure_outcome,
    parse_sidecar,
)
from bathos.validate import validate_sidecar
from bathos.viz.data import compute_en_trajectory


def _make_git_repo(root: Path) -> Path:
    import subprocess

    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
    (root / ".bth.toml").write_text('[project]\nslug = "testproj"\n', encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


@pytest.mark.parametrize("label", sorted(EPISTEMIC_OUTCOME_LABELS))
def test_reserved_epistemic_labels_rejected_in_sidecar(tmp_path: Path, label: str):
    sc_path = tmp_path / "exp_bad.bth.toml"
    sc_path.write_text(
        textwrap.dedent(f"""
        [experiment]
        hypothesis = "Test reserved outcome rejection"

        [outcomes.{label}]
        condition = "x > 0"
        decision = "nope"
        reasoning = "nope"

        [result_schema]
        x = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    res = validate_sidecar(sc, sc_path)
    assert not res.ok
    assert any(label in e.message and "reserved" in e.message for e in res.errors)
    assert label in RESERVED_OUTCOME_LABELS
    assert label in NEUTRAL_OUTCOME_LABELS
    assert label in NEUTRAL_OUTCOMES
    assert label not in derive_pass_labels(sc)
    assert is_failure_outcome(sc, label) is False


@pytest.mark.parametrize(
    "bad_check",
    ["", "TODO", "TBD", "N/A", "unknown", "pending", "placeholder", "nil", "null", "${CHECK}", "none", "more data", "check more data", "collect more samples", "needs further study"],
)
def test_undecidable_rejects_placeholders_and_hedges(bad_check: str):
    with pytest.raises(EpistemicOutcomeInvalidError):
        validate_epistemic_outcome_payload(
            "undecidable_with_this_data",
            {"deciding_check": bad_check, "deciding_check_cost": "2 GPU-hours"},
        )


@pytest.mark.parametrize(
    "bad_cost",
    ["", "low", "cheap", "small", "TBD", "0 GPU-hours", {"estimate": 0, "unit": "GPU-hours"}, {"estimate": -1, "unit": "hours"}, {"estimate": 2, "unit": "TODO"}],
)
def test_undecidable_rejects_unquantified_or_zero_cost(bad_cost):
    with pytest.raises(EpistemicOutcomeInvalidError):
        validate_epistemic_outcome_payload(
            "undecidable_with_this_data",
            {
                "deciding_check": "Run held-out temperature sweep across 4 seeds",
                "deciding_check_cost": bad_cost,
            },
        )


def test_undecidable_accepts_quantified_cost_variants(tmp_path: Path):
    out1 = validate_epistemic_outcome_payload(
        "undecidable_with_this_data",
        {
            "deciding_check": "Run 5-seed ablation on held-out split B",
            "deciding_check_cost": {"estimate": 3.5, "unit": "GPU-hours"},
            "rivals": ["H_signal", "H_confound"],
        },
        workspace_root=tmp_path,
    )
    assert out1["deciding_check_cost"]["estimate"] == 3.5

    out2 = validate_epistemic_outcome_payload(
        "undecidable_with_this_data",
        {
            "deciding_check": "Run 5-seed ablation on held-out split B",
            "deciding_check_cost": "4 GPU-hours",
        },
        workspace_root=tmp_path,
    )
    assert out2["deciding_check_cost"] == "4 GPU-hours"


def test_escalated_payload_requires_valid_open_packet(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    # Missing packet fails
    with pytest.raises(EpistemicOutcomeInvalidError):
        validate_epistemic_outcome_payload(
            "escalated", {"escalation_packet_id": "missing-pkt"}, workspace_root=repo
        )

    pkt = create_escalation_packet(
        packet_id="esc-valid-1",
        decision_question="Choose between rerunning with 10x samples or switching estimator?",
        what_was_tried=["Ran 200-step diagnostic on split A; SNR=0.8"],
        evidence_paths=["reports/diag.md"],
        options=[
            {"id": "opt_a", "label": "10x samples", "description": "Collect 10x samples"},
            {"id": "opt_b", "label": "Switch", "description": "Switch to paired estimator"},
        ],
        cost_per_option={"opt_a": "8 GPU-hours", "opt_b": "2 GPU-hours"},
        recommendation="opt_b",
        recommendation_basis="Paired estimator cuts variance by 4x at one-quarter cost",
        blocked_scope={"description": "Blocked on split A model comparison", "stems": ["exp_a"]},
        workspace_root=repo,
    )
    validated = validate_epistemic_outcome_payload(
        "escalated", {"escalation_packet_id": pkt["id"]}, workspace_root=repo
    )
    assert validated["escalation_packet_id"] == "esc-valid-1"

    # Resolved packet fails validation for a new escalated outcome
    for var in ("BTH_AGENT_MODE", "CLAUDE_AGENT", "CLAUDE_AGENT_ID", "AGENT_NAME", "SUBAGENT_ID", "ANTIGRAVITY_AGENT"):
        monkeypatch.delenv(var, raising=False)
    resolve_escalation_packet(
        pkt["id"],
        chosen_option="opt_b",
        resolution_note="Approved paired estimator switch",
        workspace_root=repo,
        interactive_tty=True,
    )
    with pytest.raises(EpistemicOutcomeInvalidError, match="status == 'open'"):
        validate_epistemic_outcome_payload(
            "escalated", {"escalation_packet_id": pkt["id"]}, workspace_root=repo
        )


def test_stopped_no_decision_change_rejects_hedges_and_empty_options():
    with pytest.raises(EpistemicOutcomeInvalidError):
        validate_epistemic_outcome_payload(
            "stopped_no_decision_change",
            {
                "stop_basis": {
                    "decision": "Keep baseline",
                    "remaining_options": ["try seed 99"],
                    "why_unchanged": "diminishing returns",
                }
            },
        )
    with pytest.raises(EpistemicOutcomeInvalidError):
        validate_epistemic_outcome_payload(
            "stopped_no_decision_change",
            {
                "stop_basis": {
                    "decision": "Keep baseline",
                    "remaining_options": [],
                    "why_unchanged": "Upper bound on delta < 0.002 across all grids",
                }
            },
        )


def test_runner_epistemic_two_phase_and_guard_precedence(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(repo)

    # 1. Valid undecidable emission even with sidecar=None (--no-sidecar)
    script_ok = repo / "probe.py"
    script_ok.write_text(
        textwrap.dedent("""
        import json, os
        payload = {
            "epistemic_outcome": {
                "outcome_label": "undecidable_with_this_data",
                "deciding_check": "Run paired permutation check on N=200 held-out examples",
                "deciding_check_cost": {"estimate": 2.0, "unit": "GPU-hours"},
            }
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        """),
        encoding="utf-8",
    )
    rc = run_script(
        [sys.executable, str(script_ok)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        no_sidecar=True,
    )
    assert rc == 0
    runs = read_runs(cat)
    assert len(runs) == 1
    assert runs[0].outcome == "undecidable_with_this_data"
    assert json.loads(runs[0].metadata)["epistemic_outcome"]["deciding_check"].startswith("Run paired")

    # 2. Invalid epistemic emission -> outcome=error, exit=1, structured run_tool envelope
    script_bad = repo / "probe_bad.py"
    script_bad.write_text(
        textwrap.dedent("""
        import json, os
        payload = {
            "epistemic_outcome": {
                "outcome_label": "undecidable_with_this_data",
                "deciding_check": "check more data",
                "deciding_check_cost": "low",
            }
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        """),
        encoding="utf-8",
    )
    env_res = run_tool(
        script_path=str(script_bad),
        project_slug="testproj",
        catalog_dir=str(cat),
        no_sidecar=True,
    )
    assert env_res["ok"] is False
    assert env_res["exit_code"] == 1
    assert env_res["error_code"] == "epistemic_outcome_invalid"
    assert env_res["resolution_hint"]
    assert env_res["outcome"] == "error"

    # 3. [invariants] failure MUST NOT be overridden by epistemic_outcome
    exp_dir = repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    inv_script = exp_dir / "check_inv.py"
    inv_script.write_text(
        textwrap.dedent("""
        import json, os
        payload = {
            "loss": -1.0,
            "epistemic_outcome": {
                "outcome_label": "stopped_no_decision_change",
                "stop_basis": {
                    "decision": "Keep baseline",
                    "remaining_options": ["sweep lr"],
                    "why_unchanged": "Max plausible delta is below decision boundary",
                },
            },
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        """),
        encoding="utf-8",
    )
    (exp_dir / "check_inv.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Loss stays non-negative"
        [invariants.loss_nonneg]
        condition = "loss >= 0"
        reasoning = "Loss must stay non-negative"
        [outcomes.pass]
        condition = "loss < 1"
        decision = "go"
        reasoning = "ok"
        source = "provisional:test"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "residual"
        is_residual = true
        [result_schema]
        loss = "float"
        """),
        encoding="utf-8",
    )
    rc_inv = run_script(
        [sys.executable, str(inv_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc_inv == 0
    inv_runs = [r for r in read_runs(cat) if "check_inv.py" in r.command]
    assert inv_runs[0].outcome == "invariant_fail"

    # 4. Non-zero exit MUST NOT be overridden by epistemic_outcome
    crash_script = repo / "crash_ep.py"
    crash_script.write_text(
        textwrap.dedent("""
        import json, os, sys
        payload = {
            "epistemic_outcome": {
                "outcome_label": "undecidable_with_this_data",
                "deciding_check": "Run exact permutation check on split C",
                "deciding_check_cost": "1 GPU-hour",
            }
        }
        with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
            json.dump(payload, f)
        sys.exit(2)
        """),
        encoding="utf-8",
    )
    rc_crash = run_script(
        [sys.executable, str(crash_script)],
        project_slug="testproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        no_sidecar=True,
    )
    assert rc_crash == 2
    crash_runs = [r for r in read_runs(cat) if "crash_ep.py" in r.command]
    assert crash_runs[0].outcome == "error"


def test_outcome_record_anti_laundering_refuses_bad_runs(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    bad_crash = Run(
        project_slug="testproj",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="failed",
        exit_code=1,
        outcome="error",
    )
    bad_inv = Run(
        project_slug="testproj",
        command="python b.py",
        argv=["python", "b.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="invariant_fail",
    )
    good = Run(
        project_slug="testproj",
        command="python c.py",
        argv=["python", "c.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="marginal",
    )
    for r in (bad_crash, bad_inv, good):
        write_run(r, cat)

    for target_r in (bad_crash, bad_inv):
        with pytest.raises(EpistemicOutcomeInvalidError):
            record_run_epistemic_outcome(
                target_r.id,
                outcome_label="undecidable_with_this_data",
                deciding_check="Run exact ablation on split D",
                deciding_check_cost="2 GPU-hours",
                catalog_dir=cat,
                workspace_root=repo,
            )

    res = record_run_epistemic_outcome(
        good.id,
        outcome_label="undecidable_with_this_data",
        deciding_check="Run exact ablation on split D",
        deciding_check_cost="2 GPU-hours",
        catalog_dir=cat,
        workspace_root=repo,
    )
    assert res["ok"] is True
    assert res["outcome"] == "undecidable_with_this_data"


def test_neutral_evalue_popper_claim_viz_and_requires_pass(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    sc_path = repo / "seq_exp.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Sequential test"
        claim_discriminates = ["H_primary", "H_null"]
        [popper]
        null_pass_rate = 0.05
        alt_pass_rate = 0.80
        stopping_threshold = 20.0
        [outcomes.pass]
        condition = "x > 1"
        decision = "go"
        reasoning = "ok"
        [outcomes.fail]
        condition = "x <= 1"
        decision = "stop"
        reasoning = "fail"
        [result_schema]
        x = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    for lbl in EPISTEMIC_OUTCOME_LABELS:
        assert compute_evalue(sc, lbl) == 1.0

    # Campaign sequential threshold lock & n_excluded & requires_pass_stem & Union Gate
    compact(cat)
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, name="SeqEpistemic", project_slug="testproj", mode="sequential")
        t0 = datetime(2026, 11, 1, tzinfo=UTC)
        r_ep = Run(
            project_slug="testproj",
            command="python seq_exp.py",
            argv=["python", "seq_exp.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=t0,
            status="completed",
            exit_code=0,
            outcome="undecidable_with_this_data",
            sidecar_path=str(sc_path),
            campaign_id=camp.id,
            claim_discriminates=json.dumps(["H_primary", "H_null"]),
            differential_status="passed",
        )
        db.close()
        write_run(r_ep, cat)
        compact(cat)
        db = duckdb.connect(str(cat / "bathos.db"))
        add_run_to_campaign(db, camp.id, r_ep.id, catalog_dir=cat)

        # Threshold must NOT lock on epistemic run
        thresh_row = db.execute("SELECT stopping_threshold FROM campaigns WHERE id=?", [camp.id]).fetchone()
        assert thresh_row is not None
        assert thresh_row[0] is None
        ev_row = db.execute(
            "SELECT evalue FROM campaign_runs WHERE campaign_id=? AND run_id=?", [camp.id, r_ep.id]
        ).fetchone()
        assert ev_row is not None
        assert ev_row[0] == 1.0
        assert _campaign_threshold_met(db, camp.id, 20.0) is False

        rev = review_campaign(db, camp.id, catalog_dir=cat, workspace_root=repo)
        assert rev["popper"]["scripts"][0]["n_effective"] == 0
        assert rev["popper"]["scripts"][0]["n_excluded"] == 1

        # Negative control: epistemic outcome never satisfies requires_pass_stem
        assert check_reproduction_prerequisite("seq_exp", cat) is False

        # Claim gates exclude epistemic outcomes
        claim_path = repo / "test.claim.toml"
        claim_path.write_text(
            textwrap.dedent("""
            [claim]
            headline = "Test"
            kill_condition = "x <= 1"
            kill_condition_satisfiable_by_null = true
            [claim.decision_scope]
            regime = ["r1"]
            [[hypotheses]]
            id = "H_primary"
            label = "Primary"
            [[hypotheses]]
            id = "H_null"
            label = "Null"
            [[claim.union_gate.clauses]]
            id = "C_main"
            description = "Discriminate"
            hypothesis_ids = ["H_primary", "H_null"]
            positive_control = true
            """),
            encoding="utf-8",
        )
        cf = parse_claim(claim_path)
        verdict, uncovered = run_union_gate(db, camp.id, cf, workspace_root=repo, catalog_dir=cat)
        assert verdict == "confounded"
        assert uncovered == ["C_main"]
        diff = differential_confound_check(db, camp.id, cf, workspace_root=repo)
        assert diff["clauses"][0]["status"] == "uncontrolled"
        assert check_decision_scope(db, camp.id, cf)["verdict"] == "uncovered"
        assert factor_coverage_check(db, camp.id, cf, workspace_root=repo, catalog_dir=cat)["errors"] == []

        # Viz E_n trajectory leaves cumulative E_n at 1.0
        traj = compute_en_trajectory(
            [{"run_id": r_ep.id, "seq_position": 1, "outcome": "undecidable_with_this_data", "evalue": 10.0}]
        )
        assert traj[0]["cumulative_en"] == 1.0
    finally:
        db.close()


def test_fold_runs_epistemic_metadata_and_precedence():
    # Normal run still folds metadata == {}
    normal = fold_run(
        [
            {
                "v": 1,
                "eid": "e1",
                "kind": "run.finished",
                "entity": ["run-norm"],
                "ts": "2026-12-01T00:00:00Z",
                "data": {"status": "completed", "exit_code": 0, "outcome": "pass", "metadata": json.dumps({"x": 1})},
            }
        ]
    )
    assert normal["metadata"] == {}

    # Epistemic run preserves metadata["epistemic_outcome"] and resolves (ts, eid) vs postmortem
    ep_payload = {
        "outcome_label": "undecidable_with_this_data",
        "deciding_check": "Run held-out check",
        "deciding_check_cost": "1 GPU-hour",
    }
    folded = fold_run(
        [
            {
                "v": 1,
                "eid": "e1",
                "kind": "run.finished",
                "entity": ["run-ep"],
                "ts": "2026-12-01T00:00:00Z",
                "data": {
                    "status": "completed",
                    "exit_code": 0,
                    "outcome": "marginal",
                    "metadata": json.dumps({"deciding_check_for": "parent-1"}),
                },
            },
            {
                "v": 1,
                "eid": "e2",
                "kind": "run.postmortem_applied",
                "entity": ["run-ep"],
                "ts": "2026-12-01T00:01:00Z",
                "data": {"verdict_override": "fail", "status": "complete"},
            },
            {
                "v": 1,
                "eid": "e3",
                "kind": "run.epistemic_recorded",
                "entity": ["run-ep"],
                "ts": "2026-12-01T00:02:00Z",
                "data": {"outcome": "undecidable_with_this_data", "epistemic_outcome": ep_payload},
            },
        ]
    )
    assert folded["outcome"] == "undecidable_with_this_data"
    assert folded["metadata"]["epistemic_outcome"] == ep_payload
    assert folded["metadata"]["deciding_check_for"] == "parent-1"

    # Later postmortem override wins over earlier run.epistemic_recorded
    folded_pm_wins = fold_run(
        [
            {
                "v": 1,
                "eid": "e1",
                "kind": "run.finished",
                "entity": ["run-ep2"],
                "ts": "2026-12-01T00:00:00Z",
                "data": {"status": "completed", "exit_code": 0, "outcome": "undecidable_with_this_data"},
            },
            {
                "v": 1,
                "eid": "e2",
                "kind": "run.epistemic_recorded",
                "entity": ["run-ep2"],
                "ts": "2026-12-01T00:01:00Z",
                "data": {"outcome": "undecidable_with_this_data", "epistemic_outcome": ep_payload},
            },
            {
                "v": 1,
                "eid": "e3",
                "kind": "run.postmortem_applied",
                "entity": ["run-ep2"],
                "ts": "2026-12-01T00:02:00Z",
                "data": {"verdict_override": "fail", "status": "complete"},
            },
        ]
    )
    assert folded_pm_wins["outcome"] == "fail"
