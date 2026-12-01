"""Comprehensive tests for bathos direction checks (#3353):
- Headroom-gate-before-screen (FR-1, FR-2, Negative Control #1)
- Built-but-unrun-arm & stale-open-campaign detection + negative-conclude / closure gates (FR-3, Negative Control #2)
- Per-avenue circling rollup & avenue_circling step-back trigger (FR-4, Negative Control #3)
- Corpus cards DSGN-009/DSGN-010, bth lint, campaign review, CLI/MCP surfaces (FR-5, Negative Control #4)
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from bathos.campaigns import (
    add_run_to_campaign,
    conclude_campaign,
    connect_catalog_db,
    create_campaign,
    write_campaign_cool,
)
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.closures import record_avenue, reopen_avenue, update_avenue
from bathos.compact import compact
from bathos.config import load_direction_config, parse_direction_config
from bathos.corpus import applicable_cards, build_context, evaluate_applies_when, load_corpus
from bathos.direction import (
    build_avenue_rollup,
    check_avenue_closure_readiness,
    scan_unrun_arms_and_stale_campaigns,
)
from bathos.errors import (
    BathosErrorCode,
    DirectionCirclingError,
    DirectionConfigError,
    DirectionUnresolvedWorkError,
)
from bathos.linter import IssueSeverity, check_direction_checks, lint_project
from bathos.mcp import (
    _classify_discovered_toml,
    campaign_create_tool,
    campaign_review_tool,
    direction_bind_tool,
    direction_check_tool,
    direction_rollup_tool,
    direction_unrun_arms_tool,
    stepback_brief,
    stepback_run,
    stepback_status,
)
from bathos.prereg import SidecarBundle, gate_check
from bathos.rich_fmt import render_campaign_review
from bathos.schema import Run
from bathos.sidecar import Sidecar, SidecarError, parse_sidecar
from bathos.stepback.catalog import save_review_cool
from bathos.stepback.engine import run_stepback_triggers
from bathos.stepback.rubrics import CANONICAL_DIMENSIONS, load_rubric
from bathos.stepback.schema import OpenAnalysis, StepBackReview
from bathos.stepback.triggers import evaluate_all_triggers
from bathos.supersession import add_supersession_edge
from bathos.validate import validate_sidecar
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _init_project(
    root: Path,
    slug: str = "dirproj",
    extra_bth_toml: str = "",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True)
    content = f'[project]\nslug = "{slug}"\nroot = "{root}"\n{extra_bth_toml}'
    (root / ".bth.toml").write_text(content, encoding="utf-8")
    return root


def _write_experiment_script(
    root: Path,
    rel_py: str,
    sidecar_toml: str,
) -> tuple[Path, Path]:
    py_path = root / rel_py
    py_path.parent.mkdir(parents=True, exist_ok=True)
    py_path.write_text("print('{}')\n", encoding="utf-8")
    sc_path = py_path.with_suffix(".bth.toml")
    sc_path.write_text(sidecar_toml, encoding="utf-8")
    return py_path, sc_path


def _base_experiment_toml(direction_toml: str = "", extra_toml: str = "") -> str:
    return (
        '[experiment]\n'
        'hypothesis = "test hypothesis"\n'
        'stage_name = "exploration"\n'
        'question = "does x improve y?"\n'
        '\n'
        '[observe]\n'
        'outputs = ["metric_a"]\n'
        '\n'
        '[result_schema]\n'
        'metric_a = "float"\n'
        f"{extra_toml}\n"
        f"{direction_toml}\n"
    )


def _make_run(
    cat_dir: Path,
    run_id: str,
    *,
    project_slug: str = "dirproj",
    status: str = "completed",
    exit_code: int = 0,
    outcome: str = "pass",
    metadata: dict | None = None,
    sidecar_path: str = "",
    sidecar_sha256: str = "",
    command: str = "python scripts/experiments/run_a.py",
    argv: list[str] | None = None,
    tags: list[str] | None = None,
    campaign_id: str = "",
    timestamp: datetime | None = None,
) -> Run:
    r = Run(
        id=run_id,
        project_slug=project_slug,
        command=command,
        argv=argv or command.split(),
        git_hash="abc1234",
        git_branch="main",
        git_dirty=False,
        timestamp=timestamp or datetime.now(UTC),
        duration_s=12.0,
        exit_code=exit_code,
        status=status,
        outcome=outcome,
        metadata=json.dumps(metadata or {}),
        sidecar_path=sidecar_path,
        sidecar_sha256=sidecar_sha256,
        tags=tags or [],
        campaign_id=campaign_id,
    )
    write_run(r, cat_dir)
    return r


def _void_run_via_defect(
    ws_root: Path, cat_dir: Path, run_id: str, replacement_id: str
) -> None:
    add_supersession_edge(
        "run",
        run_id,
        "run",
        replacement_id,
        "voided",
        catalog_dir=cat_dir,
        workspace_root=ws_root,
    )


# ── FR-1: [direction] Config, Sidecar Parsing, Non-Sidecar Rejection & Validation ──


def test_direction_config_rejects_invalid_and_sidecar_only_keys(tmp_path: Path):
    with pytest.raises(DirectionConfigError, match="sidecar-only"):
        parse_direction_config({"target_metric": "nrf"})
    with pytest.raises(DirectionConfigError, match="unknown"):
        parse_direction_config({"unknown_key": 1})
    with pytest.raises(DirectionConfigError, match="positive integer"):
        parse_direction_config({"headroom_intermediate_limit_n": True})
    with pytest.raises(DirectionConfigError, match="positive integer"):
        parse_direction_config({"headroom_intermediate_limit_n": 0})
    with pytest.raises(DirectionConfigError, match="> 0 and finite"):
        parse_direction_config({"stale_idle_days": -5})
    with pytest.raises(DirectionConfigError, match="boolean"):
        parse_direction_config({"strict_headroom_gate": "yes"})

    ws = _init_project(
        tmp_path / "proj",
        extra_bth_toml=(
            "\n[direction]\n"
            "headroom_intermediate_limit_n = 3\n"
            "max_open_days = 45.0\n"
            "stale_idle_days = 10.0\n"
            "circling_reopen_limit_k = 3\n"
            "strict_negative_conclude = true\n"
            'ignore_arm_globs = ["scripts/experiments/scratch_*.bth.toml"]\n'
        ),
    )
    cfg = load_direction_config(ws)
    assert cfg.headroom_intermediate_limit_n == 3
    assert cfg.max_open_days == 45.0
    assert cfg.stale_idle_days == 10.0
    assert cfg.circling_reopen_limit_k == 3
    assert cfg.strict_negative_conclude is True
    assert cfg.ignore_arm_globs == ("scripts/experiments/scratch_*.bth.toml",)


def test_sidecar_direction_parsing_hydration_and_non_sidecar_rejection(tmp_path: Path):
    ws = _init_project(tmp_path / "proj")

    # Debug sidecar cannot declare [direction]
    dbg_sc = ws / "scripts" / "debug" / "261130_bug.bth.toml"
    dbg_sc.parent.mkdir(parents=True, exist_ok=True)
    dbg_sc.write_text(
        '[debug]\nsymptom = "nan"\nsuspected_cause = "bug"\nverification = "repro"\n'
        '[verdict_schema]\nreproduced = "bool"\n'
        '[direction]\navenue_id = "av-1"\n',
        encoding="utf-8",
    )
    with pytest.raises(SidecarError, match="only allowed"):
        parse_sidecar(dbg_sc)

    # Unknown keys rejected
    bad_sc = ws / "scripts" / "experiments" / "bad_dir.bth.toml"
    bad_sc.parent.mkdir(parents=True, exist_ok=True)
    bad_sc.write_text(
        _base_experiment_toml('[direction]\nunknown_field = "x"\n'),
        encoding="utf-8",
    )
    with pytest.raises(SidecarError, match="unknown key"):
        parse_sidecar(bad_sc)

    # Whitespace arm_id / invalid avenue_id / bool scope_n rejected
    bad_sc.write_text(
        _base_experiment_toml('[direction]\narm_id = "bad arm"\n'), encoding="utf-8"
    )
    with pytest.raises(SidecarError, match="non-whitespace"):
        parse_sidecar(bad_sc)

    bad_sc.write_text(
        _base_experiment_toml('[direction]\navenue_id = "BAD AVENUE"\n'), encoding="utf-8"
    )
    with pytest.raises(SidecarError, match="avenue_id"):
        parse_sidecar(bad_sc)

    bad_sc.write_text(
        _base_experiment_toml('[direction]\nscope_n = true\n'), encoding="utf-8"
    )
    with pytest.raises(SidecarError, match="boolean"):
        parse_sidecar(bad_sc)

    # Valid roundtrip + backward-compat hydration without direction
    ok_sc = ws / "scripts" / "experiments" / "ok_dir.bth.toml"
    ok_sc.write_text(
        _base_experiment_toml(
            '[direction]\n'
            'avenue_id = "topo-l2"\n'
            'arm_id = "arm_k2"\n'
            'target_metric = "nrf"\n'
            'metric_role = "intermediate"\n'
            'end_metric = "b05"\n'
            'headroom_waiver = "First pilot before oracle"\n'
            'headroom_waiver_owner = "Dr. Ada"\n'
            'scope_n = 8\n'
            'scope_model = "esm"\n'
            'scope_regime = "well_specified"\n'
        ),
        encoding="utf-8",
    )
    sc = parse_sidecar(ok_sc)
    assert sc.direction is not None
    assert sc.direction.avenue_id == "topo-l2"
    assert sc.direction.scope_n == 8
    decl = sc.to_declaration()
    rebuilt = Sidecar.from_declaration(decl)
    assert rebuilt.direction == sc.direction

    # Pre-direction declaration hydrates cleanly with direction=None
    legacy_decl = dict(decl)
    legacy_decl.pop("direction", None)
    assert Sidecar.from_declaration(legacy_decl).direction is None

    # Non-sidecar artifact TOMLs reject [direction] in both _classify_discovered_toml and lint
    claim_toml = ws / "claim.bth.toml"
    claim_toml.write_text('[claim]\ntitle = "C"\n[direction]\navenue_id = "av-1"\n', encoding="utf-8")
    entry, _checked, passed, _ = _classify_discovered_toml(claim_toml)
    assert passed is False
    assert "[direction]" in entry["errors"][0]

    parity_toml = ws / "parity.bth.toml"
    parity_toml.write_text('[parity]\nrecord = "p"\n[direction]\navenue_id = "av-1"\n', encoding="utf-8")
    entry2, _, passed2, _ = _classify_discovered_toml(parity_toml)
    assert passed2 is False
    assert "[direction]" in entry2["errors"][0]

    lint_issues = check_direction_checks(ws)
    bad_locs = [i for i in lint_issues if i.issue == "direction_invalid_location"]
    assert len(bad_locs) == 2
    assert all(i.severity == IssueSeverity.ERROR for i in bad_locs)


def test_intermediate_headroom_validation_negative_controls(tmp_path: Path):
    ws = _init_project(tmp_path / "proj")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    # Seed candidate headroom runs
    # 1. Completed run WITH end_metric in results/metadata AND oracle-vs-baseline provenance (VALID)
    good_hr = _make_run(
        cat,
        "11111111-1111-1111-1111-111111111111",
        metadata={
            "b05": 0.62,
            "oracle": 0.78,
            "baseline": 0.45,
            "headroom_oracle_arm": "oracle",
            "headroom_baseline_arm": "base",
        },
    )
    # 2. Failed run
    failed_hr = _make_run(
        cat,
        "22222222-2222-2222-2222-222222222222",
        status="failed",
        exit_code=1,
        outcome="error",
        metadata={"b05": 0.5, "oracle": 0.8, "baseline": 0.4},
    )
    # 3. Completed exit_code=0 run WITH is_headroom_run=true sidecar, BUT missing end_metric in results (ONLY in result_schema!)
    schema_only_sc_path = ws / "scripts" / "experiments" / "hr_schema_only.bth.toml"
    schema_only_sc_path.parent.mkdir(parents=True, exist_ok=True)
    schema_only_sc_path.write_text(
        _base_experiment_toml(
            '[direction]\nis_headroom_run = true\nheadroom_oracle_arm = "o"\nheadroom_baseline_arm = "b"\n',
            extra_toml='b05 = "float"\n',
        ),
        encoding="utf-8",
    )
    schema_only_hr = _make_run(
        cat,
        "33333333-3333-3333-3333-333333333333",
        metadata={"metric_a": 0.1},
        sidecar_path="scripts/experiments/hr_schema_only.bth.toml",
    )
    # 4. Completed run WITH end_metric in results AND is_headroom_run=true, BUT NO oracle-vs-baseline provenance
    no_prov_sc_path = ws / "scripts" / "experiments" / "hr_no_prov.bth.toml"
    no_prov_sc_path.write_text(
        _base_experiment_toml("[direction]\nis_headroom_run = true\n"),
        encoding="utf-8",
    )
    no_prov_hr = _make_run(
        cat,
        "44444444-4444-4444-4444-444444444444",
        metadata={"b05": 0.55},
        sidecar_path="scripts/experiments/hr_no_prov.bth.toml",
    )
    # 5. Hidden (superseded/void) headroom run
    void_hr = _make_run(
        cat,
        "55555555-5555-5555-5555-555555555555",
        metadata={"b05": 0.6, "oracle": 0.8, "baseline": 0.4},
    )
    compact(cat)
    _void_run_via_defect(ws, cat, void_hr.id, good_hr.id)

    invalid_cases = [
        ("missing end_metric", 'target_metric = "nrf"\nmetric_role = "intermediate"\nheadroom_waiver = "ok"\nheadroom_waiver_owner = "Dr. A"\n'),
        ("end_metric == target_metric", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "nrf"\nheadroom_waiver = "ok"\nheadroom_waiver_owner = "Dr. A"\n'),
        ("no run or waiver", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\n'),
        ("placeholder waiver TBD", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_waiver = "TBD"\nheadroom_waiver_owner = "Dr. A"\n'),
        ("placeholder waiver none", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_waiver = "none"\nheadroom_waiver_owner = "Dr. A"\n'),
        ("missing owner", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_waiver = "Valid reason"\n'),
        ("agent owner", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_waiver = "Valid reason"\nheadroom_waiver_owner = "agent"\n'),
        ("short prefix", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "1111"\n'),
        ("non-existent run", 'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "99999999"\n'),
        ("failed run", f'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "{failed_hr.id[:8]}"\n'),
        ("void run", f'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "{void_hr.id[:8]}"\n'),
        ("is_headroom_run without end_metric in results", f'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "{schema_only_hr.id[:8]}"\n'),
        ("is_headroom_run without oracle-vs-baseline", f'target_metric = "nrf"\nmetric_role = "intermediate"\nend_metric = "b05"\nheadroom_run_id = "{no_prov_hr.id[:8]}"\n'),
        ("placeholder scope_change", 'scope_change = "retrying"\n'),
    ]

    for label, block in invalid_cases:
        _py, sc_path = _write_experiment_script(
            ws,
            "scripts/experiments/probe_nrf.py",
            _base_experiment_toml(f"[direction]\n{block}"),
        )
        sc = parse_sidecar(sc_path)
        res = validate_sidecar(sc, sidecar_path=sc_path, catalog_dir=cat, workspace_root=ws)
        assert res.ok is False, f"Expected ValidationError for case: {label}"
        lint_errs = [
            i for i in check_direction_checks(ws, catalog_dir=cat)
            if i.path.resolve() == sc_path.resolve() and i.severity == IssueSeverity.ERROR
        ]
        assert lint_errs, f"Expected lint ERROR for case: {label}"

    # Valid headroom_run_id passes cleanly with 0 direction errors
    _py, sc_path = _write_experiment_script(
        ws,
        "scripts/experiments/probe_nrf.py",
        _base_experiment_toml(
            f'[direction]\ntarget_metric = "nrf"\nmetric_role = "intermediate"\n'
            f'end_metric = "b05"\nheadroom_run_id = "{good_hr.id[:8]}"\n'
        ),
    )
    sc = parse_sidecar(sc_path)
    res = validate_sidecar(sc, sidecar_path=sc_path, catalog_dir=cat, workspace_root=ws)
    assert res.ok is True, res.errors


# ── FR-2: Headroom N-Campaign Gate, prereg.gate_check & Step-Back Trigger ──


def test_n_campaign_headroom_gate_and_stepback_clearance(tmp_path: Path):
    ws = _init_project(tmp_path / "proj")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)

    # Good headroom run for later anchoring
    good_hr = _make_run(
        cat,
        "aaaaaaaa-1111-1111-1111-111111111111",
        metadata={"b-05": 0.71, "oracle": 0.85, "baseline": 0.40},
    )
    compact(cat)

    db = connect_catalog_db(cat, read_only=False)
    try:
        # 1st and 2nd waived intermediate campaigns succeed (N=2 default)
        create_campaign(
            db,
            name="nrf-screen-1",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            target_metric="nRF",
            metric_role="intermediate",
            end_metric="B-05",
            headroom_waiver="Initial pilot screen",
            headroom_waiver_owner="Dr. Ada",
            workspace_root=ws,
        )
        c2 = create_campaign(
            db,
            name="nrf-screen-2",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            target_metric="nrf",
            metric_role="intermediate",
            end_metric="B-05",
            headroom_waiver="Follow-up seed sweep",
            headroom_waiver_owner="Dr. Ada",
            workspace_root=ws,
        )
    finally:
        db.close()

    # 3rd waived campaign via MCP campaign_create_tool MUST fail closed with direction_headroom_gate
    err_env = campaign_create_tool(
        name="nrf-screen-3",
        mode="exploration",
        project_slug="dirproj",
        catalog_dir=str(cat),
        target_metric="nrf",
        metric_role="intermediate",
        end_metric="B-05",
        headroom_waiver="Yet another screen",
        headroom_waiver_owner="Dr. Ada",
        workspace_root=str(ws),
    )
    assert err_env["error_code"] == BathosErrorCode.DIRECTION_HEADROOM_GATE.value
    assert err_env["resolution_hint"]

    # Omitting metric_role on matching target_metric MUST NOT evade the gate
    evasion_env = campaign_create_tool(
        name="nrf-evasion",
        mode="exploration",
        project_slug="dirproj",
        catalog_dir=str(cat),
        target_metric="nrf",
        workspace_root=str(ws),
    )
    assert evasion_env["error_code"] == BathosErrorCode.DIRECTION_HEADROOM_GATE.value

    # prereg.gate_check on a waived intermediate sidecar MUST fail closed when N is reached
    py_path, sc_path = _write_experiment_script(
        ws,
        "scripts/experiments/screen_nrf.py",
        _base_experiment_toml(
            '[direction]\n'
            'target_metric = "nrf"\n'
            'metric_role = "intermediate"\n'
            'end_metric = "B-05"\n'
            'headroom_waiver = "Pilot waiver"\n'
            'headroom_waiver_owner = "Dr. Ada"\n'
        ),
    )
    bundle = SidecarBundle(
        path=sc_path,
        sha256=hashlib.sha256(sc_path.read_bytes()).hexdigest(),
        found=True,
    )
    gate_res = gate_check(py_path, bundle, "collaborative", catalog_dir=cat)
    assert gate_res.ok is False
    assert gate_res.error_payload is not None
    assert gate_res.error_payload.taxonomy_label == "direction_headroom_gate"
    assert gate_res.error_payload.resolution_hint

    # Step-back trigger "intermediate_headroom_missing" fires on c2
    sb_res = run_stepback_triggers(c2.id, catalog_dir=cat, workspace_root=ws)
    assert "intermediate_headroom_missing" in sb_res["active_triggers"]

    # Linking valid headroom_run_id OR targeting metric_role="end" succeeds
    ok_hr_env = campaign_create_tool(
        name="nrf-anchored",
        mode="exploration",
        project_slug="dirproj",
        catalog_dir=str(cat),
        target_metric="nrf",
        metric_role="intermediate",
        end_metric="B-05",
        headroom_run_id=good_hr.id[:8],
        workspace_root=str(ws),
    )
    assert "campaign_id" in ok_hr_env

    ok_end_env = campaign_create_tool(
        name="b05-end",
        mode="exploration",
        project_slug="dirproj",
        catalog_dir=str(cat),
        target_metric="B-05",
        metric_role="end",
        workspace_root=str(ws),
    )
    assert "campaign_id" in ok_end_env

    # Independent StepBackReview with CONTINUE after N reached clears the headroom gate
    rev = StepBackReview(
        review_id="rev-hr-clear",
        campaign_id=c2.id,
        project_slug="dirproj",
        path_kind="open_analysis",
        reviewer_id="independent-pi",
        reviewer_kind="human",
        is_independent=True,
        input_snapshot_sha256="snap-sha",
        input_snapshot="{}",
        recommendation="CONTINUE",
        escalation_level=0,
        open_analysis=OpenAnalysis(mode="advisor_convo", sections={"strategic_advice": "cleared_for_headroom"}),
        created_at=(datetime.now(UTC) + timedelta(seconds=5)).isoformat(),
    )
    save_review_cool(rev, cat)
    cleared_env = campaign_create_tool(
        name="nrf-after-review",
        mode="exploration",
        project_slug="dirproj",
        catalog_dir=str(cat),
        target_metric="nrf",
        metric_role="intermediate",
        end_metric="B-05",
        headroom_waiver="Authorized after stepback",
        headroom_waiver_owner="Dr. Ada",
        workspace_root=str(ws),
    )
    assert "campaign_id" in cleared_env


# ── FR-3: Unrun Arms, Stale Open Campaigns & Negative Conclusion / Closure Gates ──


def test_unrun_arms_stale_campaigns_and_negative_conclude_gate(tmp_path: Path):
    ws = _init_project(tmp_path / "proj")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    # Built experiment arm try_k2.py (NO outcome-bearing runs: only failed run + same-stem scripts/explore/try_k2.py pass)
    _py_k2, sc_k2 = _write_experiment_script(
        ws,
        "scripts/experiments/try_k2.py",
        _base_experiment_toml('[direction]\navenue_id = "topo-k"\ntarget_metric = "b05"\n'),
    )
    # Same stem in different subdir (must NOT satisfy scripts/experiments/try_k2.bth.toml)
    _py_exp, sc_exp = _write_experiment_script(
        ws,
        "scripts/explore/try_k2.py",
        _base_experiment_toml('[direction]\navenue_id = "topo-k"\ntarget_metric = "b05"\n'),
    )
    # Archived/stale arm & debug arm (must NOT be flagged)
    _write_experiment_script(
        ws,
        "scripts/experiments/old_arm.py",
        _base_experiment_toml('[status]\nstale = true\nstale_reason = "replaced"\n'),
    )
    _dbg_py = ws / "scripts" / "debug" / "261130_chk.py"
    _dbg_py.parent.mkdir(parents=True, exist_ok=True)
    _dbg_py.write_text("print('{}')\n", encoding="utf-8")
    _dbg_py.with_suffix(".bth.toml").write_text(
        '[debug]\nsymptom = "x"\nsuspected_cause = "y"\nverification = "z"\n[verdict_schema]\nreproduced = "bool"\n',
        encoding="utf-8",
    )

    # Claim with formulation.matrix arm without a sidecar
    claims_dir = ws / ".bth" / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    (claims_dir / "topo.claim.toml").write_text(
        '[claim]\ntitle = "Topo"\nhypothesis = "H"\n'
        '[formulation]\navenue_id = "topo-k"\n'
        '[[formulation.matrix]]\narm = "matrix_arm_unrun"\n'
        '[[formulation.matrix]]\narm = "matrix_arm_done"\n',
        encoding="utf-8",
    )

    # Runs:
    # - failed run on scripts/experiments/try_k2.py (not outcome-bearing!)
    _make_run(
        cat,
        "bbbb1111-1111-1111-1111-111111111111",
        status="failed",
        exit_code=1,
        outcome="error",
        sidecar_path="scripts/experiments/try_k2.bth.toml",
        command="python scripts/experiments/try_k2.py",
    )
    # - clean pass on scripts/explore/try_k2.py (satisfies explore/try_k2 ONLY, not experiments/try_k2)
    _make_run(
        cat,
        "bbbb2222-2222-2222-2222-222222222222",
        sidecar_path="scripts/explore/try_k2.bth.toml",
        command="python scripts/explore/try_k2.py",
    )
    # - clean pass tagged arm_id:matrix_arm_done (satisfies matrix_arm_done)
    _make_run(
        cat,
        "bbbb3333-3333-3333-3333-333333333333",
        tags=["arm_id:matrix_arm_done"],
        command="python scripts/experiments/run_done.py",
    )
    # - void run on scripts/experiments/try_k2.py (hidden -> not outcome-bearing)
    void_k2 = _make_run(
        cat,
        "bbbb4444-4444-4444-4444-444444444444",
        sidecar_path="scripts/experiments/try_k2.bth.toml",
        command="python scripts/experiments/try_k2.py",
    )
    compact(cat)
    _void_run_via_defect(ws, cat, void_k2.id, "bbbb2222-2222-2222-2222-222222222222")

    # Create target confirmation campaign + stale open sibling campaign (>14d idle) + concluded sibling (NOT flagged)
    db = connect_catalog_db(cat, read_only=False)
    try:
        stale_sib = create_campaign(
            db,
            name="stale-sib",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="topo-k",
            target_metric="b05",
            workspace_root=ws,
        )
        old_ts = (datetime.now(UTC) - timedelta(days=20)).isoformat()
        db.execute("UPDATE campaigns SET started_at = ? WHERE id = ?", [old_ts, stale_sib.id])
        stale_sib.started_at = old_ts
        write_campaign_cool(stale_sib, cat)

        done_sib = create_campaign(
            db,
            name="done-sib",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="topo-k",
            target_metric="b05",
            workspace_root=ws,
        )
        conclude_campaign(db, done_sib.id, "success", "completed cleanly", workspace_root=ws, catalog_dir=cat)

        target_camp = create_campaign(
            db,
            name="target-conf",
            project_slug="dirproj",
            mode="confirmation",
            catalog_dir=cat,
            avenue_id="topo-k",
            target_metric="b05",
            workspace_root=ws,
        )
    finally:
        db.close()

    _py_other, sc_other = _write_experiment_script(
        ws,
        "scripts/experiments/other.py",
        _base_experiment_toml('[direction]\navenue_id = "topo-k"\ntarget_metric = "b05"\n'),
    )
    run_member = _make_run(
        cat,
        "bbbb5555-5555-5555-5555-555555555555",
        campaign_id=target_camp.id,
        command="python scripts/experiments/other.py",
        sidecar_path="scripts/experiments/other.bth.toml",
        sidecar_sha256=hashlib.sha256(sc_other.read_bytes()).hexdigest(),
    )
    compact(cat)
    db = connect_catalog_db(cat, read_only=False)
    try:
        add_run_to_campaign(db, target_camp.id, run_member.id, catalog_dir=cat)
    finally:
        db.close()

    scan = scan_unrun_arms_and_stale_campaigns(ws, cat, campaign_id=target_camp.id)
    unrun_paths = {a["sidecar_path"] or a["arm_id"] for a in scan["avenue_scoped"]["unrun_arms"]}
    assert "scripts/experiments/try_k2.bth.toml" in unrun_paths
    assert "matrix_arm_unrun" in unrun_paths
    assert "scripts/explore/try_k2.bth.toml" not in unrun_paths
    assert "matrix_arm_done" not in unrun_paths
    assert "scripts/experiments/old_arm.bth.toml" not in unrun_paths
    assert all("debug" not in p for p in unrun_paths)

    stale_ids = {s["campaign_id"] for s in scan["avenue_scoped"]["stale_open_campaigns"]}
    assert stale_sib.id in stale_ids
    assert done_sib.id not in stale_ids

    # Step-back trigger fires
    sb = run_stepback_triggers(target_camp.id, catalog_dir=cat, workspace_root=ws)
    assert "unrun_arms_or_stale_siblings" in sb["active_triggers"]

    # Negative conclusion fails closed in confirmation mode
    db = connect_catalog_db(cat, read_only=False)
    try:
        with pytest.raises(DirectionUnresolvedWorkError):
            conclude_campaign(
                db, target_camp.id, "failed", "did not work", workspace_root=ws, catalog_dir=cat
            )
        # Placeholder ack rejected
        with pytest.raises(DirectionUnresolvedWorkError, match="Placeholder"):
            conclude_campaign(
                db,
                target_camp.id,
                "failed",
                "did not work",
                workspace_root=ws,
                catalog_dir=cat,
                ack_unresolved_arms="TBD",
            )
    finally:
        db.close()

    # Closures readiness hook enforces strict=True for CLOSED-MECHANISM even for exploration
    with pytest.raises(DirectionUnresolvedWorkError):
        check_avenue_closure_readiness(ws, cat, "topo-k", "CLOSED-MECHANISM")
    with pytest.raises(DirectionUnresolvedWorkError):
        record_avenue(
            id="topo-k",
            title="Topo K",
            status="CLOSED-MECHANISM",
            limiting_mechanism="Collapsed",
            reopen_condition="New arm",
            evidence_strength="exploratory",
            run_ids=[run_member.id[:8]],
            workspace_root=ws,
            catalog_dir=cat,
        )

    # Omitting avenue_id on an un-avenued campaign with matching target_metric CANNOT bypass
    db = connect_catalog_db(cat, read_only=False)
    try:
        no_av_camp = create_campaign(
            db,
            name="no-av-conf",
            project_slug="dirproj",
            mode="confirmation",
            catalog_dir=cat,
            target_metric="b05",
            workspace_root=ws,
        )
        with pytest.raises(DirectionUnresolvedWorkError):
            conclude_campaign(
                db, no_av_camp.id, "failed", "negative without avenue", workspace_root=ws, catalog_dir=cat
            )
        # Positive outcome conclusion does NOT trigger negative-conclusion gate
        conclude_campaign(
            db, no_av_camp.id, "success", "worked!", workspace_root=ws, catalog_dir=cat
        )

        # Non-placeholder ack allows negative conclusion
        conclude_campaign(
            db,
            target_camp.id,
            "failed",
            "mechanism falsified",
            workspace_root=ws,
            catalog_dir=cat,
            ack_unresolved_arms="k>1 arm deferred to follow-up ticket #99; stale sibling archived next",
        )
    finally:
        db.close()


# ── FR-4: Per-Avenue Circling Rollup & avenue_circling Trigger ──


def test_avenue_circling_rollup_and_scope_delta_reset(tmp_path: Path):
    ws = _init_project(
        tmp_path / "proj",
        extra_bth_toml="\n[direction]\nstrict_circling_gate = true\ncircling_reopen_limit_k = 2\n",
    )
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)

    # Create avenue in .bth/closures.toml and reopen twice without structured scope change
    _py_seed, sc_seed = _write_experiment_script(
        ws,
        "scripts/experiments/circ_seed.py",
        _base_experiment_toml('[direction]\navenue_id = "circ-av"\ntarget_metric = "b05"\n'),
    )
    r_seed = _make_run(
        cat,
        "cccc1111-1111-1111-1111-111111111111",
        sidecar_path="scripts/experiments/circ_seed.bth.toml",
        sidecar_sha256=hashlib.sha256(sc_seed.read_bytes()).hexdigest(),
        command="python scripts/experiments/circ_seed.py",
    )
    compact(cat)
    record_avenue(
        id="circ-av",
        title="Circling Avenue",
        status="CLOSED-SCOPED",
        scope={"n": 8, "model": "mlp", "regime": "well_specified"},
        limiting_mechanism="Capacity limit",
        reopen_condition="Try n=16",
        evidence_strength="exploratory",
        run_ids=[r_seed.id[:8]],
        workspace_root=ws,
        catalog_dir=cat,
    )

    db = connect_catalog_db(cat, read_only=False)
    try:
        c1 = create_campaign(
            db,
            name="circ-1",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="circ-av",
            target_metric="b05",
            scope_n=8,
            scope_model="mlp",
            scope_regime="well_specified",
            workspace_root=ws,
        )
        conclude_campaign(db, c1.id, "failed", "failed 1", workspace_root=ws, catalog_dir=cat)

        # Cosmetic punctuation change ("well-specified" vs "well_specified") + placeholder scope_change rejected
        with pytest.raises(DirectionCirclingError, match="Placeholder"):
            create_campaign(
                db,
                name="bad-ph",
                project_slug="dirproj",
                mode="exploration",
                catalog_dir=cat,
                avenue_id="circ-av",
                scope_change="retrying",
                workspace_root=ws,
            )

        c2 = create_campaign(
            db,
            name="circ-2",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="circ-av",
            target_metric="b05",
            scope_n="8",
            scope_model="MLP",
            scope_regime="well-specified",
            scope_change="Trying different random seed",  # free-text alone does NOT reset circling
            workspace_root=ws,
        )
        conclude_campaign(db, c2.id, "failed", "failed 2", workspace_root=ws, catalog_dir=cat)

        c3 = create_campaign(
            db,
            name="circ-3",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="circ-av",
            target_metric="b05",
            scope_n=8,
            scope_model="mlp",
            scope_regime="well_specified",
            workspace_root=ws,
        )
        add_run_to_campaign(db, c3.id, r_seed.id, catalog_dir=cat)
        conclude_campaign(db, c3.id, "failed", "failed 3", workspace_root=ws, catalog_dir=cat)
    finally:
        db.close()

    rollup = build_avenue_rollup("circ-av", project_root=ws, catalog_dir=cat)
    assert rollup["circling_detected"] is True
    assert rollup["reopen_without_scope_change_count"] >= 2

    # Step-back trigger fires "avenue_circling"
    sb = run_stepback_triggers(c3.id, catalog_dir=cat, workspace_root=ws)
    assert "avenue_circling" in sb["active_triggers"]

    # strict_circling_gate blocks creating c4 without a structured scope delta
    db = connect_catalog_db(cat, read_only=False)
    try:
        with pytest.raises(DirectionCirclingError):
            create_campaign(
                db,
                name="circ-4-blocked",
                project_slug="dirproj",
                mode="exploration",
                catalog_dir=cat,
                avenue_id="circ-av",
                target_metric="b05",
                scope_n=8,
                scope_model="mlp",
                scope_regime="well_specified",
                workspace_root=ws,
            )

        # Structured scope delta (n=16, regime=epistatic) IS allowed!
        c4_ok = create_campaign(
            db,
            name="circ-4-scoped",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            avenue_id="circ-av",
            target_metric="b05",
            scope_n=16,
            scope_model="mlp",
            scope_regime="epistatic",
            workspace_root=ws,
        )
        assert c4_ok.id
    finally:
        db.close()

    # Separate avenue reopened WITH structured scope deltas does NOT falsely trigger circling
    reopen_avenue("circ-av", reason="Reopening with n=16", workspace_root=ws, catalog_dir=cat)
    update_avenue("circ-av", scope_n=16, scope_regime="epistatic", workspace_root=ws, catalog_dir=cat)
    # Clean non-circling avenue with scope delta
    ws2 = _init_project(tmp_path / "proj2")
    cat2 = tmp_path / "cat2"
    init_catalog(cat2)
    compact(cat2)
    db2 = connect_catalog_db(cat2, read_only=False)
    try:
        a1 = create_campaign(
            db2,
            name="scoped-1",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat2,
            avenue_id="clean-av",
            target_metric="b05",
            scope_n=8,
            scope_regime="well_specified",
            workspace_root=ws2,
        )
        conclude_campaign(db2, a1.id, "failed", "fails at n=8", workspace_root=ws2, catalog_dir=cat2)
        a2 = create_campaign(
            db2,
            name="scoped-2",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat2,
            avenue_id="clean-av",
            target_metric="b05",
            scope_n=16,
            scope_regime="epistatic",
            workspace_root=ws2,
        )
        conclude_campaign(db2, a2.id, "failed", "fails in epistatic", workspace_root=ws2, catalog_dir=cat2)
        a3 = create_campaign(
            db2,
            name="scoped-3",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat2,
            avenue_id="clean-av",
            target_metric="b05",
            scope_n=32,
            scope_regime="epistatic",
            workspace_root=ws2,
        )
    finally:
        db2.close()
    clean_rollup = build_avenue_rollup("clean-av", project_root=ws2, catalog_dir=cat2)
    assert clean_rollup["circling_detected"] is False
    assert clean_rollup["reopen_without_scope_change_count"] == 0
    assert a3.id

    # Independent StepBackReview clearance exempts circling & clears create_campaign
    circ_rev = StepBackReview(
        review_id="rev-circ-clear",
        campaign_id=c3.id,
        project_slug="dirproj",
        path_kind="open_analysis",
        reviewer_id="independent-pi",
        reviewer_kind="human",
        is_independent=True,
        input_snapshot_sha256="snap-sha",
        input_snapshot="{}",
        recommendation="PIVOT",
        escalation_level=1,
        open_analysis=OpenAnalysis(mode="advisor_convo", sections={"strategic_advice": "cleared_for_circling"}),
        created_at=(datetime.now(UTC) + timedelta(seconds=5)).isoformat(),
    )
    save_review_cool(circ_rev, cat)
    cleared_rollup = build_avenue_rollup("circ-av", project_root=ws, catalog_dir=cat)
    assert cleared_rollup["circling_detected"] is False

    # Pure .bth/closures.toml reopen transitions without campaigns trigger circling at K=2
    ws3 = _init_project(tmp_path / "proj3")
    cat3 = tmp_path / "cat3"
    init_catalog(cat3)
    r3 = _make_run(cat3, "eeee1111-1111-1111-1111-111111111111")
    compact(cat3)
    record_avenue(
        id="cl-circ",
        title="Closures circling",
        status="CLOSED-SCOPED",
        scope={"n": 8, "model": "mlp", "regime": "toy"},
        limiting_mechanism="Limit",
        reopen_condition="If retested",
        evidence_strength="exploratory",
        run_ids=[r3.id[:8]],
        workspace_root=ws3,
        catalog_dir=cat3,
    )
    reopen_avenue("cl-circ", reason="Reopen 1", workspace_root=ws3, catalog_dir=cat3)
    update_avenue("cl-circ", status="CLOSED-SCOPED", workspace_root=ws3, catalog_dir=cat3)
    reopen_avenue("cl-circ", reason="Reopen 2", workspace_root=ws3, catalog_dir=cat3)
    cl_rollup = build_avenue_rollup("cl-circ", project_root=ws3, catalog_dir=cat3)
    assert cl_rollup["circling_detected"] is True
    assert cl_rollup["reopen_without_scope_change_count"] >= 2


# ── FR-5: Corpus DSGN-009/010, Review, Triggers Backward Compat & CLI/MCP ──


def test_corpus_cards_rubric_compat_review_and_cli_mcp(tmp_path: Path, monkeypatch):
    # 1. Corpus DSGN-009 & DSGN-010
    load = load_corpus()
    by_id = {c.id: c for c in load.cards}
    assert "DSGN-009" in by_id
    assert "DSGN-010" in by_id
    assert by_id["DSGN-009"].see_also == ("DSGN-005", "DSGN-010")
    assert by_id["DSGN-010"].see_also == ("DSGN-009", "PREREG-001")

    ws = _init_project(tmp_path / "proj")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    compact(cat)

    py_path, _sc_path = _write_experiment_script(
        ws,
        "scripts/experiments/proxy_screen.py",
        _base_experiment_toml(
            '[direction]\navenue_id = "av-ui"\ntarget_metric = "nrf"\n'
            'metric_role = "intermediate"\nend_metric = "b05"\n'
            'headroom_waiver = "Initial screen"\nheadroom_waiver_owner = "Dr. Ada"\n'
        ),
    )
    ctx = build_context(py_path, catalog_dir=cat)
    assert ctx["has_intermediate_metric"] is True
    assert ctx["has_headroom_anchor"] is False
    fired, uneval = applicable_cards(ctx)
    assert not uneval
    fired_ids = {c.id for c in fired}
    assert "DSGN-009" in fired_ids
    assert "DSGN-010" in fired_ids
    assert evaluate_applies_when(by_id["DSGN-010"].applies_when or "", ctx) is True

    # CLI ref show DSGN-010
    ref_res = runner.invoke(app, ["ref", "show", "DSGN-010"])
    assert ref_res.exit_code == 0, ref_res.output
    assert "DSGN-010" in ref_res.output

    # 2. Backward compatibility: 5-dim rubric unchanged & evaluate_all_triggers without direction_context unchanged
    rubric_data, _ = load_rubric()
    assert len(rubric_data["dimensions"]) == 5
    assert len(CANONICAL_DIMENSIONS) == 5
    synth = evaluate_all_triggers({"id": "c1", "mode": "exploration"}, [])
    assert "intermediate_headroom_missing" not in synth["triggers_evaluated"]

    # 3. CLI & MCP direction tools + campaign review + stepback workspace_root/catalog_dir
    _py_done, sc_done = _write_experiment_script(
        ws,
        "scripts/experiments/other_done.py",
        _base_experiment_toml('[direction]\navenue_id = "av-ui"\ntarget_metric = "nrf"\n'),
    )
    r1 = _make_run(
        cat,
        "dddd1111-1111-1111-1111-111111111111",
        command="python scripts/experiments/other_done.py",
        sidecar_path="scripts/experiments/other_done.bth.toml",
        sidecar_sha256=hashlib.sha256(sc_done.read_bytes()).hexdigest(),
    )
    compact(cat)
    db = connect_catalog_db(cat, read_only=False)
    try:
        camp = create_campaign(
            db,
            name="ui-camp",
            project_slug="dirproj",
            mode="exploration",
            catalog_dir=cat,
            workspace_root=ws,
        )
        add_run_to_campaign(db, camp.id, r1.id, catalog_dir=cat)
    finally:
        db.close()

    bind_res = direction_bind_tool(
        campaign_id=camp.id,
        avenue_id="av-ui",
        target_metric="nrf",
        metric_role="intermediate",
        end_metric="b05",
        headroom_waiver="Pilot",
        headroom_waiver_owner="Dr. Ada",
        project_root=str(ws),
        catalog_dir=str(cat),
    )
    assert bind_res["ok"] is True

    chk_res = direction_check_tool(
        project_root=str(ws),
        catalog_dir=str(cat),
        target_metric="nrf",
        metric_role="intermediate",
        end_metric="b05",
        headroom_waiver="Pilot",
        headroom_waiver_owner="Dr. Ada",
    )
    assert chk_res["ok"] is True

    unrun_res = direction_unrun_arms_tool(
        project_root=str(ws), catalog_dir=str(cat), avenue_id="av-ui"
    )
    assert unrun_res["ok"] is True
    assert len(unrun_res["unrun_arms"]) == 1

    roll_res = direction_rollup_tool(
        avenue_id="av-ui", project_root=str(ws), catalog_dir=str(cat)
    )
    assert roll_res["ok"] is True
    assert roll_res["avenue"]["avenue_id"] == "av-ui"

    rev_out = campaign_review_tool(
        campaign_id=camp.id, catalog_dir=str(cat), workspace_root=str(ws)
    )
    assert "direction" in rev_out
    assert rev_out["direction"]["unrun_arms"]

    buf = StringIO()
    con = Console(file=buf, width=120, force_terminal=False)
    render_campaign_review(camp, rev_out, console=con)
    assert "Direction & Avenue Health" in buf.getvalue()

    # Stepback CLI & MCP with workspace_root & catalog_dir
    sb_cli = runner.invoke(
        app,
        [
            "stepback",
            "status",
            camp.id,
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
            "--json-output",
        ],
    )
    assert sb_cli.exit_code == 0, sb_cli.output
    sb_payload = json.loads(sb_cli.output)
    assert "unrun_arms_or_stale_siblings" in sb_payload["active_triggers"]

    brief_cli = runner.invoke(
        app,
        [
            "stepback",
            "brief",
            camp.id,
            "--catalog-dir",
            str(cat),
            "--workspace-root",
            str(ws),
        ],
    )
    assert brief_cli.exit_code == 0, brief_cli.output
    assert "Direction & Avenue Diagnostics" in brief_cli.output

    # CLI direction subcommands
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    d_cli = runner.invoke(app, ["direction", "rollup", "--project-root", str(ws), "--catalog-dir", str(cat)])
    assert d_cli.exit_code == 0, d_cli.output

    # Verify lint_project surfaces direction warnings when catalog is attached
    issues = lint_project(ws)
    assert any(i.issue == "direction_unrun_arm" for i in issues)

    # Check async MCP stepback wrappers accept workspace_root and catalog_dir cleanly
    import asyncio

    async def _check_async():
        s = await stepback_status(camp.id, workspace_root=str(ws), catalog_dir=str(cat))
        t = await stepback_run(camp.id, dry_run=True, workspace_root=str(ws), catalog_dir=str(cat))
        b = await stepback_brief(camp.id, workspace_root=str(ws), catalog_dir=str(cat))
        return s, t, b

    s_out, t_out, b_out = asyncio.run(_check_async())
    assert "unrun_arms_or_stale_siblings" in s_out["active_triggers"]
    assert "unrun_arms_or_stale_siblings" in t_out["active_triggers"]
    assert "Direction & Avenue Diagnostics" in b_out["brief_markdown"]
