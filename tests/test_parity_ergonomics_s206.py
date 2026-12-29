"""Tests for Sprint #206 Track 4: Parity Ergonomics & Quick P3 Pack.

Covers:
- #4121: [parity.records.<id>] config resolution in record_config.py + CLI/MCP wiring
- #4120: bth parity regrade + MCP mirror + §3.11 hint in report.py
- #4124: bth parity supersede + stale-declaration pooled-run grade output
- #4125: Amended-record badge wording when registered runs were superseded
- #3975 & #4082: bathos-rigor-gates SKILL.md and parity-cleanroom-and-ledger.md refresh
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.errors import BathosErrorCode, ParityRecordConfigError, ParityRegradeError
from bathos.mcp import (
    parity_audit_tool,
    parity_regrade_tool,
    parity_report_diff_tool,
    parity_stale_tool,
    parity_supersede_tool,
)
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.gate_ladder import render_gate_mode_state_template
from bathos.parity.grader import grade_parity_record
from bathos.parity.judgement import append_judgement
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.record_config import load_record_config, resolve_record_options
from bathos.parity.register import register_parity_record
from bathos.parity.regrade import regrade_parity_record
from bathos.parity.report import ParityReportVerifyError, build_parity_report, verify_parity_report
from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0, canonical_json, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.parity.supersede import supersede_parity_runs
from bathos.schema import Run
from bathos.supersession import add_supersession_edge
from bathos.validity import ValidityResult, resolve_validity
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_registry_seed import DEFAULT_TEST_REGISTRY_ID, seed_default_test_registry

cli_runner = CyclopticRunner()

_REG_ID = DEFAULT_TEST_REGISTRY_ID
_DISPATCH_1 = "dsp_1111222233334444"
_DISPATCH_2 = "dsp_5555666677778888"
_DISPATCH_3 = "dsp_9999000011112222"


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@bathos.local"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# s206 ergonomics test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), text=True
    ).strip()


def _declaration_toml(
    record_id: str,
    *,
    mode: str = "confirmatory",
    atol: str = "1e-4",
) -> str:
    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    return without_declared_frameworks(f"""\
[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "{mode}"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false

[implementation]
name = "aminx"
repo = "https://github.com/bathos-tests/aminx"
licence = "MIT"
third_party = false

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }}
licence = "MIT"

[registry]
registry_id = "{_REG_ID}"
drift_status_max_age_days = 30

[[use]]
id = "use-tol"
purpose = "Verify residue score equivalence"
output_type = "scores"
quantity = "scores"
parity_kind = "within_tolerance"
metric = {{ id = "max_abs_diff", impl = "bathos.parity.metrics:compare_within_tolerance" }}
negative_control = {{ kind = "perturbed_weights", impl = "nc.py", expect = "fail" }}
judgement_id = "jdg_1111000000000001"
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[[tolerance]]
id = "tol-default"
dtype = "float32"
applies_to = ["model"]
atol = {atol}
rtol = 1e-4
basis = "owner_stated"
judgement_id = "jdg_1111000000000002"

