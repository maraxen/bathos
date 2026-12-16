"""Tests for Fractional Margin-Burn Ratchets (#4023, spec r1, NC-1..NC-8)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from bathos.campaigns import (
    add_run_to_campaign,
    conclude_campaign,
    connect_catalog_db,
    create_campaign,
    get_campaign,
    review_campaign,
)
from bathos.catalog import init_catalog, read_runs, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.config import (
    RatchetConfig,
    load_project_config,
    load_ratchet_config,
    parse_ratchet_config,
)
from bathos.corpus import applicable_cards, build_context, load_corpus
from bathos.errors import (
    BathosErrorCode,
    MarginBurnUnattestedError,
    RatchetBaselineError,
    RatchetConfigError,
)
from bathos.linter import IssueSeverity, check_ratchet_checks, lint_project
from bathos.mcp import (
    _classify_discovered_toml,
    campaign_conclude_tool,
    mcp_campaign_conclude_tool,
    validate_sidecar_tool,
)
from bathos.obligations import (
    DEFAULT_ON,
    TRIGGERS,
    WIRED_TRIGGERS,
    discharge_validated,
    list_obligations,
    open_obligation,
)
from bathos.postmortem import parse_postmortem, validate_postmortem
from bathos.ratchet import evaluate_run_ratchet, resolve_ratchet_gates
from bathos.rich_fmt import render_campaign_review
from bathos.runlog.fold_runs import fold_run
from bathos.runlog.ingest import run_ingest
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import Sidecar, SidecarError, parse_sidecar
from bathos.validate import validate_sidecar
from tests._cyclopts_runner import CyclopticRunner

cli_runner = CyclopticRunner()

_SCRIPT = textwrap.dedent("""
    import json, os, sys
    p = os.environ.get("BTH_RESULTS_PATH")
    if p:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(json.loads(sys.argv[1]), f)
