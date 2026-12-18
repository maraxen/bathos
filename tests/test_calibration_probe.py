"""Tests for calibration & dynamic-range probes and [calibration_gate] (idea-004)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from bathos.calibration_probe import (
    CalibrationProbeSummary,
    evaluate_calibration_gate,
    summarize_calibration_probe,
)
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import BathosErrorCode
from bathos.mcp import calibration_summary_tool, get_run_tool
from bathos.prereg import GateErrorCode, SidecarBundle, gate_check
from bathos.rich_fmt import render_calibration_probe_summary
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import parse_sidecar
from bathos.validate import check_calibration_source_ref, validate_sidecar
from tests._cyclopts_runner import CyclopticRunner

cli_runner = CyclopticRunner()


def _write_sidecar(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.strip() + "\n", encoding="utf-8")
    return path


def _make_cal_run(
    catalog_dir: Path,
    sidecar_path: Path,
    metadata: dict,
    *,
    epistemic_class: str = "calibrating",
    exit_code: int = 0,
    outcome: str = "observed",
    timestamp: datetime | None = None,
    git_hash: str = "abc123",
) -> Run:
    import hashlib

    sha = hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
    r = Run(
        project_slug="proj",
        command="python cal.py",
        argv=["python", "cal.py"],
        git_hash=git_hash,
        git_branch="main",
        git_dirty=False,
        timestamp=timestamp or datetime.now(UTC),
        status="completed",
        exit_code=exit_code,
        outcome=outcome,
        epistemic_class=epistemic_class,
        stage_name="calibration",
        sidecar_path=str(sidecar_path),
        sidecar_sha256=sha,
        metadata=json.dumps(metadata),
    )
    write_run(r, catalog_dir)
    return r


def test_summarize_higher_and_lower_polarity_and_empty_probe(tmp_path: Path) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)

    # 1. Higher-is-better with floor/ceiling + sweep
    sc_hi = _write_sidecar(
        tmp_path / "hi.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "binding separation"
        metric = "score"
        polarity = "higher_is_better"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        saturation_onset_field = "sat"
        sweep_points_field = "rungs"
        expires_after_days = 7.0
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        sat = "float"
        """,
    )
    r_hi = _make_cal_run(
        cat,
        sc_hi,
        {
            "score": 0.8,
            "floor": 0.1,
            "ceiling": 0.9,
            "sat": 0.85,
            "mde": 0.05,
            "rungs": [
                {"level": 1.0, "signal": 0.2, "noise": 0.05},
                {"level": 2.0, "signal": 0.8, "noise": 0.05},
            ],
        },
    )
    s_hi = summarize_calibration_probe(r_hi.id, cat, workspace_root=tmp_path)
    assert s_hi.established is True
    assert s_hi.polarity == "higher_is_better"
    assert s_hi.dynamic_range_span == pytest.approx(0.8)
    assert s_hi.dynamic_range_ratio == pytest.approx(9.0)
    assert s_hi.saturation_onset == pytest.approx(0.85)
    assert len(s_hi.snr_across_range) == 2
    assert s_hi.snr_across_range[1]["snr"] == pytest.approx(14.0)

    # 2. Lower-is-better polarity (positive_ceiling < baseline_floor)
    sc_lo = _write_sidecar(
        tmp_path / "lo.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "RMSD calibration"
        metric = "rmsd"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [result_schema]
        rmsd = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    r_lo = _make_cal_run(cat, sc_lo, {"rmsd": 0.4, "floor": 4.0, "ceiling": 0.5})
    s_lo = summarize_calibration_probe(r_lo.id, cat, workspace_root=tmp_path)
    assert s_lo.established is True
    assert s_lo.polarity == "lower_is_better"
    assert s_lo.dynamic_range_span == pytest.approx(3.5)
    assert s_lo.working_range_min == pytest.approx(0.5)
    assert s_lo.working_range_max == pytest.approx(4.0)

    # 3. Empty [calibrate] quantity="x" with no floor/ceiling and no >=2-rung sweep -> established=False
    sc_empty = _write_sidecar(
        tmp_path / "empty.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "x"
        [result_schema]
        x = "float"
        """,
    )
    r_empty = _make_cal_run(cat, sc_empty, {"x": 1.0})
    s_empty = summarize_calibration_probe(r_empty.id, cat, workspace_root=tmp_path)
    assert s_empty.established is False
    assert "missing_floor_ceiling_and_sweep" in s_empty.uncertain_reasons

    # 4. Zero dynamic range span (ceiling == floor) -> established=False
    r_zero = _make_cal_run(cat, sc_hi, {"score": 0.5, "floor": 0.5, "ceiling": 0.5})
    s_zero = summarize_calibration_probe(r_zero.id, cat, workspace_root=tmp_path)
    assert s_zero.established is False
    assert "zero_dynamic_range_span" in s_zero.uncertain_reasons

    # 5. Polarity inconsistent -> established=False
    r_bad_pol = _make_cal_run(cat, sc_hi, {"score": 0.5, "floor": 0.9, "ceiling": 0.2})
    s_bad_pol = summarize_calibration_probe(r_bad_pol.id, cat, workspace_root=tmp_path)
    assert s_bad_pol.established is False
    assert "polarity_inconsistent" in s_bad_pol.uncertain_reasons

    # 6. Expired probe -> established=False
    r_exp = _make_cal_run(
        cat,
        sc_hi,
        {"score": 0.8, "floor": 0.1, "ceiling": 0.9},
        timestamp=datetime.now(UTC) - timedelta(days=10),
    )
    s_exp = summarize_calibration_probe(r_exp.id, cat, workspace_root=tmp_path)
    assert s_exp.established is False
    assert "calibration_expired" in s_exp.uncertain_reasons


def test_runner_emits_probe_summary_only_when_observed_and_allows_uncertain_probe(
    tmp_path: Path, monkeypatch
) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj")
    (tmp_path / ".bth.toml").write_text('[project]\nslug = "proj"\n', encoding="utf-8")

    # Exploratory calibrating probe with dynamic_range_mode = "uncertain" MUST NOT block!
    probe_script = exp_dir / "probe_range.py"
    probe_script.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        "    json.dump({'signal': 0.5, 'floor': 0.1, 'ceiling': 0.9}, f)\n",
        encoding="utf-8",
    )
    probe_sidecar = _write_sidecar(
        exp_dir / "probe_range.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "signal dynamic range"
        metric = "signal"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        dynamic_range_mode = "uncertain"
        [result_schema]
        signal = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    sc_obj = parse_sidecar(probe_sidecar)
    v_res = validate_sidecar(sc_obj, probe_sidecar, catalog_dir=cat)
    assert v_res.ok, v_res.errors
    g_res = gate_check(
        probe_script,
        SidecarBundle(found=True, path=probe_sidecar, sha256=sc_obj.source_sha256),
        "autonomous",
        catalog_dir=cat,
    )
    assert g_res.ok, g_res.error_payload

    rc = run_script(
        [sys.executable, str(probe_script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        agent_mode="autonomous",
    )
    assert rc == 0
    compact(cat)

    # Check calibration_probe_summary.json emitted & registered
    summary_files = list((tmp_path / "outputs").rglob("calibration_probe_summary.json"))
    assert len(summary_files) == 1
    payload = json.loads(summary_files[0].read_text(encoding="utf-8"))
    assert payload["established"] is False
    assert "dynamic_range_mode_uncertain" in payload["uncertain_reasons"]

    # Check get_run_tool, calibration_summary_tool, CLI, and Rich rendering
    run_id = payload["run_id"]
    run_info = get_run_tool(run_id=run_id, catalog_dir=str(cat), project_root=str(tmp_path))
    assert "calibration_probe" in run_info
    assert run_info["calibration_probe"]["run_id"] == run_id

    summ_dict = calibration_summary_tool(
        run_id=run_id, catalog_dir=str(cat), project_root=str(tmp_path)
    )
    assert summ_dict["metric"] == "signal"

    res = cli_runner.invoke(
        app,
        ["calibration-summary", run_id, "--catalog-dir", str(cat), "--project-root", str(tmp_path)],
    )
    assert res.exit_code == 0
    assert "dynamic_range_mode_uncertain" in res.stdout

    buf = StringIO()
    con = Console(file=buf, force_terminal=False, width=120)
    render_calibration_probe_summary(CalibrationProbeSummary.from_dict(summ_dict), console=con)
    assert "Calibration Probe Summary" in buf.getvalue()

    # Invariant-fail calibrating run MUST NOT emit calibration_probe_summary.json
    inv_script = exp_dir / "probe_inv_fail.py"
    inv_script.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        "    json.dump({'signal': -1.0, 'floor': 0.1, 'ceiling': 0.9}, f)\n",
        encoding="utf-8",
    )
    _write_sidecar(
        exp_dir / "probe_inv_fail.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "signal"
        metric = "signal"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [invariants.positive]
        condition = "signal >= 0"
        reasoning = "non-negative"
        [result_schema]
        signal = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    rc2 = run_script(
        [sys.executable, str(inv_script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        agent_mode="autonomous",
    )
    assert rc2 == 0
    # Only the first run's summary exists
    assert len(list((tmp_path / "outputs").rglob("calibration_probe_summary.json"))) == 1


def test_confirmatory_calibration_gate_failures_and_exempt_guards(tmp_path: Path) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)

    # Probe run marked uncertain
    probe_sc = _write_sidecar(
        exp_dir / "probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "score"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        dynamic_range_mode = "uncertain"
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        [result_schema_meta.score]
        defining_source = "metric.py:10"
        convention = "conv_a"
        """,
    )
    uncertain_probe = _make_cal_run(cat, probe_sc, {"score": 0.5, "floor": 0.1, "ceiling": 0.9})

    # Good established probe run
    good_sc = _write_sidecar(
        exp_dir / "good_probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "score"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        [result_schema_meta.score]
        defining_source = "metric.py:10"
        convention = "conv_a"
        """,
    )
    good_probe = _make_cal_run(cat, good_sc, {"score": 0.8, "floor": 0.1, "ceiling": 0.9})

    # 1. check_calibration_source_ref rejects dynamic_range_mode = "uncertain"
    code, msg, _, _ = check_calibration_source_ref(f"run:{uncertain_probe.id}:score", cat)
    assert code == "calibration_uncertain"
    assert msg is not None

    # 2. Confirmatory sidecar with status = "uncertain" fails gate_check with taxonomy_label
    val_script = exp_dir / "check_val.py"
    val_script.write_text("print('ok')\n", encoding="utf-8")
    val_sc_path = _write_sidecar(
        exp_dir / "check_val.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "score improves"
        [calibration_gate]
        status = "uncertain"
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
        """,
    )
    sc = parse_sidecar(val_sc_path)
    g = gate_check(
        val_script,
        SidecarBundle(found=True, path=val_sc_path, sha256=sc.source_sha256),
        "autonomous",
        catalog_dir=cat,
    )
    assert not g.ok
    assert g.error_payload is not None
    assert g.error_payload.error_code == GateErrorCode.SIDECAR_INVALID
    assert g.error_payload.taxonomy_label == BathosErrorCode.CALIBRATION_GATE_UNMET.value

    # 3. Legacy sidecar annotated with calibration_uncertain=true + exempt override fails
    leg_sc_path = _write_sidecar(
        exp_dir / "legacy_exempt.bth.toml",
        """
        [experiment]
        hypothesis = "legacy annotated"
        [calibration_gate]
        status = "exempt"
        exempt_reason = "Directly observed count"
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
        [result_schema_meta.score]
        calibration_uncertain = true
        """,
    )
    errs, _ = evaluate_calibration_gate(
        parse_sidecar(leg_sc_path), catalog_dir=cat, gate_ready=True
    )
    assert any("cannot override" in m for _, m in errs)

    # 4. Placeholder exempt_reason fails
    placeholder_exempt = _write_sidecar(
        exp_dir / "placeholder_exempt.bth.toml",
        """
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [calibration_gate]
        status = "exempt"
        exempt_reason = "TBD"
        [outcomes.pass]
        condition = "score > 0.5"
        decision = "accept"
        reasoning = "r"
        is_residual = true
        [result_schema]
        score = "float"
        """,
    )
    errs2, _ = evaluate_calibration_gate(
        parse_sidecar(placeholder_exempt), catalog_dir=cat, gate_ready=True
    )
    assert any("exempt_reason" in f for f, _ in errs2)

    # 5. Probe with mismatched convention or wrong metric fails
    mismatch_sc = _write_sidecar(
        exp_dir / "mismatch.bth.toml",
        f"""
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [calibration_gate]
        status = "established"
        probe_run = "{good_probe.id}"
        metrics = ["score"]
        [outcomes.pass]
        condition = "score > 0.5"
        decision = "accept"
        reasoning = "r"
        is_residual = true
        [result_schema]
        score = "float"
        [result_schema_meta.score]
        defining_source = "other.py:1"
        convention = "conv_b"
        """,
    )
    errs3, _ = evaluate_calibration_gate(
        parse_sidecar(mismatch_sc), catalog_dir=cat, workspace_root=tmp_path, gate_ready=True
    )
    assert any("convention" in m for _, m in errs3)


def _validation_gate_sidecar(path: Path, probe_id: str) -> Path:
    return _write_sidecar(
        path,
        f"""
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [calibration_gate]
        status = "established"
        probe_run = "{probe_id}"
        metrics = ["score"]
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
        """,
    )


def test_calibration_gate_metric_coverage_fails_closed_and_runs_with_db(
    tmp_path: Path,
) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)

    empty_metric_sc = _write_sidecar(
        exp_dir / "empty_metric.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [result_schema]
        label = "str"
        floor = "str"
        ceiling = "str"
        """,
    )
    empty_metric_probe = _make_cal_run(
        cat, empty_metric_sc, {"label": "x", "floor": 0.1, "ceiling": 0.9}
    )
    target_sc = _validation_gate_sidecar(exp_dir / "target.bth.toml", empty_metric_probe.id)
    errs, _ = evaluate_calibration_gate(
        parse_sidecar(target_sc), catalog_dir=cat, workspace_root=tmp_path, gate_ready=True
    )
    assert any("do not cover target metric" in m or "not covered" in m for _, m in errs)

    good_sc = _write_sidecar(
        exp_dir / "good_probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "other"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [result_schema]
        other = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    good_probe = _make_cal_run(cat, good_sc, {"other": 0.8, "floor": 0.1, "ceiling": 0.9})
    compact(cat)
    from bathos.index import connect_read

    db = connect_read(cat, read_only=True)
    try:
        db_target = _validation_gate_sidecar(exp_dir / "db_target.bth.toml", good_probe.id)
        db_errs, _ = evaluate_calibration_gate(
            parse_sidecar(db_target),
            catalog_dir=None,
            workspace_root=tmp_path,
            gate_ready=True,
            db=db,
        )
    finally:
        db.close()
    assert any(m == "calibration probe(s) do not cover target metric(s): score" for _, m in db_errs)


def test_calibration_gate_unresolvable_sidecar_fails_closed(tmp_path: Path) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    probe_sc = _write_sidecar(
        exp_dir / "probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "score"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    probe = _make_cal_run(cat, probe_sc, {"score": 0.8, "floor": 0.1, "ceiling": 0.9})
    probe_sc.write_text(
        probe_sc.read_text(encoding="utf-8") + "\n# edited after the run\n",
        encoding="utf-8",
    )

    summary = summarize_calibration_probe(probe.id, cat, workspace_root=tmp_path)
    assert summary.established is False
    assert any(
        "sidecar" in r or "unverifiable" in r or "sha256" in r for r in summary.uncertain_reasons
    )

    target_sc = _validation_gate_sidecar(exp_dir / "target.bth.toml", probe.id)
    errs, _ = evaluate_calibration_gate(
        parse_sidecar(target_sc), catalog_dir=cat, workspace_root=tmp_path, gate_ready=True
    )
    assert any(
        "unverifiable" in m or "sha256" in m or "changed since the run" in m for _, m in errs
    )


def test_calibration_gate_excluded_levels_match_declared_factor_keys(tmp_path: Path) -> None:
    cat = tmp_path / "cat"
    init_catalog(cat)
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)

    nested_probe_sc = _write_sidecar(
        exp_dir / "nested_probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "score"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [factors.levels]
        temp = ["300K", "400K"]
        [factors.excluded_levels.temp]
        "400K" = "unstable"
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    nested_probe = _make_cal_run(cat, nested_probe_sc, {"score": 0.8, "floor": 0.1, "ceiling": 0.9})
    nested_target = _write_sidecar(
        exp_dir / "nested_target.bth.toml",
        f"""
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [calibration_gate]
        status = "established"
        probe_run = "{nested_probe.id}"
        metrics = ["score"]
        [factors.levels]
        temp = ["300K", "400K"]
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
        """,
    )
    nested_errs, _ = evaluate_calibration_gate(
        parse_sidecar(nested_target), catalog_dir=cat, workspace_root=tmp_path, gate_ready=True
    )
    assert any("excluded" in m for _, m in nested_errs)

    flat_probe_sc = _write_sidecar(
        exp_dir / "flat_probe.bth.toml",
        """
        [experiment]
        stage_name = "calibration"
        [calibrate]
        quantity = "snr"
        metric = "score"
        baseline_floor_field = "floor"
        positive_ceiling_field = "ceiling"
        [factors.levels]
        temp = ["300K", "400K"]
        [factors.excluded_levels]
        "400K" = "unstable"
        [result_schema]
        score = "float"
        floor = "float"
        ceiling = "float"
        """,
    )
    flat_probe = _make_cal_run(cat, flat_probe_sc, {"score": 0.8, "floor": 0.1, "ceiling": 0.9})
    flat_target = _write_sidecar(
        exp_dir / "flat_target.bth.toml",
        f"""
        [experiment]
        stage_name = "validation"
        hypothesis = "h"
        [calibration_gate]
        status = "established"
        probe_run = "{flat_probe.id}"
        metrics = ["score"]
        [factors.levels]
        temp = ["300K", "400K"]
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
        """,
    )
    flat_errs, _ = evaluate_calibration_gate(
        parse_sidecar(flat_target), catalog_dir=cat, workspace_root=tmp_path, gate_ready=True
    )
    assert any("excluded" in m for _, m in flat_errs)