[[cell_plan]]
use_id = "use-tol"
component_id = "model"
knob_setting = {{}}
axis_value = {{ target = "1ubq" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "tol-default"

[environment]
pool_critical = [{pool_str}]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
""")


def _seed_store(store_dir: Path) -> str:
    record_dispatch_actor(store_dir, _DISPATCH_1, agent_name="metric-author")
    record_dispatch_actor(store_dir, _DISPATCH_2, agent_name="tol-author")
    record_dispatch_actor(store_dir, _DISPATCH_3, agent_name="amend-author")
    append_judgement(
        store_dir,
        {
            "id": "jdg_1111000000000001",
            "step": "choose_metric",
            "subject": "record/use:use-tol",
            "choice": "max_abs_diff <= 1e-4",
            "rationale": "Exact elementwise bound for fp32 port.",
            "alternatives": [{"option": "rtol=1e-2", "why_set_aside": "too loose"}],
            "wrong_if": "any residue score exceeds 1e-4",
            "actor": {"kind": "agent", "name": "metric-author", "dispatch_id": _DISPATCH_1},
            "created_at": "2026-11-23T10:00:00+00:00",
        },
    )
    append_judgement(
        store_dir,
        {
            "id": "jdg_1111000000000002",
            "step": "set_tolerance",
            "subject": "record/tolerance:tol-default",
            "choice": "atol=1e-4, rtol=1e-4",
            "rationale": "Standard fp32 numerical precision floor.",
            "wrong_if": "fp64 reference shows < 1e-6 discrepancy",
            "actor": {"kind": "agent", "name": "tol-author", "dispatch_id": _DISPATCH_2},
            "created_at": "2026-11-23T10:01:00+00:00",
        },
    )
    seed_default_test_registry(ParityStore(store_dir))
    return ParityStore(store_dir).put_bytes(
        canonical_json(
            {
                "schema_version": "env_blob/1",
                "python_version": "3.13.12",
                "platform": "linux",
                "packages": {},
                "git_hash": "0" * 40,
                "git_dirty": False,
                "git_provenance_source": "git",
                "env_completeness": "complete",
                "complete": True,
            }
        ).encode("utf-8")
    )


def _write_evidence_run(
    *,
    store_dir: Path,
    cat_dir: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    git_hash: str,
    env_sha: str,
    ours_val: float,
    ref_val: float,
    timestamp: str,
    status: str = "completed",
    outcome: str = "pass",
    git_dirty: bool = False,
    env_completeness: str = "complete",
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="demo-ergo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=git_hash,
            git_branch="main",
            git_dirty=git_dirty,
            timestamp=datetime.fromisoformat(timestamp),
            exit_code=0 if status == "completed" else 1,
            status=status,
            outcome=outcome,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness=env_completeness,
            env_blob_sha256=env_sha,
        ),
        cat_dir,
    )
    ref_env_sha = complete_reference_env_blob(store_dir)
    ours_arr = {"scores": np.array([ours_val], dtype=np.float32)}
    ref_arr = {"scores": np.array([ref_val], dtype=np.float32)}
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(
            store_dir, run_id, ours_arrays=ours_arr, ref_arrays=ref_arr
        ),
        ref_env_blob_sha256=ref_env_sha,
    )


def _setup_workspace(
    tmp_path: Path,
    *,
    record_id: str = "ergo-rec-v1",
    mode: str = "confirmatory",
    atol: str = "1e-4",
    configure_record_table: bool = True,
) -> dict[str, Path | str]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    store_dir = tmp_path / "parity_store"
    store_dir.mkdir(parents=True)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)

    head_sha = _init_git_repo(repo_dir)
    decl_dir = repo_dir / "scripts" / "parity"
    decl_dir.mkdir(parents=True)
    decl_path = decl_dir / f"{record_id}.parity.bth.toml"
    decl_path.write_text(_declaration_toml(record_id, mode=mode, atol=atol), encoding="utf-8")

    rec_section = ""
    if configure_record_table:
        rec_section = f"""
[parity.records.{record_id}]
store = "{store_dir}"
catalog = "{cat_dir}"
declaration = "scripts/parity/{record_id}.parity.bth.toml"
project_root = "."
"""
    (repo_dir / ".bth.toml").write_text(
        f'[project]\nname = "demo-ergo"\nslug = "demo-ergo"\n{rec_section}',
        encoding="utf-8",
    )
    env_sha = _seed_store(store_dir)
    cid = compute_cell_id("model", "use-tol", {}, {"target": "1ubq"}, "toy", "fixture")
    return {
        "repo": repo_dir,
        "store": store_dir,
        "cat": cat_dir,
        "decl": decl_path,
        "head": head_sha,
        "env_sha": env_sha,
        "cid": cid,
        "record_id": record_id,
    }


def test_record_config_resolution_and_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4121: parse [parity.records.<id>], resolve omitted flags, and let explicit flags override."""
    ws = _setup_workspace(tmp_path, record_id="cfg-rec-v1")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])

    cfg = load_record_config("cfg-rec-v1", start_dir=repo)
    assert cfg is not None
    assert cfg.store == store.resolve()
    assert cfg.catalog == cat.resolve()
    assert cfg.declaration == decl.resolve()
    assert cfg.project_root == repo.resolve()

    res = resolve_record_options("cfg-rec-v1", start_dir=repo)
    assert res.from_config is True
    assert res.store == str(store.resolve()) and res.store_source == "config"
    assert res.catalog == str(cat.resolve()) and res.catalog_source == "config"
    assert res.declaration == str(decl.resolve()) and res.declaration_source == "config"
    assert "store=" in res.format_summary()
    assert "(config)" in res.format_summary()

    override_store = tmp_path / "override_store"
    res_ovr = resolve_record_options("cfg-rec-v1", parity_store=str(override_store), start_dir=repo)
    assert res_ovr.store == str(override_store)
    assert res_ovr.store_source == "cli"
    assert res_ovr.catalog_source == "config"

    # Unknown key in [parity.records.<id>] fails closed
    (repo / ".bth.toml").write_text(
        '[project]\nslug = "demo-ergo"\n[parity.records.cfg-rec-v1]\nbogus = "x"\n',
        encoding="utf-8",
    )
    with pytest.raises(ParityRecordConfigError, match="unknown key"):
        load_record_config("cfg-rec-v1", start_dir=repo)

    # Restore valid config and test CLI --record resolution across commands
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "demo-ergo"\n[parity.records.cfg-rec-v1]\nstore = "{store}"\ncatalog = "{cat}"\ndeclaration = "scripts/parity/cfg-rec-v1.parity.bth.toml"\nproject_root = "."\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    declare_parity_record(decl, parity_store=store)
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="cfg-rec-v1",
        cell_id=str(ws["cid"]),
        run_id="r-cfg-1",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )

    grade_res = cli_runner.invoke(cli_app, ["parity", "grade", "--record", "cfg-rec-v1"])
    assert grade_res.exit_code == 0, grade_res.output
    assert "resolved parity record cfg-rec-v1" in grade_res.output
    assert "(config)" in grade_res.output
    assert "graded cfg-rec-v1:" in grade_res.output

    build_res = cli_runner.invoke(cli_app, ["parity", "report", "build", "--record", "cfg-rec-v1"])
    assert build_res.exit_code == 0, build_res.output
    assert "resolved parity record cfg-rec-v1" in build_res.output
    assert "report:" in build_res.output

    audit_res = cli_runner.invoke(cli_app, ["parity", "audit", "--record", "cfg-rec-v1"])
    assert audit_res.exit_code == 0, audit_res.output
    assert "OK: parity record cfg-rec-v1 clean" in audit_res.output

    # MCP mirror checks with [parity.records.<id>]
    mcp_audit = parity_audit_tool(record="cfg-rec-v1", project_root=str(repo))
    assert mcp_audit["ok"] is True
    assert mcp_audit["resolved"]["from_config"] is True

    mcp_stale = parity_stale_tool(record="cfg-rec-v1", project_root=str(repo))
    assert mcp_stale["ok"] is True
    assert mcp_stale["resolved"]["from_config"] is True

    # Edge cases (#4121): unsafe record id raises ParityRecordConfigError cleanly
    with pytest.raises(ParityRecordConfigError):
        load_record_config("../escape", start_dir=repo)
    bad_where = cli_runner.invoke(cli_app, ["parity", "where", "--record", "../escape"])
    assert bad_where.exit_code == 1
    assert "resolved parity record" not in bad_where.output

    # report render --record must NOT pollute stdout with resolved banner
    render_res = cli_runner.invoke(
        cli_app, ["parity", "report", "render", "--record", "cfg-rec-v1"]
    )
    assert render_res.exit_code == 0, render_res.output
    assert "resolved parity record" not in render_res.stdout
    assert "resolved parity record cfg-rec-v1" in render_res.stderr

    # With start_dir=None and --decl-path outside repo, cwd .bth.toml is still resolved first
    outside_decl = tmp_path / "external_dir" / "outside.parity.bth.toml"
    outside_decl.parent.mkdir(parents=True, exist_ok=True)
    outside_decl.write_text(decl.read_text(encoding="utf-8"), encoding="utf-8")
    ext_res = resolve_record_options("cfg-rec-v1", decl_path=str(outside_decl))
    assert ext_res.from_config is True
    assert ext_res.store == str(store.resolve())
    assert ext_res.declaration == str(outside_decl)

    # Path-like target passed to `parity stale <decl.toml>` must not trigger Invalid record_id
    stale_path_res = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "stale",
            str(decl),
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert stale_path_res.exit_code == 0, stale_path_res.output
    assert json.loads(stale_path_res.output)["record_id"] == "cfg-rec-v1"

    # parity_audit_tool with project_root="" honors BTH_WORKSPACE_ROOT before resolving config
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))
    monkeypatch.chdir(tmp_path)
    mcp_audit_env = parity_audit_tool(record="cfg-rec-v1")
    assert mcp_audit_env["ok"] is True
    assert mcp_audit_env["resolved"]["from_config"] is True