""")


def _init_git_project(root: Path, slug: str = "ratproj", extra_toml: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True)
    (root / ".bth.toml").write_text(
        f'[project]\nslug = "{slug}"\nroot = "{root}"\n{extra_toml}',
        encoding="utf-8",
    )
    return root


def _seed_run(
    catalog_dir: Path,
    run_id: str,
    *,
    project_slug: str = "ratproj",
    status: str = "completed",
    exit_code: int = 0,
    outcome: str = "pass",
    metadata: dict | None = None,
    sidecar_path: str = "",
    sidecar_sha256: str = "",
    campaign_id: str = "",
) -> Run:
    run = Run(
        id=run_id,
        project_slug=project_slug,
        command="python scripts/benchmarks/bench.py",
        argv=["python", "scripts/benchmarks/bench.py"],
        git_hash="deadbeef",
        git_branch="main",
        git_dirty=False,
        timestamp="2026-12-15T12:00:00+00:00",
        duration_s=1.0,
        exit_code=exit_code,
        status=status,
        output_paths=[],
        tags=[],
        metadata=json.dumps(metadata or {}),
        outcome=outcome,
        sidecar_path=sidecar_path,
        sidecar_sha256=sidecar_sha256,
        campaign_id=campaign_id,
    )
    write_run(run, catalog_dir)
    return run


def _exec_run(
    ws: Path,
    cat: Path,
    script_py: Path,
    payload: dict,
    *,
    log_mode: bool = False,
) -> Run:
    rc = run_script(
        argv=[sys.executable, str(script_py), json.dumps(payload)],
        project_slug="ratproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=ws,
    )
    assert rc == 0
    if log_mode:
        from bathos.runlog.index import connect_read
        from bathos.validate import read_run_result_metadata

        run_ingest(cat)
        rcon = connect_read(cat)
        try:
            row = rcon.execute(
                "SELECT id, project_slug, command, git_hash, git_branch, git_dirty, timestamp, "
                "duration_s, exit_code, status, outcome, sidecar_path, sidecar_sha256, campaign_id "
                "FROM runs ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
            assert row is not None
            r_obj = Run(
                id=row[0],
                project_slug=row[1],
                command=row[2],
                argv=[],
                git_hash=row[3],
                git_branch=row[4],
                git_dirty=bool(row[5]),
                timestamp=row[6],
                duration_s=float(row[7] or 0.0),
                exit_code=int(row[8] or 0),
                status=row[9],
                output_paths=[],
                tags=[],
                metadata="{}",
                outcome=row[10],
                sidecar_path=row[11] or "",
                sidecar_sha256=row[12] or "",
                campaign_id=row[13] or "",
            )
            meta_dict = read_run_result_metadata(r_obj, cat, db=rcon)
            r_obj.metadata = json.dumps(meta_dict)
            return r_obj
        finally:
            rcon.close()
    runs = sorted(read_runs(cat), key=lambda r: r.timestamp, reverse=True)
    assert runs
    return runs[0]


# ── Error taxonomy & config ───────────────────────────────────────────────────


def test_ratchet_error_codes_and_config_parsing(tmp_path: Path):
    assert RatchetConfigError.code == BathosErrorCode.INVALID_PARAM
    assert RatchetBaselineError.code == BathosErrorCode.RATCHET_BASELINE_INVALID
    assert MarginBurnUnattestedError.code == BathosErrorCode.MARGIN_BURN_UNATTESTED

    cfg = parse_ratchet_config(
        {
            "enabled": True,
            "enforce": True,
            "max_margin_burn_warn": 0.05,
            "max_margin_burn_gate": 0.12,
            "max_utilization_warn": 0.75,
            "max_utilization_gate": 0.90,
            "max_remaining_burn_warn": 0.40,
            "max_remaining_burn_gate": 0.60,
        }
    )
    assert cfg.enabled is True
    assert cfg.enforce is True
    assert cfg.max_margin_burn_gate == pytest.approx(0.12)

    with pytest.raises(RatchetConfigError, match="sidecar-only"):
        parse_ratchet_config({"baseline_ref": "run12345"})
    with pytest.raises(RatchetConfigError, match="unknown"):
        parse_ratchet_config({"bogus": 1})
    with pytest.raises(RatchetConfigError, match="finite number"):
        parse_ratchet_config({"max_margin_burn_gate": True})

    ws = _init_git_project(
        tmp_path / "ws",
        extra_toml="\n[ratchet]\nenabled = true\nmax_margin_burn_gate = 0.12\n",
    )
    pcfg = load_project_config(ws / ".bth.toml")
    assert pcfg.ratchet["enabled"] is True
    assert load_ratchet_config(ws).max_margin_burn_gate == pytest.approx(0.12)

    # _classify_discovered_toml enforces .bth.toml & artifact rejections
    art = ws / "claim.bth.toml"
    art.write_text('[claim]\nheadline = "h"\n[ratchet]\nenabled = true\n', encoding="utf-8")
    entry, _checked, passed, _ = _classify_discovered_toml(art)
    assert passed is False
    assert "[ratchet]" in entry["errors"][0]


# ── Sidecar parsing, benchmark ergonomics, & NC-7 breakdown auto-harvest ─────


def test_nc7_breakdown_wildcard_harvest_and_collision_rules(tmp_path: Path):
    sidecar_path = tmp_path / "bench.bth.toml"
    sidecar_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = "base1234"
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50 ns/day"

            [breakdown]
            unit = "trajectory"

            [breakdown.aggregates."force_*"]
            direction = "max"
            bound = 0.05

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15

            [ratchet.gates.force_rmse]
            op = "upper"
            limit = 0.04
            safe_origin = 0.0

            [outcomes.pass]
            condition = "ns_per_day > 0"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "ns_per_day <= 0"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
            force_max = "float"
            force_rmse__worst_unit = "str"
            force_rmse__second = "float"
            force_rmse__median = "float"
            force_rmse__n_units = "int"
            force_rmse__n_over = "int"
            force_max__worst_unit = "str"
            force_max__second = "float"
            force_max__median = "float"
            force_max__n_units = "int"
            force_max__n_over = "int"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sidecar_path)
    assert sc.ratchet is not None
    assert sc.ratchet.baseline_ref == "base1234"
    assert sc.ratchet.objective == "ns_per_day"
    assert sc.ratchet.objective_direction == "max"

    # Round-trip declaration hydration
    rebuilt = Sidecar.from_declaration(sc.to_declaration())
    assert rebuilt.ratchet is not None
    assert rebuilt.ratchet.gates["force_rmse"].limit == pytest.approx(0.04)

    gates, conflicts = resolve_ratchet_gates(sc)
    assert not conflicts
    assert set(gates) == {"force_rmse", "force_max"}
    assert gates["force_rmse"].limit == pytest.approx(0.04)  # stricter min(0.05, 0.04)
    assert gates["force_rmse"].safe_origin == pytest.approx(0.0)
    assert gates["force_max"].limit == pytest.approx(0.05)

    # Opposite polarity collision fails validate_sidecar
    bad_path = tmp_path / "bad.bth.toml"
    bad_path.write_text(
        sidecar_path.read_text(encoding="utf-8").replace('op = "upper"', 'op = "lower"'),
        encoding="utf-8",
    )
    res = validate_sidecar(parse_sidecar(bad_path), sidecar_path=bad_path)
    assert res.ok is False
    assert any("polarity mismatch" in e.message for e in res.errors)

    # Non-numeric gate metric in [result_schema] fails validate_sidecar
    bad_schema = tmp_path / "bad_schema.bth.toml"
    bad_schema.write_text(
        sidecar_path.read_text(encoding="utf-8").replace(
            'force_rmse = "float"', 'force_rmse = "str"'
        ),
        encoding="utf-8",
    )
    res_schema = validate_sidecar(parse_sidecar(bad_schema), sidecar_path=bad_schema)
    assert res_schema.ok is False
    assert any("non-numeric" in e.message for e in res_schema.errors)

    # Debug sidecars reject [ratchet]
    dbg = tmp_path / "dbg.bth.toml"
    dbg.write_text(
        '[debug]\nsymptom = "s"\nsuspected_cause = "c"\nverification = "v"\n'
        '[ratchet]\n[ratchet.gates.x]\nop = "upper"\nlimit = 1.0\n[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    with pytest.raises(SidecarError, match="only allowed on"):
        parse_sidecar(dbg)


# ── NC-1..NC-4, NC-6, NC-8 Core Math & Ceilings ──────────────────────────────


def test_nc1_nc2_nc3_nc4_nc6_nc8_core_ratchet_math(tmp_path: Path):
    sc_path = tmp_path / "opt.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = "base1234"
            metric = "ns_per_day"
            target = "> 40"

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15
            max_utilization_warn = 0.80
            max_utilization_gate = 0.85

            [ratchet.gates.force_rmse]
            op = "upper"
            limit = 0.05
            safe_origin = 0.0

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)

    # NC-1: +23% speed while burning force_rmse 50% -> 70% (+0.20 > 0.15)
    ev1 = evaluate_run_ratchet(
        sc,
        {"ns_per_day": 49.2, "force_rmse": 0.035},
        base_results={"ns_per_day": 40.0, "force_rmse": 0.025},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev1 is not None
    assert ev1.status == "gate_exceeded"
    assert ev1.pareto_quadrant == "headroom_tradeoff"
    assert ev1.max_margin_burn == pytest.approx(0.20)
    assert ev1.objective_rel_gain == pytest.approx(0.23)

    # NC-3: +23% speed AND lowers force_rmse 0.025 -> 0.018 (burn = -0.14)
    ev3 = evaluate_run_ratchet(
        sc,
        {"ns_per_day": 49.2, "force_rmse": 0.018},
        base_results={"ns_per_day": 40.0, "force_rmse": 0.025},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev3 is not None
    assert ev3.status == "clean"
    assert ev3.pareto_quadrant == "strict_improvement"
    assert ev3.max_margin_burn == pytest.approx(-0.14)

    # NC-2: Standalone / deferred absolute utilization (0.0445 / 0.05 = 0.89 > 0.85)
    ev2 = evaluate_run_ratchet(
        sc,
        {"ns_per_day": 49.2, "force_rmse": 0.0445},
        baseline_status="deferred",
        baseline_reason="BTH_NO_INGEST=1",
    )
    assert ev2 is not None
    assert ev2.max_utilization == pytest.approx(0.89)
    assert ev2.status == "gate_exceeded"
    assert ev2.pareto_quadrant == "standalone_limit_only"

    # W3: project ceiling tightens sidecar threshold
    ev_ceil = evaluate_run_ratchet(
        sc,
        {"ns_per_day": 45.0, "force_rmse": 0.029},  # +0.08 burn (< 0.10 sidecar, > 0.05 project)
        base_results={"ns_per_day": 40.0, "force_rmse": 0.025},
        baseline_run_id="base12345678",
        baseline_status="ok",
        project_cfg=RatchetConfig(
            enabled=True, max_margin_burn_warn=0.04, max_margin_burn_gate=0.05
        ),
    )
    assert ev_ceil is not None
    assert ev_ceil.status == "gate_exceeded"

    # NC-4: limit=0.0 (no safe_origin) + pre-breached baseline (-0.10 -> -0.02 vs +0.02 vs 0->0)
    zero_sc_path = tmp_path / "zero.bth.toml"
    zero_sc_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = "base1234"
            metric = "speed"
            target = "> 1"

            [ratchet]
            [ratchet.gates.drift]
            op = "upper"
            limit = 0.0
        """),
        encoding="utf-8",
    )
    zero_sc = parse_sidecar(zero_sc_path)
    # Moving from +0.10 (d_base=-0.10) to +0.02 (d_cand=-0.02): still out of bounds!
    ev4a = evaluate_run_ratchet(
        zero_sc,
        {"speed": 2.0, "drift": 0.02},
        base_results={"speed": 1.0, "drift": 0.10},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev4a is not None
    assert ev4a.status == "headroom_breach"
    assert ev4a.pareto_quadrant != "strict_improvement"
    assert ev4a.gates[0].gate_status == "headroom_breach"
    assert ev4a.gates[0].span_mode == "baseline_relative"

    # Moving from +0.10 (d_base=-0.10) to -0.02 (d_cand=+0.02): recovered inside!
    ev4b = evaluate_run_ratchet(
        zero_sc,
        {"speed": 1.0, "drift": -0.02},
        base_results={"speed": 1.0, "drift": 0.10},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev4b is not None
    assert ev4b.status == "clean"
    assert ev4b.gates[0].gate_status == "headroom_recovered"

    # d_base == d_cand == 0 -> zero_headroom_flat
    ev4c = evaluate_run_ratchet(
        zero_sc,
        {"speed": 1.0, "drift": 0.0},
        base_results={"speed": 1.0, "drift": 0.0},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev4c is not None
    assert ev4c.gates[0].gate_status == "zero_headroom_flat"
    assert ev4c.gates[0].remaining_headroom_burn == 0.0

    # NC-6: Two-sided, lower-bounded, & separate remaining-burn scale + None-safe burned_gates sort
    nc6_path = tmp_path / "nc6.bth.toml"
    nc6_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = "base1234"
            metric = "speed"
            target = "> 1"

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15

            [ratchet.gates.sym_err]
            op = "two_sided"
            lower = -0.05
            upper = 0.05

            [ratchet.gates.acc]
            op = "lower"
            limit = 0.90
            safe_origin = 1.0

            [ratchet.gates.rel_floor]
            op = "lower"
            limit = 50.0
        """),
        encoding="utf-8",
    )
    nc6_sc = parse_sidecar(nc6_path)
    ev6 = evaluate_run_ratchet(
        nc6_sc,
        {"speed": 2.0, "sym_err": -0.04, "acc": 0.92, "rel_floor": 52.0},
        base_results={"speed": 1.0, "sym_err": 0.01, "acc": 0.96, "rel_floor": 60.0},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev6 is not None
    by_m = {g.metric: g for g in ev6.gates}
    assert by_m["sym_err"].margin_burn == pytest.approx(0.60)
    assert by_m["acc"].margin_burn == pytest.approx(0.40)
    # rel_floor is baseline_relative (rem_burn = (10-2)/10 = 0.80); must NOT trigger max_margin_burn_gate
    assert by_m["rel_floor"].span_mode == "baseline_relative"
    assert by_m["rel_floor"].margin_burn is None
    assert by_m["rel_floor"].remaining_headroom_burn == pytest.approx(0.80)
    assert by_m["rel_floor"].gate_status == "clean"
    assert [bg["metric"] for bg in ev6.burned_gates] == ["sym_err", "acc"]

    # NC-8: NaN / bool / missing metric fails closed & None-safe burned_gates sort handles None margin_burn
    ev8 = evaluate_run_ratchet(
        nc6_sc,
        {"speed": 2.0, "sym_err": float("nan"), "acc": True, "rel_floor": 52.0},
        base_results={"speed": 1.0, "sym_err": 0.01, "acc": 0.96, "rel_floor": 60.0},
        baseline_run_id="base12345678",
        baseline_status="ok",
    )
    assert ev8 is not None
    assert ev8.status == "metric_missing"
    assert set(ev8.missing_gates) == {"sym_err", "acc"}
    # allow_nan=False clean
    dumped = json.dumps(ev8.to_dict(), allow_nan=False)
    assert "NaN" not in dumped


# ── Runner, BTH_NO_INGEST=1, Obligations, Postmortem, & Log-Mode Fold ─────────


def test_runner_log_mode_obligations_postmortem_and_no_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # C4: DEFAULT_ON untouched
    assert set(DEFAULT_ON) == {"near_bound"}
    assert "margin_burn" in TRIGGERS
    assert "margin_burn" in WIRED_TRIGGERS

    ws = _init_git_project(tmp_path / "ws")
    assign_project_id(ws)
    register_main_root(ws)
    (ws / ".gitignore").write_text("/.bth/log/\n")

    cat = tmp_path / "catalog"
    init_catalog(cat)
    cutover_marker_path(cat).write_text(
        json.dumps(
            {"at": "2020-01-01T00:00:00Z", "bathos": "test", "attempt": "t", "segments": []}
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(ws)

    # Seed baseline run via legacy/compact -> ingest into log index
    scripts_dir = ws / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    script_py = scripts_dir / "opt_bench.py"
    script_py.write_text(_SCRIPT, encoding="utf-8")

    base_sc = scripts_dir / "opt_bench.bth.toml"
    base_sc.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = ""
            metric = "ns_per_day"
            target = "> 40"

            [outcomes.pass]
            condition = "ns_per_day >= 40"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "ns_per_day < 40"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
        """),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=ws, check=True)

    base_run = _exec_run(
        ws,
        cat,
        script_py,
        {"ns_per_day": 40.0, "force_rmse": 0.025},
        log_mode=True,
    )

    # Now add [ratchet] pointing at base_run.id[:12]
    base_sc.write_text(
        textwrap.dedent(f"""
            [benchmark]
            baseline_ref = "{base_run.id[:12]}"
            metric = "ns_per_day"
            target = "> 40"

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15
            max_utilization_warn = 0.80

            [ratchet.gates.force_rmse]
            op = "upper"
            limit = 0.05
            safe_origin = 0.0

            [outcomes.pass]
            condition = "ns_per_day >= 40"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "ns_per_day < 40"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
        """),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ratchet"], cwd=ws, check=True)

    cand_run = _exec_run(
        ws,
        cat,
        script_py,
        {"ns_per_day": 49.2, "force_rmse": 0.035},
        log_mode=True,
    )
    cand_meta = json.loads(cand_run.metadata)
    assert cand_meta["ratchet"]["status"] == "gate_exceeded"
    assert cand_meta["ratchet"]["pareto_quadrant"] == "headroom_tradeoff"

    # Verify fold_run preserves metadata["ratchet"]
    from bathos.runlog.index import connect_read
    from bathos.runlog.ingest import _fetch_events_by_entity_key

    rcon = connect_read(cat)
    try:
        evs = _fetch_events_by_entity_key(rcon, [cand_run.id])
    finally:
        rcon.close()
    folded = fold_run(evs)
    assert folded is not None
    assert folded["metadata"]["ratchet"]["status"] == "gate_exceeded"

    # Verify margin_burn obligation opened
    obs = list_obligations(ws, entity_id=cand_run.id, open_only=True)
    assert any(o.trigger == "margin_burn" for o in obs)

    # Verify postmortem discharge works without [fork] and rejects placeholder summary
    bad_pm_path = ws / "bad_pm.toml"
    bad_pm_path.write_text(
        f'[postmortem]\nrun_id = "{cand_run.id}"\nhypothesis_status = "held"\n'
        'summary = "TBD"\ndischarges = ["run_' + cand_run.id + '_margin_burn"]\n',
        encoding="utf-8",
    )
    assert validate_postmortem(parse_postmortem(bad_pm_path)).ok is False

    good_pm_path = ws / "good_pm.toml"
    good_pm_path.write_text(
        f'[postmortem]\nrun_id = "{cand_run.id}"\nhypothesis_status = "held"\n'
        'summary = "Force RMSE trade accepted after checking stability"\n'
        f'discharges = ["run_{cand_run.id}_margin_burn"]\n',
        encoding="utf-8",
    )
    good_pm = parse_postmortem(good_pm_path)
    assert validate_postmortem(good_pm).ok is True
    discharged = discharge_validated(ws, good_pm, good_pm_path, cat)
    assert f"run_{cand_run.id}_margin_burn" in discharged["discharged"]

    # BTH_NO_INGEST=1 with missing/unreachable baseline degrades cleanly to baseline_deferred
    monkeypatch.setenv("BTH_NO_INGEST", "1")
    base_sc.write_text(
        base_sc.read_text(encoding="utf-8").replace(base_run.id[:12], "deadbeef9999"),
        encoding="utf-8",
    )
    rc_def = run_script(
        argv=[
            sys.executable,
            str(script_py),
            json.dumps({"ns_per_day": 45.0, "force_rmse": 0.015}),
        ],
        project_slug="ratproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=ws,
    )
    assert rc_def == 0
    # Unset BTH_NO_INGEST so we can ingest and inspect the emitted run.finished event
    monkeypatch.delenv("BTH_NO_INGEST")
    run_ingest(cat)
    rcon2 = connect_read(cat)
    try:
        latest_id = rcon2.execute("SELECT id FROM runs ORDER BY timestamp DESC LIMIT 1").fetchone()[
            0
        ]
        evs2 = _fetch_events_by_entity_key(rcon2, [latest_id])
    finally:
        rcon2.close()
    folded_def = fold_run(evs2)
    assert folded_def is not None
    assert folded_def["metadata"]["ratchet"]["status"] == "baseline_deferred"
    assert folded_def["metadata"]["ratchet"]["pareto_quadrant"] == "standalone_limit_only"


# ── NC-1, NC-5, NC-8 Campaign Review, Conclude, & CLI/MCP Parity ──────────────


def test_nc1_nc5_nc8_campaign_review_conclude_and_cli_mcp_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ws = _init_git_project(tmp_path / "ws")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(ws)

    scripts_dir = ws / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    script_py = scripts_dir / "opt_bench.py"
    script_py.write_text(_SCRIPT, encoding="utf-8")

    # Seed baseline run
    _seed_run(
        cat,
        "11111111-1111-1111-1111-111111111111",
        metadata={"ns_per_day": 40.0, "force_rmse": 0.025},
    )

    sc_path = scripts_dir / "opt_bench.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = "11111111"
            metric = "ns_per_day"
            target = "> 40"

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15
            max_utilization_warn = 0.80

            [ratchet.gates.force_rmse]
            op = "upper"
            limit = 0.05
            safe_origin = 0.0

            [outcomes.pass]
            condition = "ns_per_day >= 40"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "ns_per_day < 40"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
        """),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)

    # Compact first so bathos.db exists, then create campaigns before candidate run
    compact(cat)
    db_pre = connect_catalog_db(cat, read_only=False)
    assert db_pre is not None
    try:
        c1 = create_campaign(
            db_pre, "c-downgrade", "ratproj", "confirmation", catalog_dir=cat, cwd=ws
        )
        c_fail = create_campaign(
            db_pre, "c-fail", "ratproj", "confirmation", catalog_dir=cat, cwd=ws
        )
        c_ack = create_campaign(db_pre, "c-ack", "ratproj", "confirmation", catalog_dir=cat, cwd=ws)
    finally:
        db_pre.close()

    cand_run = _exec_run(
        ws,
        cat,
        script_py,
        {"ns_per_day": 49.2, "force_rmse": 0.035},
        log_mode=False,
    )

    # NC-5: post-hoc disk edit adding justification must NOT fool review_campaign / conclude
    sc_path.write_text(
        sc_path.read_text(encoding="utf-8").replace(
            "[ratchet]",
            '[ratchet]\njustification = "post-hoc excuse"\njustification_owner = "Dr. Smith"',
        ),
        encoding="utf-8",
    )

    compact(cat)
    db = connect_catalog_db(cat, read_only=False)
    try:
        add_run_to_campaign(db, c1.id, cand_run.id, catalog_dir=cat)

        rev = review_campaign(db, c1.id, catalog_dir=cat, workspace_root=ws)
        assert rev["ratchet"]["runs_evaluated"] == 1
        assert rev["ratchet"]["headroom_tradeoff_count"] == 1
        assert (
            len(rev["ratchet"]["unattested_burn_runs"]) == 1
        )  # frozen sidecar had no justification

        buf = StringIO()
        render_campaign_review(c1, rev, console=Console(file=buf, width=140))
        assert "Margin-Burn & Headroom Ratchet" in buf.getvalue()

        # NC-1: Confirmation conclude downgrades "pass" -> "confounded"
        conclude_campaign(db, c1.id, "pass", "done", workspace_root=ws, catalog_dir=cat)
        persisted1 = get_campaign(db, c1.id, catalog_dir=cat)
        assert persisted1 is not None
        assert persisted1.outcome_label == "confounded"

        # NC-8: Honest negative outcome ("fail") is NOT coerced to "confounded"
        add_run_to_campaign(db, c_fail.id, cand_run.id, catalog_dir=cat)
        conclude_campaign(db, c_fail.id, "fail", "regressed", workspace_root=ws, catalog_dir=cat)
        persisted_fail = get_campaign(db, c_fail.id, catalog_dir=cat)
        assert persisted_fail is not None
        assert persisted_fail.outcome_label == "fail"

        # Claimless campaign + BTH_OBLIGATION_ENFORCE=1 + --ack-margin-burn via CLI
        add_run_to_campaign(db, c_ack.id, cand_run.id, catalog_dir=cat)
    finally:
        db.close()

    # Placeholder ack rejected
    db2 = connect_catalog_db(cat, read_only=False)
    try:
        with pytest.raises(MarginBurnUnattestedError):
            conclude_campaign(
                db2,
                c_ack.id,
                "pass",
                "done",
                workspace_root=ws,
                catalog_dir=cat,
                ack_margin_burn="TBD",
            )
    finally:
        db2.close()

    # Ensure obligation is open and BTH_OBLIGATION_ENFORCE=1 does not double-jeopardy downgrade
    open_obligation(ws, "run", cand_run.id, "margin_burn", detail="gate_exceeded")
    monkeypatch.setenv("BTH_OBLIGATION_ENFORCE", "1")
    res = cli_runner.invoke(
        app,
        [
            "campaign",
            "conclude",
            c_ack.id,
            "--outcome-label",
            "pass",
            "--conclusion",
            "accepted with review",
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
            "--ack-margin-burn",
            "Approved force_rmse trade for 23% throughput gain (PI #7276)",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["outcome_label"] == "pass"

    # Acknowledgment recorded in acknowledgment_ledger and obligation discharged
    db3 = connect_catalog_db(cat, read_only=True)
    try:
        acks = db3.execute(
            "SELECT reason FROM acknowledgment_ledger WHERE entity_id = ?", [c_ack.id]
        ).fetchall()
        assert len(acks) == 1
        assert "PI #7276" in acks[0][0]
    finally:
        db3.close()
    assert list_obligations(ws, entity_id=cand_run.id, open_only=True) == []

    # Verify MCP tool parity (campaign_conclude_tool & mcp_campaign_conclude_tool accept ack_margin_burn)
    import inspect

    assert "ack_margin_burn" in inspect.signature(campaign_conclude_tool).parameters
    assert "ack_margin_burn" in inspect.signature(mcp_campaign_conclude_tool).parameters

    # Verify validate_sidecar_tool checks baseline_ref against catalog_dir
    res_val = validate_sidecar_tool(str(sc_path))
    assert res_val["validation_ok"] is True


# ── Linter & DSGN-012 Corpus Rule Card ────────────────────────────────────────


def test_linter_and_dsgn012_corpus_card(tmp_path: Path):
    load = load_corpus()
    assert load.errors == []
    card = load.by_id()["DSGN-012"]
    assert card.source_check == "check_ratchet_checks"
    assert set(card.see_also) == {"DSGN-005", "DSGN-007", "DSGN-009", "STAT-005"}

    ws = _init_git_project(
        tmp_path / "ws",
        extra_toml="\n[ratchet]\nmax_margin_burn_warn = 0.30\nmax_margin_burn_gate = 0.10\n",
    )
    scripts_dir = ws / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    bench_py = scripts_dir / "speed_bench.py"
    bench_py.write_text("print(1)\n", encoding="utf-8")
    bench_toml = scripts_dir / "speed_bench.bth.toml"
    bench_toml.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = ""
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50"

            [breakdown]
            unit = "trajectory"

            [breakdown.aggregates.force_rmse]
            direction = "max"
            bound = 0.05

            [outcomes.pass]
            condition = "ns_per_day > 0"
            decision = "go"
            reasoning = "r"

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
            force_rmse__worst_unit = "str"
            force_rmse__second = "float"
            force_rmse__median = "float"
            force_rmse__n_units = "int"
            force_rmse__n_over = "int"
        """),
        encoding="utf-8",
    )

    # DSGN-012 fires when benchmark has [breakdown] bounds and no [ratchet]
    ctx = build_context(bench_py)
    assert ctx["sidecar_kind"] == "benchmark"
    assert ctx["has_benchmark_bounds"] is True
    assert ctx["has_ratchet"] is False
    fired = {c.id for c in applicable_cards(ctx)[0]}
    assert "DSGN-012" in fired

    # check_ratchet_checks reports ratchet_config_invalid (ERROR) & ratchet_baseline_missing (WARNING)
    issues = check_ratchet_checks(ws)
    codes = {(i.issue, i.severity) for i in issues}
    assert ("ratchet_config_invalid", IssueSeverity.ERROR) in codes
    assert ("ratchet_baseline_missing", IssueSeverity.WARNING) in codes

    # lint_project includes check_ratchet_checks
    proj_issues = lint_project(ws)
    assert any(i.issue == "ratchet_config_invalid" for i in proj_issues)


