"""Tests for WP18: Outcome- and class-aware union gate (§7.1, §7.2, laundering tripwire, D7 shadow)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from cisternal.telemetry.pipeline import shutdown_pipeline

from bathos.campaigns import conclude_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import parse_claim, register_claim, run_union_gate
from bathos.compact import compact
from bathos.schema import Run


def _write_claim_toml(path: Path) -> Path:
    content = """[claim]
headline = "Primary beats null"
kill_condition = "Primary fails"
kill_condition_satisfiable_by_null = false
regime = "seed=1..3"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"
predicted_signature = "acc > 0.8"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"
predicted_signature = "acc <= 0.5"

[[assumptions]]
id = "A1"
label = "Clean data"

[[confounds]]
id = "C1"
label = "Seed variance"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "discriminates"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main confirmatory clause"
hypothesis_ids = ["H_primary", "H_null"]
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _setup_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fake_home")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".bth.toml").write_text('[project]\nname = "wp18"\nslug = "wp18"\n', encoding="utf-8")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    claim_path = _write_claim_toml(ws / ".bth" / "claims" / "main.claim.toml")
    return ws, cat, claim_path


def test_nc_failing_run_contradicts_clause_and_no_longer_covers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """NC (§7.1): member run with outcome='fail' and matching claim_discriminates -> contradicted, not covered."""
    from bathos.claim import run_union_gate_detailed

    ws, cat, claim_path = _setup_workspace(tmp_path, monkeypatch)
    claim = parse_claim(claim_path)

    r_fail = Run(
        id="run-fail-1",
        project_slug="wp18",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="fail",
        epistemic_class="confirmatory",
        stage_name="validation",
        claim_discriminates=json.dumps(["H_primary", "H_null"]),
    )
    write_run(r_fail, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, project_slug="wp18", name="fail_camp", mode="confirmation")
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [camp.id, r_fail.id],
        )
        db.commit()
        register_claim(claim_path, camp.id, db, ws, catalog_dir=cat)

        verdict, uncovered = run_union_gate(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert verdict == "confounded"
        assert "C_main" in uncovered

        detail = run_union_gate_detailed(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert detail.verdict == "confounded"
        assert detail.legacy_verdict == "covered"
        assert "C_main" in detail.contradicted_clauses
        assert detail.clause_verdicts["C_main"] == "contradicted"

        conclude_campaign(
            db,
            camp.id,
            conclusion="Testing fail contradiction",
            outcome_label="pass",
            workspace_root=ws,
            catalog_dir=cat,
        )
        cov_file = cat / "sidecars" / camp.id / f"claim_coverage_{camp.id}.json"
        cov_data = json.loads(cov_file.read_text(encoding="utf-8"))
        assert "C_main" in cov_data["contradicted_clauses"]
        assert cov_data["verdict_blocked"] is True
    finally:
        db.close()


def test_nc_exploratory_run_does_not_cover_confirmatory_clause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """NC (§7.2): epistemic_class='exploratory' run on a confirmatory clause does NOT cover the clause."""
    from bathos.claim import run_union_gate_detailed

    ws, cat, claim_path = _setup_workspace(tmp_path, monkeypatch)
    claim = parse_claim(claim_path)

    r_exp = Run(
        id="run-exp-1",
        project_slug="wp18",
        command="python exp.py",
        argv=["python", "exp.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        epistemic_class="exploratory",
        stage_name="exploration",
        claim_discriminates=json.dumps(["H_primary", "H_null"]),
    )
    write_run(r_exp, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, project_slug="wp18", name="exp_camp", mode="confirmation")
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [camp.id, r_exp.id],
        )
        db.commit()

        verdict, uncovered = run_union_gate(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert verdict == "confounded"
        assert "C_main" in uncovered

        detail = run_union_gate_detailed(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert detail.legacy_verdict == "covered"
        assert r_exp.id in detail.exploratory_excluded_runs
        assert detail.contradicted_clauses == []
    finally:
        db.close()


def test_nc_laundering_tripwire_raised_at_gate_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """NC: confirmatory sidecar matching prior exploratory run by script_sha256 triggers tripwire at gate time."""
    from bathos.claim import LaunderingTripwireError, run_union_gate_detailed

    ws, cat, claim_path = _setup_workspace(tmp_path, monkeypatch)
    claim = parse_claim(claim_path)

    exp_dir = ws / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    script_bytes = b"print('shared script')\n"
    script_sha = hashlib.sha256(script_bytes).hexdigest()

    sc_exp = exp_dir / "explore_run.bth.toml"
    sc_exp.write_text(
        '[experiment]\nstage_name = "exploration"\nquestion = "q"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    sc_conf = exp_dir / "confirm_run.bth.toml"
    sc_conf.write_text(
        '[experiment]\nstage_name = "validation"\nhypothesis = "h"\nnovel = true\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )

    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    r_prior_exp = Run(
        id="run-prior-exp",
        project_slug="wp18",
        command="python scripts/experiments/explore_run.py",
        argv=["python", "scripts/experiments/explore_run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        timestamp=t0,
        status="completed",
        exit_code=0,
        outcome="observed",
        epistemic_class="exploratory",
        stage_name="exploration",
        script_sha256=script_sha,
        sidecar_path=str(sc_exp),
        sidecar_sha256=hashlib.sha256(sc_exp.read_bytes()).hexdigest(),
    )
    r_conf = Run(
        id="run-conf-laundered",
        project_slug="wp18",
        command="python scripts/experiments/confirm_run.py",
        argv=["python", "scripts/experiments/confirm_run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        timestamp=t0 + timedelta(minutes=5),
        status="completed",
        exit_code=0,
        outcome="pass",
        epistemic_class="confirmatory",
        stage_name="validation",
        script_sha256=script_sha,
        sidecar_path=str(sc_conf),
        sidecar_sha256=hashlib.sha256(sc_conf.read_bytes()).hexdigest(),
        claim_discriminates=json.dumps(["H_primary", "H_null"]),
    )
    write_run(r_prior_exp, cat)
    write_run(r_conf, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, project_slug="wp18", name="launder_camp", mode="confirmation")
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [camp.id, r_conf.id],
        )
        db.commit()

        verdict, uncovered = run_union_gate(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert verdict == "confounded"
        assert "C_main" in uncovered

        detail = run_union_gate_detailed(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert detail.legacy_verdict == "covered"
        assert len(detail.laundering_tripwires) == 1
        assert detail.laundering_tripwires[0]["run_id"] == r_conf.id
        assert detail.laundering_tripwires[0]["prior_exploratory_run_id"] == r_prior_exp.id
        assert detail.laundering_tripwires[0]["script_sha256"] == script_sha

        with pytest.raises(LaunderingTripwireError):
            run_union_gate_detailed(
                db,
                camp.id,
                claim,
                workspace_root=ws,
                catalog_dir=cat,
                raise_on_laundering=True,
            )
    finally:
        db.close()


def test_shadow_mode_dual_emission_in_gate_ladder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Decision D7: existing campaigns emit both legacy and new verdicts through gate_ladder shadow."""
    from bathos.claim import run_union_gate_detailed
    from bathos.parity.gate_ladder import flush_shadow_pipeline

    ws, cat, claim_path = _setup_workspace(tmp_path, monkeypatch)
    claim = parse_claim(claim_path)
    shadow_log = tmp_path / "shadow_log"

    r_fail = Run(
        id="run-shadow-fail",
        project_slug="wp18",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="fail",
        epistemic_class="confirmatory",
        stage_name="validation",
        claim_discriminates=json.dumps(["H_primary", "H_null"]),
    )
    write_run(r_fail, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, project_slug="wp18", name="shadow_camp", mode="confirmation")
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [camp.id, r_fail.id],
        )
        db.commit()

        detail = run_union_gate_detailed(
            db,
            camp.id,
            claim,
            workspace_root=ws,
            catalog_dir=cat,
            shadow_log_dir=shadow_log,
        )
        flush_shadow_pipeline()
        assert detail.shadow_emitted is True
    finally:
        shutdown_pipeline()
        db.close()

    ndjson_files = list(shadow_log.rglob("*.jsonl")) + list(shadow_log.rglob("*.ndjson"))
    assert ndjson_files, f"Expected shadow telemetry files in {shadow_log}"
    records = [
        json.loads(line)
        for p in ndjson_files
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    shadow_verdicts = [r for r in records if r.get("name") == "shadow.verdict"]
    assert shadow_verdicts
    sv = shadow_verdicts[-1]
    fields = sv["fields"]
    assert fields["feature"] == "claim.union_gate"
    v_obj = fields["verdict"]
    assert v_obj["legacy_verdict"] == "covered"
    assert v_obj["new_verdict"] == "confounded"
    assert "C_main" in v_obj["contradicted_clauses"]


@pytest.mark.parametrize(
    ("case_name", "status", "outcome", "epistemic_class"),
    [
        ("empty_outcome", "completed", "", "confirmatory"),
        ("unknown_outcome", "completed", "unknown", "confirmatory"),
        ("running_status", "running", "pass", "confirmatory"),
        ("failed_status", "failed", "pass", "confirmatory"),
        ("spike_class", "completed", "pass", "spike"),
        ("calibrating_class", "completed", "pass", "calibrating"),
        ("legacy_class", "completed", "pass", "legacy"),
        ("empty_class", "completed", "pass", ""),
    ],
)
def test_nc_non_verdict_non_terminal_and_non_confirmatory_do_not_cover_regular_or_pos_ctrl_clauses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    status: str,
    outcome: str,
    epistemic_class: str,
) -> None:
    """P0 #4: '', 'unknown', non-completed status, and spike/calibrating/legacy/'' never cover confirmatory clauses."""
    from bathos.checker import hash_dependency_lock
    from bathos.claim import run_union_gate_detailed

    case_dir = tmp_path / case_name
    case_dir.mkdir(parents=True, exist_ok=True)
    ws, cat, _claim_path = _setup_workspace(case_dir, monkeypatch)
    (ws / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    lock_hash = hash_dependency_lock(ws)

    claim_path = ws / ".bth" / "claims" / "pos_and_reg.claim.toml"
    claim_path.write_text(
        """[claim]
headline = "Primary beats null"
kill_condition = "Primary fails"
kill_condition_satisfiable_by_null = true
regime = "seed=1..3"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"
predicted_signature = "acc > 0.8"

[[hypotheses]]
id = "H_null_misspec"
label = "Misspec null hypothesis"
predicted_signature = "acc <= 0.5"

[[assumptions]]
id = "A1"
label = "Clean data"

[[confounds]]
id = "C1"
label = "Seed variance"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_reg"
description = "Regular confirmatory clause"
hypothesis_ids = ["H_primary", "H_null_misspec"]

[[claim.union_gate.clauses]]
id = "C_pos"
description = "Positive control confirmatory clause"
hypothesis_ids = ["H_primary", "H_null_misspec"]
positive_control = true
""",
        encoding="utf-8",
    )
    claim = parse_claim(claim_path)

    run = Run(
        id=f"run-{case_name}",
        project_slug="wp18",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        status=status,
        exit_code=0 if status == "completed" else 1,
        outcome=outcome,
        epistemic_class=epistemic_class,
        stage_name="validation",
        differential_status="passed",
        dependency_lock_sha256=lock_hash,
        claim_discriminates=json.dumps(["H_primary", "H_null_misspec"]),
    )
    write_run(run, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, project_slug="wp18", name=f"nc_{case_name}", mode="confirmation")
        db.execute(
            "INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)",
            [camp.id, run.id],
        )
        db.commit()

        detail = run_union_gate_detailed(db, camp.id, claim, workspace_root=ws, catalog_dir=cat)
        assert detail.verdict == "confounded", f"{case_name} unexpectedly covered: {detail}"
        assert set(detail.uncovered_clauses) == {"C_reg", "C_pos"}
        assert detail.clause_verdicts["C_reg"] == "uncovered"
        assert detail.clause_verdicts["C_pos"] == "uncovered"
    finally:
        db.close()