def test_regrade_workflow_and_refusal_and_rev11_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4120: versioned regrade, diff refusal unless --accept-changes --reason, audit, §3.11 hint."""
    ws = _setup_workspace(tmp_path, record_id="regrade-rec-v1")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")

    declare_parity_record(decl, parity_store=store)
    seed_passing_nc(
        store,
        cat,
        "regrade-rec-v1",
        use_id="use-tol",
        project_slug="demo-ergo",
        decl_sha=hashlib.sha256(decl.read_bytes()).hexdigest(),
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="regrade-rec-v1",
        cell_id=str(ws["cid"]),
        run_id="r-rg-1",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )
    g1 = grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    assert g1.result["cells"][0]["verdict"] == "pass", g1.result["cells"][0]
    rep1_path, _rep1 = build_parity_report(
        g1.result_path, decl_path=decl, parity_store=store, catalog_dir=cat
    )
    assert rep1_path.is_file()

    # §3.11 refusal message in report.py names `bth parity regrade`
    stripped = json.loads(g1.result_path.read_text(encoding="utf-8"))
    stripped["cell_counts"].pop("dirty_runs", None)
    old_res_path = decl.parent / "old_rev10.parity.result.json"
    old_res_path.write_text(json.dumps(stripped), encoding="utf-8")
    with pytest.raises(ParityReportVerifyError, match="bth parity regrade"):
        build_parity_report(old_res_path, decl_path=decl, parity_store=store, catalog_dir=cat)

    # Clean regrade with no blocking changes -> succeeds, writes .v2. artifacts, runs audit
    rg1 = cli_runner.invoke(cli_app, ["parity", "regrade", "regrade-rec-v1"])
    assert rg1.exit_code == 0, rg1.output
    assert "regraded regrade-rec-v1:" in rg1.output
    assert "diff=no blocking changes" in rg1.output
    assert "audit=ok" in rg1.output
    assert (decl.parent / "regrade-rec-v1.v2.parity.result.json").is_file()
    assert (decl.parent / "regrade-rec-v1.v2.parity.report.json").is_file()

    # Add a failing run so verdict changes (pass -> fail) -> regrade must refuse without --accept-changes
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="regrade-rec-v1",
        cell_id=str(ws["cid"]),
        run_id="r-rg-2-fail",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=9.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:06:00+00:00",
    )
    rg_refuse = cli_runner.invoke(cli_app, ["parity", "regrade", "regrade-rec-v1", "--json"])
    assert rg_refuse.exit_code == 1
    refuse_payload = json.loads(rg_refuse.output)
    assert refuse_payload["ok"] is False
    assert refuse_payload["error_code"] == BathosErrorCode.PARITY_REGRADE_ERROR.value
    assert "verdict_changes=" in refuse_payload["error"]
    # Refusal must leave zero orphan .v3 artifacts on disk!
    assert not (decl.parent / "regrade-rec-v1.v3.parity.result.json").exists()
    assert not (decl.parent / "regrade-rec-v1.v3.parity.report.json").exists()

    # --accept-changes with empty reason is refused (also leaves no orphan .v3 files)
    rg_no_reason = cli_runner.invoke(
        cli_app,
        ["parity", "regrade", "regrade-rec-v1", "--accept-changes", "--reason", "   ", "--json"],
    )
    assert rg_no_reason.exit_code == 1
    assert "non-empty --reason" in json.loads(rg_no_reason.output)["error"]
    assert not (decl.parent / "regrade-rec-v1.v3.parity.result.json").exists()

    # Follow-up --accept-changes WITHOUT --previous-report diffs against .v2 (not an orphan) and accepts
    rg_accept = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "regrade",
            "regrade-rec-v1",
            "--accept-changes",
            "--reason",
            "intentional failure reproduction on r-rg-2-fail",
            "--json",
        ],
    )
    assert rg_accept.exit_code == 0, rg_accept.output
    accept_payload = json.loads(rg_accept.output)
    assert accept_payload["changes_accepted"] is True
    assert accept_payload["previous_report_path"].endswith("regrade-rec-v1.v2.parity.report.json")
    assert accept_payload["blocking_changes"]["verdict_changes"]

    # Gate-stage change (shadow -> enforce) alters gates & T1 badge and must also block without --accept-changes
    mode_dir = tmp_path / "mode_state"
    mode_dir.mkdir()
    (mode_dir / "parity.g01.toml").write_text(
        render_gate_mode_state_template(
            "parity.g01",
            description="G01 test",
            enforcer_symbol="bathos.parity.schema:validate_declaration",
            threshold_basis="spec",
            current_stage="enforce",
            target_stage="enforce",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ParityRegradeError, match=r"badge_changes=.*gate_changes="):
        regrade_parity_record(
            "regrade-rec-v1",
            mode_state_dir=mode_dir,
            track_run=False,
            project_root=str(repo),
        )
    assert not (decl.parent / "regrade-rec-v1.v4.parity.result.json").exists()

    # --accept-changes with non-empty reason succeeds (MCP mirror)
    mcp_rg = parity_regrade_tool(
        record="regrade-rec-v1",
        previous_report=str(rep1_path),
        accept_changes=True,
        reason="intentional failure reproduction on r-rg-2-fail",
        project_root=str(repo),
    )
    assert mcp_rg["ok"] is True
    assert mcp_rg["changes_accepted"] is True
    assert mcp_rg["accept_reason"] == "intentional failure reproduction on r-rg-2-fail"
    assert mcp_rg["audit"]["ok"] is True

    # report diff --record <id> compares the latest two reports automatically
    mcp_diff = parity_report_diff_tool(record="regrade-rec-v1", project_root=str(repo))
    assert mcp_diff["ok"] is True


def test_supersede_workflow_and_stale_decl_grade_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4124: list evidence runs, propose & record supersession edges, and warn on stale-decl pooled runs."""
    ws = _setup_workspace(tmp_path, record_id="sup-rec-v1", mode="exploratory")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")

    declare_parity_record(decl, parity_store=store)
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-rec-v1",
        cell_id=str(ws["cid"]),
        run_id="r-old-decl",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )

    # Update declaration (exploratory) so r-old-decl now cites a superseded declaration
    decl.write_text(
        decl.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 2e-4"), encoding="utf-8"
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    declare_parity_record(decl, parity_store=store)
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-rec-v1",
        cell_id=str(ws["cid"]),
        run_id="r-new-decl",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:08:00+00:00",
    )

    # Exploratory grade pools both r-old-decl and r-new-decl -> CLI grade output must name r-old-decl!
    grade_out = cli_runner.invoke(cli_app, ["parity", "grade", "--record", "sup-rec-v1"])
    assert grade_out.exit_code == 0, grade_out.output
    assert "r-old-decl" in grade_out.output
    assert "cites declaration" in grade_out.output
    assert "bth parity supersede --record sup-rec-v1" in grade_out.output

    # Dry-run supersede lists runs and proposes r-old-decl -> r-new-decl
    sup_dry = cli_runner.invoke(
        cli_app, ["parity", "supersede", "--record", "sup-rec-v1", "--json"]
    )
    assert sup_dry.exit_code == 0, sup_dry.output
    sup_payload = json.loads(sup_dry.output)
    assert sup_payload["ok"] is True
    by_id = {r["run_id"]: r for r in sup_payload["evidence_runs"]}
    assert by_id["r-old-decl"]["current_pooling"] == "pooled:stale_declaration"
    assert by_id["r-new-decl"]["current_pooling"] == "pooled"
    assert len(sup_payload["proposed_edges"]) == 1
    assert sup_payload["proposed_edges"][0]["entity_id"] == "r-old-decl"
    assert sup_payload["proposed_edges"][0]["superseded_by_id"] == "r-new-decl"

    # --apply without --reason refuses
    sup_no_reason = cli_runner.invoke(
        cli_app, ["parity", "supersede", "--record", "sup-rec-v1", "--apply", "--json"]
    )
    assert sup_no_reason.exit_code == 1
    assert "--reason is required" in json.loads(sup_no_reason.output)["error"]

    # Apply via MCP / CLI records the edge; subsequent grade no longer pools r-old-decl
    sup_apply = parity_supersede_tool(
        record="sup-rec-v1",
        apply=True,
        reason="r-old-decl ran under superseded declaration",
        project_root=str(repo),
    )
    assert sup_apply["ok"] is True
    assert len(sup_apply["recorded_edges"]) == 1

    grade_after = cli_runner.invoke(cli_app, ["parity", "grade", "--record", "sup-rec-v1"])
    assert grade_after.exit_code == 0, grade_after.output
    # No longer pooled or warned about: the only line that names it says that it was replaced.
    named = [line for line in grade_after.output.splitlines() if "r-old-decl" in line]
    assert len(named) == 1, grade_after.output
    assert named[0].startswith("Superseded runs (1), replaced by later runs: r-old-decl.")
    assert "cites declaration" not in grade_after.output
    graded = json.loads(
        cli_runner.invoke(
            cli_app, ["parity", "supersede", "--record", "sup-rec-v1", "--json"]
        ).output
    )
    pooling = {r["run_id"]: r["current_pooling"] for r in graded["evidence_runs"]}
    assert not pooling["r-old-decl"].startswith("pooled"), pooling
    assert pooling["r-new-decl"] == "pooled"