# ── Round-2 Audit Regression Tests ────────────────────────────────────────────


def test_chained_baseline_in_log_mode_preserves_emitted_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Blocker 1 regression: r1 ran with [ratchet] in log mode so idx.runs.metadata holds
    `{"ratchet": ...}`; r2 citing r1 as baseline_ref must read r1's emitted metrics from
    `run.finished` rather than failing closed as `metric_missing`."""
    from bathos.runlog.index import connect_read as connect_log_read

    ws = _init_git_project(tmp_path / "ws")
    assign_project_id(ws)
    register_main_root(ws)
    (ws / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")

    cat = tmp_path / "catalog"
    init_catalog(cat)
    cutover_marker_path(cat).write_text(
        json.dumps(
            {"at": "2020-01-01T00:00:00Z", "bathos": "test", "attempt": "t", "segments": []}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(ws)

    scripts_dir = ws / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    script_py = scripts_dir / "chain_bench.py"
    script_py.write_text(_SCRIPT, encoding="utf-8")
    sc_path = scripts_dir / "chain_bench.bth.toml"

    def _write_sc(baseline_ref: str) -> None:
        sc_path.write_text(
            textwrap.dedent(f"""
                [benchmark]
                baseline_ref = "{baseline_ref}"
                metric = "speed"
                target = "> 10"

                [ratchet]
                max_margin_burn_warn = 0.10
                max_margin_burn_gate = 0.15

                [ratchet.gates.err]
                op = "upper"
                limit = 0.10
                safe_origin = 0.0

                [outcomes.pass]
                condition = "speed >= 10"
                decision = "accept"
                reasoning = "r"

                [outcomes.fail]
                condition = "speed < 10"
                decision = "reject"
                reasoning = "r"
                is_residual = true

                [result_schema]
                speed = "float"
                err = "float"
            """),
            encoding="utf-8",
        )

    # r1 itself declares [ratchet] (standalone limit-only) so fold_run populates idx.runs.metadata['ratchet']
    _write_sc("")
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "r1"], cwd=ws, check=True)
    r1 = _exec_run(ws, cat, script_py, {"speed": 40.0, "err": 0.04}, log_mode=True)
    r1_meta = json.loads(r1.metadata)
    assert r1_meta["ratchet"]["status"] == "clean"
    assert r1_meta["speed"] == pytest.approx(40.0)

    # Create confirmation campaign before r2
    db_c = connect_log_read(cat)
    try:
        camp = create_campaign(
            db_c, "chain-camp", "ratproj", "confirmation", catalog_dir=cat, cwd=ws
        )
    finally:
        db_c.close()

    # r2 cites r1 as baseline_ref with strict improvement
    _write_sc(r1.id[:12])
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "r2"], cwd=ws, check=True)
    r2 = _exec_run(ws, cat, script_py, {"speed": 50.0, "err": 0.02}, log_mode=True)
    r2_meta = json.loads(r2.metadata)
    assert r2_meta["ratchet"]["status"] == "clean"
    assert r2_meta["ratchet"]["pareto_quadrant"] == "strict_improvement"
    assert r2_meta["ratchet"]["max_margin_burn"] == pytest.approx(-0.20)

    # review_campaign + conclude_campaign pass cleanly without metric_missing
    res_add = campaign_conclude_tool  # keep lint clean; use campaigns API directly
    assert res_add is not None
    from bathos.campaigns import add_run_to_campaign as _add_run

    db_w = connect_log_read(cat)
    try:
        _add_run(db_w, camp.id, r2.id, catalog_dir=cat)
    finally:
        db_w.close()

    run_ingest(cat)
    db_r = connect_log_read(cat)
    try:
        rev = review_campaign(db_r, camp.id, catalog_dir=cat, workspace_root=ws)
        assert rev["ratchet"]["runs_evaluated"] == 1
        assert rev["ratchet"]["unattested_burn_runs"] == []
        assert rev["ratchet"]["pareto_runs"][0]["status"] == "clean"
        conclude_campaign(
            db_r, camp.id, "pass", "chained clean", workspace_root=ws, catalog_dir=cat
        )
    finally:
        db_r.close()

    run_ingest(cat)
    db_r2 = connect_log_read(cat)
    try:
        persisted = get_campaign(db_r2, camp.id, catalog_dir=cat)
        assert persisted is not None
        assert persisted.outcome_label == "pass"
    finally:
        db_r2.close()


def test_cross_project_baseline_ref_refused_in_review_and_conclude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Blocker 2 regression: fetch_member_runs must carry project_slug so cross-project
    baseline_ref fails closed as `baseline_invalid` in review_campaign & conclude_campaign."""
    ws = _init_git_project(tmp_path / "ws")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(ws)

    other_base_id = "22222222-2222-2222-2222-222222222222"

    scripts_dir = ws / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    script_py = scripts_dir / "cross_bench.py"
    script_py.write_text(_SCRIPT, encoding="utf-8")
    sc_path = scripts_dir / "cross_bench.bth.toml"
    sc_path.write_text(
        textwrap.dedent(f"""
            [benchmark]
            baseline_ref = "{other_base_id[:12]}"
            metric = "ns_per_day"
            target = "> 40"

            [ratchet]
            max_margin_burn_warn = 0.10
            max_margin_burn_gate = 0.15

            [ratchet.gates.force_rmse]
            op = "upper"
            limit = 0.05
            safe_origin = 0.0

            [outcomes.pass]
            condition = "ns_per_day >= 40"
            decision = "accept"
            reasoning = "r"

            [outcomes.fail]
            condition = "ns_per_day < 40"
            decision = "reject"
            reasoning = "r"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
            force_rmse = "float"
        """),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "cross"], cwd=ws, check=True)

    compact(cat)
    db_pre = connect_catalog_db(cat, read_only=False)
    assert db_pre is not None
    try:
        camp = create_campaign(
            db_pre, "c-cross", "ratproj", "confirmation", catalog_dir=cat, cwd=ws
        )
    finally:
        db_pre.close()

    # Simulate compute-node execution under BTH_NO_INGEST=1 before foreign_proj run is synced
    monkeypatch.setenv("BTH_NO_INGEST", "1")
    cand_run = _exec_run(
        ws,
        cat,
        script_py,
        {"ns_per_day": 50.0, "force_rmse": 0.015},
        log_mode=False,
    )
    monkeypatch.delenv("BTH_NO_INGEST")

    # Seed cross-project baseline run centrally and compact
    _seed_run(
        cat,
        other_base_id,
        project_slug="foreign_proj",
        metadata={"ns_per_day": 40.0, "force_rmse": 0.025},
    )

    compact(cat)
    db = connect_catalog_db(cat, read_only=False)
    assert db is not None
    try:
        add_run_to_campaign(db, camp.id, cand_run.id, catalog_dir=cat)
        rev = review_campaign(db, camp.id, catalog_dir=cat, workspace_root=ws)
        assert rev["ratchet"]["runs_evaluated"] == 1
        assert len(rev["ratchet"]["unattested_burn_runs"]) == 1
        unatt = rev["ratchet"]["unattested_burn_runs"][0]
        assert unatt["status"] == "baseline_invalid"
        assert "foreign_proj" in unatt["reason"]

        conclude_campaign(
            db, camp.id, "pass", "should fail closed", workspace_root=ws, catalog_dir=cat
        )
        persisted = get_campaign(db, camp.id, catalog_dir=cat)
        assert persisted is not None
        assert persisted.outcome_label == "confounded"
    finally:
        db.close()