def test_supersede_ignores_unhealthy_replacement_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4124: dirty, incomplete-env, and hidden/void runs are never proposed as replacement targets."""
    ws = _setup_workspace(tmp_path, record_id="sup-health-v1", mode="exploratory")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")

    declare_parity_record(decl, parity_store=store)
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-health-v1",
        cell_id=str(ws["cid"]),
        run_id="r-old-stale",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )

    decl.write_text(
        decl.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 2e-4"), encoding="utf-8"
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    declare_parity_record(decl, parity_store=store)

    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-health-v1",
        cell_id=str(ws["cid"]),
        run_id="r-dirty-cand",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:07:00+00:00",
        git_dirty=True,
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-health-v1",
        cell_id=str(ws["cid"]),
        run_id="r-partial-cand",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:08:00+00:00",
        env_completeness="partial",
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="sup-health-v1",
        cell_id=str(ws["cid"]),
        run_id="r-void-cand",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:09:00+00:00",
    )

    def _patched_validity(
        run_ids: list[str], cat_dir: Path | None = None
    ) -> dict[str, ValidityResult]:
        res = resolve_validity(run_ids, cat_dir)
        if "r-void-cand" in run_ids:
            res["r-void-cand"] = ValidityResult(
                run_id="r-void-cand",
                state="void",
                reason="instrument defect",
                replacement_id=None,
                version_source="recorded",
                evidence_tier="confirmatory",
                is_hidden=True,
            )
        return res

    monkeypatch.setattr("bathos.parity.supersede.resolve_validity", _patched_validity)

    sup = supersede_parity_runs("sup-health-v1", project_root=str(repo))
    assert sup.proposed_edges == []
    unpaired_ids = {row["run_id"] for row in sup.unpaired_candidates}
    assert "r-old-stale" in unpaired_ids
    by_id = {row["run_id"]: row for row in sup.evidence_runs}
    assert by_id["r-void-cand"]["current_pooling"] == "hidden:void"
    assert "dirty_git_state" in by_id["r-dirty-cand"]["triggers"]
    assert "env_completeness:partial" in by_id["r-partial-cand"]["triggers"]


def test_amended_record_superseded_runs_badge_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4125: amended record with superseded registered runs renders clear 'not re-run' badge with date & judgement_id."""
    ws = _setup_workspace(tmp_path, record_id="badge-amd-v1", mode="confirmatory", atol="1e-6")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")

    declare_parity_record(decl, parity_store=store)
    seed_passing_nc(
        store,
        cat,
        "badge-amd-v1",
        use_id="use-tol",
        project_slug="demo-ergo",
        decl_sha=hashlib.sha256(decl.read_bytes()).hexdigest(),
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="badge-amd-v1",
        cell_id=str(ws["cid"]),
        run_id="r-reg-1",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0001,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )

    # Amend declaration with a valid amend judgement on 2026-11-23
    from bathos.observations import create_observation

    write_run(
        Run(
            id="r-obs-ref",
            project_slug="demo-ergo",
            command="bth run obs.py",
            argv=["obs.py"],
            git_hash=str(ws["head"]),
            git_branch="main",
            git_dirty=False,
            timestamp=datetime(2026, 11, 23, 10, 6, 0, tzinfo=UTC),
            exit_code=0,
            status="completed",
            outcome="pass",
            epistemic_class="exploratory",
            env_completeness="complete",
        ),
        cat,
    )
    obs_rec = create_observation(
        text="fp32 tolerance needs widening based on ref probe",
        run_id="r-obs-ref",
        project_root=repo,
        catalog_dir=cat,
    )
    append_judgement(
        store,
        {
            "id": "jdg_9999000000004125",
            "step": "amend",
            "subject": "record/tolerance:tol-default",
            "choice": "widen atol to 1e-2",
            "rationale": "fp32 discrepancy is benign and bounded by 1e-2.",
            "why_original_wrong": "1e-6 was tighter than fp32 accumulation",
            "observed": [obs_rec.id],
            "evidence": [{"observation_id": obs_rec.id, "bears_on": ["tolerance:tol-default"]}],
            "alternatives": [{"option": "keep 1e-6", "why_set_aside": "false fail"}],
            "wrong_if": "error exceeds 1e-2",
            "actor": {"kind": "agent", "name": "amend-author", "dispatch_id": _DISPATCH_3},
            "created_at": "2026-11-23T10:07:00+00:00",
        },
    )

    decl.write_text(
        decl.read_text(encoding="utf-8").replace("atol = 1e-6", "atol = 1e-2"), encoding="utf-8"
    )
    set_ledger_clock(datetime(2026, 11, 23, 10, 8, 0, tzinfo=UTC))
    amend_parity_record(
        decl,
        judgement_id="jdg_9999000000004125",
        parity_store=store,
        catalog_dir=cat,
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="badge-amd-v1",
        cell_id=str(ws["cid"]),
        run_id="r-amd-2",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0001,
        ref_val=1.0,
        timestamp="2026-11-23T10:09:00+00:00",
    )

    # Supersede r-reg-1 -> r-amd-2
    sup_res = parity_supersede_tool(
        record="badge-amd-v1",
        apply=True,
        reason="r-reg-1 superseded after tolerance amendment",
        project_root=str(repo),
    )
    assert sup_res["ok"] is True and len(sup_res["recorded_edges"]) == 1

    g = grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    rep_path, rep = build_parity_report(
        g.result_path, decl_path=decl, parity_store=store, catalog_dir=cat
    )

    t0 = rep["badge"]["t0"]
    t1 = rep["badge"]["t1"]
    expected_seg = (
        "as registered (amended 2026-11-23, runs superseded, jdg_9999000000004125): not re-run"
    )
    assert expected_seg in t0
    assert expected_seg in t1
    assert "as registered: NO RESULT" not in t0
    assert "partial (1 not run)" not in t0

    v_info = verify_parity_report(
        rep_path, result_path=g.result_path, decl_path=decl, parity_store=store, catalog_dir=cat
    )
    assert v_info["result_verified"] is True


def test_amended_record_nonsuperseded_registered_run_does_not_claim_runs_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4125: superseding only an amended run must NOT trigger 'runs superseded' on registered dual display."""
    ws = _setup_workspace(tmp_path, record_id="badge-nosup-v1", mode="confirmatory", atol="1e-6")
    repo = Path(ws["repo"])
    store = Path(ws["store"])
    cat = Path(ws["cat"])
    decl = Path(ws["decl"])
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")

    declare_parity_record(decl, parity_store=store)
    seed_passing_nc(
        store,
        cat,
        "badge-nosup-v1",
        use_id="use-tol",
        project_slug="demo-ergo",
        decl_sha=hashlib.sha256(decl.read_bytes()).hexdigest(),
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="badge-nosup-v1",
        cell_id=str(ws["cid"]),
        run_id="r-reg-keep",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:05:00+00:00",
    )
    grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    register_parity_record(decl, parity_store=store, catalog_dir=cat)

    from bathos.observations import create_observation

    write_run(
        Run(
            id="r-obs-nosup",
            project_slug="demo-ergo",
            command="bth run obs.py",
            argv=["obs.py"],
            git_hash=str(ws["head"]),
            git_branch="main",
            git_dirty=False,
            timestamp=datetime(2026, 11, 23, 10, 6, 0, tzinfo=UTC),
            exit_code=0,
            status="completed",
            outcome="pass",
            epistemic_class="exploratory",
            env_completeness="complete",
        ),
        cat,
    )
    obs_rec = create_observation(
        text="widen tolerance after registration",
        run_id="r-obs-nosup",
        project_root=repo,
        catalog_dir=cat,
    )
    append_judgement(
        store,
        {
            "id": "jdg_9999000000004126",
            "step": "amend",
            "subject": "record/tolerance:tol-default",
            "choice": "widen atol to 1e-2",
            "rationale": "tolerance widening after initial registration.",
            "why_original_wrong": "1e-6 was tighter than target fp32 bound",
            "observed": [obs_rec.id],
            "evidence": [{"observation_id": obs_rec.id, "bears_on": ["tolerance:tol-default"]}],
            "alternatives": [{"option": "keep 1e-6", "why_set_aside": "too tight"}],
            "wrong_if": "error exceeds 1e-2",
            "actor": {"kind": "agent", "name": "amend-author", "dispatch_id": _DISPATCH_3},
            "created_at": "2026-11-23T10:07:00+00:00",
        },
    )

    decl.write_text(
        decl.read_text(encoding="utf-8").replace("atol = 1e-6", "atol = 1e-2"), encoding="utf-8"
    )
    set_ledger_clock(datetime(2026, 11, 23, 10, 8, 0, tzinfo=UTC))
    amend_parity_record(
        decl,
        judgement_id="jdg_9999000000004126",
        parity_store=store,
        catalog_dir=cat,
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="badge-nosup-v1",
        cell_id=str(ws["cid"]),
        run_id="r-amd-bad",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:09:00+00:00",
    )
    _write_evidence_run(
        store_dir=store,
        cat_dir=cat,
        decl_path=decl,
        record_id="badge-nosup-v1",
        cell_id=str(ws["cid"]),
        run_id="r-amd-good",
        git_hash=str(ws["head"]),
        env_sha=str(ws["env_sha"]),
        ours_val=1.0,
        ref_val=1.0,
        timestamp="2026-11-23T10:10:00+00:00",
    )
    add_supersession_edge(
        entity_type="run",
        entity_id="r-amd-bad",
        superseded_by_type="run",
        superseded_by_id="r-amd-good",
        reason="amended run replaced by rerun",
        catalog_dir=cat,
    )

    g = grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    dual = g.result["dual_display_result"]
    assert dual is not None
    assert dual.get("runs_superseded") is not True
    assert not (dual.get("cell_counts") or {}).get("superseded_runs")

    _rep_path, rep = build_parity_report(
        g.result_path, decl_path=decl, parity_store=store, catalog_dir=cat
    )
    assert "runs superseded" not in rep["badge"]["t0"]
    assert "runs superseded" not in rep["badge"]["t1"]
    assert "not re-run" not in rep["badge"]["t0"]


def test_docs_and_rigor_gates_skill_refresh() -> None:
    """#3975 & #4082: bathos-rigor-gates SKILL.md and parity-cleanroom-and-ledger.md reflect live CLI/MCP."""
    repo_root = Path(__file__).resolve().parent.parent
    rigor_skill = (
        repo_root / "agent_assets" / "skills" / "bathos-rigor-gates" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "--guard " not in rigor_skill
    assert "--guards" in rigor_skill
    assert "conclude --force-verdict" not in rigor_skill
    assert "--show-context" not in rigor_skill
    assert "--outcome-label" in rigor_skill
    assert "--graph" in rigor_skill

    cleanroom_doc = (
        repo_root
        / "agent_assets"
        / "skills"
        / "using-bathos"
        / "references"
        / "parity-cleanroom-and-ledger.md"
    ).read_text(encoding="utf-8")
    # what a user needs: the live command, its MCP tool and the option, not the work-package label
    assert "bth cleanroom audit" in cleanroom_doc
    assert "cleanroom_audit" in cleanroom_doc
    assert "--require-l3" in cleanroom_doc
    assert "planned / unimplemented" not in cleanroom_doc
