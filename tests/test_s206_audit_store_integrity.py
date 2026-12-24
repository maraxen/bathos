"""Tests for Sprint #206 Track 1: Audit & Store Integrity Pack (#4113, #4119, #4122, #4123)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, read_runs, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.errors import (
    EXCEPTION_TO_CODE,
    RESOLUTION_HINTS,
    AuditUsageError,
    BathosErrorCode,
)
from bathos.mcp import (
    mcp_parity_audit_tool,
    parity_audit_tool,
    parity_readiness_tool,
    parity_stale_tool,
)
from bathos.parity.amend import amend_parity_record
from bathos.parity.audit import audit_parity_store
from bathos.parity.compared_call import compared_call
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import CellEvidenceError, write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.npy_stdlib import RawArray, StringArray
from bathos.parity.pins import assess_record_staleness
from bathos.parity.readiness import evaluate_readiness
from bathos.parity.record_audit import (
    AuditRegressionError,
    audit_parity_record,
    record_dispatch_actor,
)
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import (
    STANDARD_POOL_CRITICAL_1_0_0,
    canonical_json,
    compute_cell_id,
    validate_declaration,
)
from bathos.parity.store import ParityStore, atomic_write_json
from bathos.runner import run_advisories_var, run_script
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_env_seed import keyed_both_sides, without_declared_frameworks
from tests._parity_registry_seed import (
    DEFAULT_TEST_COMMITS,
    DEFAULT_TEST_REGISTRY_ID,
    seed_verified_registry,
)

cli_runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@bathos.local"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# s206 test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _declaration_toml(record_id: str, *, extra_parity: str = "", extra_top: str = "") -> str:
    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    return without_declared_frameworks(
        f"""\
{extra_top}
[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false
{extra_parity}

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
registry_id = "{DEFAULT_TEST_REGISTRY_ID}"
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
atol = 1e-4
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
"""
    )


def _seed_clean_record(tmp_path: Path, record_id: str = "s206-clean-v1") -> dict[str, Any]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git_sha = _init_git_repo(repo)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "demo"\nroot = "{repo}"\n', encoding="utf-8"
    )
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    store = ParityStore(store_dir)

    d1 = "dsp_1111222233334444"
    d2 = "dsp_5555666677778888"
    record_dispatch_actor(store_dir, d1, agent_name="metric-author")
    record_dispatch_actor(store_dir, d2, agent_name="tol-author")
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
            "actor": {"kind": "agent", "name": "metric-author", "dispatch_id": d1},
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
            "actor": {"kind": "agent", "name": "tol-author", "dispatch_id": d2},
            "created_at": "2026-11-23T10:01:00+00:00",
        },
    )
    # The audit runs now, so the drift check must be recent: the default seed date is over 30 days old.
    seed_verified_registry(
        store,
        drift_status="pass",
        drift_run_id="drift-clean-1",
        drift_timestamp=datetime.now(UTC).isoformat(),
    )

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(_declaration_toml(record_id), encoding="utf-8")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    pc = decl["cell_plan"][0]
    cid = compute_cell_id(
        pc["component_id"],
        pc["use_id"],
        pc["knob_setting"],
        pc["axis_value"],
        pc["data_tier"],
        pc["pairing"],
    )
    declare_parity_record(decl_path, parity_store=store_dir)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()

    env_sha = store.put_bytes(
        canonical_json(
            {
                "schema": "env_blob/1",
                "env_completeness": "complete",
                "git": {
                    "status": "captured",
                    "commit": {"status": "captured", "value": git_sha},
                    "dirty": {"status": "captured", "value": False},
                },
            }
        ).encode("utf-8")
    )
    run_id = f"run-{record_id}"
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash=git_sha,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=env_sha,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=run_id,
            timestamp=LEDGER_CLOCK + timedelta(minutes=10),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    ours_in_sha = put_input_bytes(store, b"ours-input-s206").sha256
    ref_in_sha = put_input_bytes(store, b"ref-input-s206").sha256
    arr = np.array([1.0, 2.0], dtype=np.float32)
    calls = keyed_both_sides(
        store_dir,
        run_id,
        package="aminx",
        ours_arrays={"scores": arr},
        ref_arrays={"scores": arr},
    )
    for rec in calls:
        rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id=run_id,
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr},
        input_sha256={"ours": [ours_in_sha], "reference": [ref_in_sha]},
        ref_env_blob_sha256=env_sha,
        witnesses={
            "reference_checkout": {
                "commit": DEFAULT_TEST_COMMITS["test"],
                "dirty": False,
                "status": "ok",
            }
        },
        compared_calls=calls,
    )
    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
    )
    register_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir)
    report_path, _rep = build_parity_report(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
    )
    return {
        "repo": repo,
        "git_sha": git_sha,
        "store_dir": store_dir,
        "store": store,
        "cat_dir": cat_dir,
        "decl_path": decl_path,
        "result_path": graded.result_path,
        "report_path": report_path,
        "record_id": record_id,
        "cell_id": cid,
        "run_id": run_id,
    }


# ---------------------------------------------------------------------------
# #4113: Missing explicit path refusal — zero writes, exit code 2
# ---------------------------------------------------------------------------


def test_4113_missing_explicit_paths_refuse_zero_writes(tmp_path: Path) -> None:
    fx = _seed_clean_record(tmp_path, "debt4113-v1")
    missing_rep = tmp_path / "missing.parity.report.json"
    missing_decl = tmp_path / "missing.parity.bth.toml"
    missing_res = tmp_path / "missing.parity.result.json"
    missing_store = tmp_path / "nonexistent_store"
    missing_cat = tmp_path / "nonexistent_catalog"

    audits_dir = fx["store_dir"] / "audits"
    assert not audits_dir.exists()
    runs_before = len(read_runs(fx["cat_dir"]))

    # 1. Missing --report-path MUST refuse (never skip T3 silently) with exit 2 and zero writes
    with pytest.raises(AuditUsageError):
        audit_parity_record(
            fx["record_id"],
            report_path=missing_rep,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
            track_run=True,
        )
    cli_rep = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            fx["record_id"],
            "--report-path",
            str(missing_rep),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
        ],
    )
    assert cli_rep.exit_code == 2
    mcp_rep = asyncio.run(
        mcp_parity_audit_tool(
            target=fx["record_id"],
            report_path=str(missing_rep),
            parity_store=str(fx["store_dir"]),
            catalog_dir=str(fx["cat_dir"]),
        )
    )
    assert mcp_rep["ok"] is False and mcp_rep["exit_code"] == 2

    # 2. Missing --decl-path, --result-path, --result-paths, --parity-store, --catalog-dir
    for bad_kwargs in (
        {"decl_path": missing_decl},
        {"result_path": missing_res},
        {"result_paths": [missing_res]},
        {"result_paths": [fx["result_path"], missing_res]},
        {"parity_store": missing_store},
        {"catalog_dir": missing_cat},
    ):
        with pytest.raises(AuditUsageError):
            audit_parity_record(
                fx["result_path"],
                **{
                    "parity_store": fx["store_dir"],
                    "catalog_dir": fx["cat_dir"],
                    **bad_kwargs,
                },
            )

    # CLI exit code 2 for missing --parity-store and --catalog-dir and --decl-path and --result-paths
    for cli_flags in (
        ["--decl-path", str(missing_decl)],
        ["--parity-store", str(missing_store)],
        ["--catalog-dir", str(missing_cat)],
        ["--result-paths", str(missing_res)],
    ):
        res_cli = cli_runner.invoke(
            cli_app,
            [
                "parity",
                "audit",
                fx["record_id"],
                *(
                    []
                    if "--parity-store" in cli_flags
                    else ["--parity-store", str(fx["store_dir"])]
                ),
                *([] if "--catalog-dir" in cli_flags else ["--catalog-dir", str(fx["cat_dir"])]),
                *cli_flags,
            ],
        )
        assert res_cli.exit_code == 2, (cli_flags, res_cli.output)

    # Zero store files emitted, nonexistent store/catalog NOT created, zero catalog runs recorded
    assert not audits_dir.exists()
    assert not missing_store.exists()
    assert not missing_cat.exists()
    assert len(read_runs(fx["cat_dir"])) == runs_before

    # 3. Whole-store audit (audit_parity_store) refuses missing --parity-store / --result-paths
    with pytest.raises(AuditUsageError):
        audit_parity_store(parity_store=missing_store)
    assert not missing_store.exists()
    with pytest.raises(AuditUsageError):
        audit_parity_store(parity_store=fx["store_dir"], result_paths=[missing_res])
    cli_store_miss = cli_runner.invoke(
        cli_app,
        ["parity", "audit", "--parity-store", str(missing_store)],
    )
    assert cli_store_miss.exit_code == 2

    # 4. Readiness, pins, and amend refuse missing explicit paths with AuditUsageError (exit 2)
    for bad_fn in (
        lambda: evaluate_readiness(
            fx["record_id"],
            bar="preprint",
            report_path=missing_rep,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: evaluate_readiness(
            fx["record_id"],
            bar="preprint",
            decl_path=missing_decl,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: evaluate_readiness(
            fx["record_id"],
            bar="preprint",
            result_path=missing_res,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: evaluate_readiness(
            fx["record_id"], bar="preprint", parity_store=missing_store, catalog_dir=fx["cat_dir"]
        ),
        lambda: evaluate_readiness(
            fx["record_id"], bar="preprint", parity_store=fx["store_dir"], catalog_dir=missing_cat
        ),
        lambda: assess_record_staleness(
            fx["record_id"],
            decl_path=missing_decl,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: assess_record_staleness(
            fx["record_id"],
            result_path=missing_res,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: assess_record_staleness(
            fx["record_id"], parity_store=missing_store, catalog_dir=fx["cat_dir"]
        ),
        lambda: assess_record_staleness(
            fx["record_id"], parity_store=fx["store_dir"], catalog_dir=missing_cat
        ),
        lambda: amend_parity_record(
            fx["decl_path"],
            reason="fix",
            result_path=missing_res,
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        ),
        lambda: amend_parity_record(
            fx["decl_path"], reason="fix", parity_store=missing_store, catalog_dir=fx["cat_dir"]
        ),
        lambda: amend_parity_record(
            fx["decl_path"], reason="fix", parity_store=fx["store_dir"], catalog_dir=missing_cat
        ),
    ):
        with pytest.raises(AuditUsageError):
            bad_fn()

    cli_ready = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "readiness",
            fx["record_id"],
            "--bar",
            "preprint",
            "--report-path",
            str(missing_rep),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
        ],
    )
    assert cli_ready.exit_code == 2


# ---------------------------------------------------------------------------
# #4119: Content-addressed audit history + anti-regression pointer
# ---------------------------------------------------------------------------


def test_4119_audit_history_pointer_anti_regression_and_legacy_compat(tmp_path: Path) -> None:
    fx = _seed_clean_record(tmp_path, "debt4119-v1")
    rid = fx["record_id"]
    store_dir = fx["store_dir"]
    cat_dir = fx["cat_dir"]

    assert EXCEPTION_TO_CODE["AuditRegressionError"] == BathosErrorCode.PARITY_AUDIT_REGRESSION
    assert RESOLUTION_HINTS[BathosErrorCode.PARITY_AUDIT_REGRESSION].strip()

    # 1. Full audit (including --report-path -> T0-T3) writes content-addressed file + pointer
    full_res = audit_parity_record(
        fx["result_path"],
        decl_path=fx["decl_path"],
        report_path=fx["report_path"],
        parity_store=store_dir,
        catalog_dir=cat_dir,
        track_run=True,
    )
    sha1 = full_res["audit_sha256"]
    hist1 = store_dir / "audits" / rid / f"{sha1}.json"
    ptr_file = store_dir / "audits" / f"{rid}.json"
    assert hist1.is_file()
    assert ptr_file.is_file()
    assert Path(full_res["audit_path"]) == hist1
    ptr_obj = json.loads(ptr_file.read_text(encoding="utf-8"))
    assert ptr_obj["schema_version"] == "parity_audit_pointer.v1"
    assert ptr_obj["audit_sha256"] == sha1
    assert ptr_obj["tiers_checked"] == ["T0", "T1", "T2", "T3"]
    assert ptr_obj["history_count"] == 1
    assert len(ptr_obj["history"]) == 1

    # Report builder reads the new pointer format cleanly
    _, rep_after = build_parity_report(
        fx["result_path"],
        decl_path=fx["decl_path"],
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "after_ptr.parity.report.json",
    )
    assert isinstance(rep_after["audit"], dict)
    assert rep_after["audit"]["audit_sha256"] == sha1
    assert rep_after["audit"]["ok"] is True

    # 2. Regression (omitting report_path / skipping T3 by moving result away from report) refuses!
    moved_res = tmp_path / "isolated" / "moved.parity.result.json"
    moved_res.parent.mkdir()
    moved_res.write_bytes(fx["result_path"].read_bytes())

    runs_before = len(read_runs(cat_dir))
    with pytest.raises(AuditRegressionError, match="T3"):
        audit_parity_record(
            moved_res,
            decl_path=fx["decl_path"],
            parity_store=store_dir,
            catalog_dir=cat_dir,
            track_run=True,
        )
    # Narrowing to --cell also refuses
    with pytest.raises(AuditRegressionError, match="cell_filter"):
        audit_parity_record(
            fx["result_path"],
            cell=fx["cell_id"],
            decl_path=fx["decl_path"],
            report_path=fx["report_path"],
            parity_store=store_dir,
            catalog_dir=cat_dir,
            track_run=True,
        )
    # Whitespace-only override reason is usage error (exit 2)
    with pytest.raises(AuditUsageError, match="non-empty"):
        audit_parity_record(
            moved_res,
            decl_path=fx["decl_path"],
            parity_store=store_dir,
            catalog_dir=cat_dir,
            force_regression_reason="   ",
            track_run=True,
        )
    # Pointer was NOT moved and NO catalog run was written
    assert json.loads(ptr_file.read_text(encoding="utf-8"))["audit_sha256"] == sha1
    assert len(list((store_dir / "audits" / rid).glob("*.json"))) == 1
    assert len(read_runs(cat_dir)) == runs_before

    # MCP / CLI regression refusal returns ok=False and PARITY_AUDIT_REGRESSION
    mcp_reg = parity_audit_tool(
        target=str(moved_res),
        decl_path=str(fx["decl_path"]),
        parity_store=str(store_dir),
        catalog_dir=str(cat_dir),
    )
    assert mcp_reg["ok"] is False
    assert mcp_reg["error_code"] == BathosErrorCode.PARITY_AUDIT_REGRESSION.value

    # 3. Explicit --force-regression-reason moves pointer and records history chain
    cli_forced = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(moved_res),
            "--decl-path",
            str(fx["decl_path"]),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            "--force-regression-reason",
            "Re-auditing result only while report is rebuilt",
            "--json",
        ],
    )
    assert cli_forced.exit_code == 0, cli_forced.output
    forced_data = json.loads(cli_forced.stdout)
    sha2 = forced_data["audit_sha256"]
    assert sha2 != sha1
    assert forced_data["previous_audit_sha256"] == sha1
    assert forced_data["history_count"] == 2
    assert (store_dir / "audits" / rid / f"{sha2}.json").is_file()
    ptr2 = json.loads(ptr_file.read_text(encoding="utf-8"))
    assert ptr2["audit_sha256"] == sha2
    assert ptr2["previous_audit_sha256"] == sha1
    assert [h["audit_sha256"] for h in ptr2["history"]] == [sha1, sha2]
    assert (
        ptr2["history"][1]["force_regression_reason"]
        == "Re-auditing result only while report is rebuilt"
    )

    # 4. Legacy audits/<record>.json backwards compatibility (read in report + upgrade history + regression check)
    legacy_fx = _seed_clean_record(tmp_path / "leg", "debt4119-leg-v1")
    leg_rid = legacy_fx["record_id"]
    leg_base = {
        "schema_version": "parity_audit_record.v1",
        "ok": True,
        "exit_code": 0,
        "store_root": str(legacy_fx["store_dir"]),
        "record_id": leg_rid,
        "declaration_sha256": hashlib.sha256(legacy_fx["decl_path"].read_bytes()).hexdigest(),
        "result_sha256": hashlib.sha256(legacy_fx["result_path"].read_bytes()).hexdigest(),
        "cell_filter": None,
        "breaks": [],
        "downgrades": [],
        "superseded_runs": [],
        "superseded_runs_count": 0,
        "absent_member_count": 1,  # legacy signal that T3 ran
        "audited_at": "2026-11-23T12:00:00+00:00",
    }
    leg_sha = hashlib.sha256((canonical_json(leg_base) + "\n").encode("utf-8")).hexdigest()
    leg_payload = dict(leg_base, audit_sha256=leg_sha)
    atomic_write_json(legacy_fx["store_dir"] / "audits" / f"{leg_rid}.json", leg_payload)

    # report.py still reads legacy audits/<record>.json
    _, leg_rep = build_parity_report(
        legacy_fx["result_path"],
        decl_path=legacy_fx["decl_path"],
        parity_store=legacy_fx["store_dir"],
        catalog_dir=legacy_fx["cat_dir"],
        output_path=tmp_path / "leg" / "leg.parity.report.json",
    )
    assert leg_rep["audit"]["audit_sha256"] == leg_sha

    # Upgrading from legacy with T3 skipped refuses regression
    leg_moved = tmp_path / "leg" / "iso" / "res.json"
    leg_moved.parent.mkdir()
    leg_moved.write_bytes(legacy_fx["result_path"].read_bytes())
    with pytest.raises(AuditRegressionError):
        audit_parity_record(
            leg_moved,
            decl_path=legacy_fx["decl_path"],
            parity_store=legacy_fx["store_dir"],
            catalog_dir=legacy_fx["cat_dir"],
            track_run=False,
        )

    # Upgrading from legacy with full T3 coverage preserves legacy entry in history
    upgraded = audit_parity_record(
        legacy_fx["result_path"],
        decl_path=legacy_fx["decl_path"],
        report_path=legacy_fx["report_path"],
        parity_store=legacy_fx["store_dir"],
        catalog_dir=legacy_fx["cat_dir"],
        track_run=False,
    )
    assert upgraded["previous_audit_sha256"] == leg_sha
    assert upgraded["history_count"] == 2
    ptr_leg = json.loads(
        (legacy_fx["store_dir"] / "audits" / f"{leg_rid}.json").read_text(encoding="utf-8")
    )
    assert ptr_leg["history"][0]["audit_sha256"] == leg_sha
    assert ptr_leg["history"][0]["legacy"] is True
    assert ptr_leg["history"][0]["audit_path"] == f"audits/{leg_rid}/{leg_sha}.json"
    assert (legacy_fx["store_dir"] / "audits" / leg_rid / f"{leg_sha}.json").is_file()
    assert ParityStore(legacy_fx["store_dir"]).has(leg_sha)


# ---------------------------------------------------------------------------
# #4122: Declaration-declared parity_store enforcement in bth run
# ---------------------------------------------------------------------------


def test_4122_declaration_parity_store_schema_and_runner_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. schema.validate_declaration allows [parity].parity_store and top-level parity_store
    decl_sec = tomllib.loads(
        _declaration_toml("d4122-sec-v1", extra_parity='parity_store = "../store_a"')
    )
    assert validate_declaration(decl_sec) == []
    decl_top = tomllib.loads(
        _declaration_toml("d4122-top-v1", extra_top='parity_store = "../store_a"')
    )
    assert validate_declaration(decl_top) == []
    decl_bad = tomllib.loads(_declaration_toml("d4122-bad-v1", extra_parity='parity_store = ""'))
    assert any(i.path == "parity.parity_store" for i in validate_declaration(decl_bad))
    decl_conflict = tomllib.loads(
        _declaration_toml(
            "d4122-conf-v1", extra_top='parity_store = "s1"', extra_parity='parity_store = "s2"'
        )
    )
    assert any(i.code == "G01_CONFLICT" for i in validate_declaration(decl_conflict))

    # 2. bth run sets BTH_PARITY_STORE from declaration when unset and runs cleanly
    work = tmp_path / "work"
    work.mkdir()
    # Its own git root, no commit or remote (#4272); the stores below stay outside it.
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    declared_store = tmp_path / "declared_store"
    declared_store.mkdir()
    other_store = tmp_path / "other_store"
    other_store.mkdir()

    decl_file = work / "rec.parity.bth.toml"
    decl_file.write_text(
        _declaration_toml("d4122-run-v1", extra_parity=f'parity_store = "{declared_store}"'),
        encoding="utf-8",
    )
    script = work / "evidence_script.py"
    marker = work / "spawned.txt"
    script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(os.environ.get('BTH_PARITY_STORE', ''), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (work / "evidence_script.bth.toml").write_text(
        '[experiment]\nhypothesis = "enforced store"\n'
        '[parity]\nrecord = "d4122-run-v1"\ndeclaration = "rec.parity.bth.toml"\n',
        encoding="utf-8",
    )

    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_xdg"))

    rc_ok = run_script(
        argv=[sys.executable, str(script)],
        project_slug="demo",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=work,
    )
    assert rc_ok == 0
    assert marker.read_text(encoding="utf-8") == str(declared_store.resolve())

    # 3. Mismatched BTH_PARITY_STORE refuses fail-closed BEFORE spawning script
    marker.unlink()
    monkeypatch.setenv("BTH_PARITY_STORE", str(other_store))
    adv_mm: list[dict[str, Any]] = []
    tok = run_advisories_var.set(adv_mm)
    try:
        rc_mm = run_script(
            argv=[sys.executable, str(script)],
            project_slug="demo",
            catalog_dir=cat_dir,
            output_paths=[],
            tags=[],
            cwd=work,
        )
    finally:
        run_advisories_var.reset(tok)
    assert rc_mm == 1
    assert not marker.exists()
    err_out = capsys.readouterr().err
    assert "parity_store_mismatch" in err_out or "Parity store mismatch" in err_out
    assert any(a["code"] == BathosErrorCode.PARITY_STORE_ERROR.value for a in adv_mm)

    # 4. Disabled BTH_PARITY_STORE="" also refuses fail-closed
    monkeypatch.setenv("BTH_PARITY_STORE", "")
    rc_dis = run_script(
        argv=[sys.executable, str(script)],
        project_slug="demo",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=work,
    )
    assert rc_dis == 1
    assert not marker.exists()

    # 5. Conflicting pyproject.toml store refuses fail-closed when BTH_PARITY_STORE is unset
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    (work / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{other_store}"\n',
        encoding="utf-8",
    )
    rc_pyp = run_script(
        argv=[sys.executable, str(script)],
        project_slug="demo",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=work,
    )
    assert rc_pyp == 1
    assert not marker.exists()
    (work / "pyproject.toml").unlink()

    # 6. Post-run mismatch (child ignores BTH_PARITY_STORE and writes to other_store) fails closed
    bad_child = work / "bad_child.py"
    bad_child.write_text(
        "import os\n"
        "import numpy as np\n"
        "from bathos.parity.compared_call import compared_call\n"
        "from bathos.parity.evidence import write_cell_evidence\n"
        f"store_dir = {str(other_store)!r}\n"
        "rid = os.environ['BTH_CHILD_RUN_ID']\n"
        "arr = np.array([1.0], dtype=np.float32)\n"
        "calls = []\n"
        "for side in ('ours', 'reference'):\n"
        "    with compared_call(side=side, frameworks=['none']) as cc:\n"
        "        cc.call(lambda x: x, arr)\n"
        "    calls.extend(cc.records)\n"
        "write_cell_evidence(\n"
        "    store=store_dir,\n"
        "    record_id='d4122-run-v1',\n"
        "    cell_id='cell-1',\n"
        "    run_id=rid,\n"
        "    ours_arrays={'scores': arr},\n"
        "    reference_arrays={'scores': arr},\n"
        "    input_sha256={'ours': ['a' * 64], 'reference': ['b' * 64]},\n"
        "    compared_calls=calls,\n"
        ")\n",
        encoding="utf-8",
    )
    (work / "bad_child.bth.toml").write_text(
        '[experiment]\nhypothesis = "child writes wrong store"\n'
        '[parity]\nrecord = "d4122-run-v1"\ndeclaration = "rec.parity.bth.toml"\n',
        encoding="utf-8",
    )
    rc_post = run_script(
        argv=[sys.executable, str(bad_child)],
        project_slug="demo",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=work,
    )
    assert rc_post == 1


# ---------------------------------------------------------------------------
# #4123: Run-time G25 digest/shape check in write_cell_evidence
# ---------------------------------------------------------------------------


def test_4123_runtime_g25_shape_and_digest_check_in_write_cell_evidence(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    arr_2x3 = np.arange(6, dtype=np.float32).reshape(2, 3)
    arr_3x2 = np.arange(6, dtype=np.float32).reshape(3, 2)
    arr_diff = arr_2x3 + np.float32(1.0)

    # 1. Matching single array records output_shape and succeeds
    calls_ok = matching_both_sides({"scores": arr_2x3}, {"scores": arr_2x3})
    assert calls_ok[0]["output_shape"] == [2, 3]
    _sha, m_ok = write_cell_evidence(
        store=store_dir,
        record_id="g25-rt-v1",
        cell_id="c1",
        run_id="r1",
        ours_arrays={"scores": arr_2x3},
        reference_arrays={"scores": arr_2x3},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=calls_ok,
    )
    assert m_ok["ours_arrays"]["scores"]["shape"] == [2, 3]

    # 2. Shape mismatch (2x3 called, 3x2 stored) refuses at run time naming shape mismatch, zero writes
    store_shape = tmp_path / "store_shape"
    with pytest.raises(CellEvidenceError, match="shape mismatch"):
        write_cell_evidence(
            store=store_shape,
            record_id="g25-rt-v1",
            cell_id="c1",
            run_id="r1",
            ours_arrays={"scores": arr_3x2},
            reference_arrays={"scores": arr_2x3},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=calls_ok,
        )
    assert not (store_shape / "evidence").exists()

    # 3. Digest mismatch (same shape, different values) refuses at run time naming digest mismatch, zero writes
    store_dig = tmp_path / "store_dig"
    with pytest.raises(CellEvidenceError, match="digest mismatch"):
        write_cell_evidence(
            store=store_dig,
            record_id="g25-rt-v1",
            cell_id="c1",
            run_id="r1",
            ours_arrays={"scores": arr_diff},
            reference_arrays={"scores": arr_2x3},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=calls_ok,
        )
    assert not (store_dig / "evidence").exists()

    # 4. Multi-array dict shape/key mismatch refuses at run time
    with compared_call(side="ours", frameworks=["none"]) as cc_m:
        cc_m.call(lambda d: d, {"a": arr_2x3, "b": arr_3x2})
    assert cc_m.records[0]["output_shape"] == {"a": [2, 3], "b": [3, 2]}
    with pytest.raises(CellEvidenceError, match="shape mismatch"):
        write_cell_evidence(
            store=tmp_path / "store_multi",
            record_id="g25-rt-v1",
            cell_id="c1",
            run_id="r1",
            ours_arrays={"a": arr_2x3, "wrong_key": arr_3x2},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=cc_m.records,
        )

    # 5. per_input digest/shape mismatch refuses at run time, zero writes
    inp_1 = "1" * 64
    calls_pi = matching_both_sides({"scores": arr_2x3}, {"scores": arr_2x3})
    for r in calls_pi:
        r["input_sha256"] = inp_1
    store_pi = tmp_path / "store_pi"
    with pytest.raises(CellEvidenceError, match="shape mismatch"):
        write_cell_evidence(
            store=store_pi,
            record_id="g25-rt-v1",
            cell_id="c1",
            run_id="r1",
            per_input={
                inp_1: {
                    "ours": {"status": "accepted", "arrays": {"scores": arr_3x2}},
                    "reference": {"status": "accepted", "arrays": {"scores": arr_2x3}},
                }
            },
            input_sha256={"ours": [inp_1], "reference": [inp_1]},
            compared_calls=calls_pi,
        )
    assert not (store_pi / "evidence").exists()

    # 6. StringArray + RawArray matching succeeds cleanly
    sa = StringArray.from_sequence(["CA", "CB"])
    ra = RawArray.from_sequence([1.0, 2.0], dtype="<f4")
    with compared_call(side="ours", frameworks=["none"]) as cc_sr:
        cc_sr.call(lambda d: d, {"names": sa, "vals": ra})
    _sha_sr, m_sr = write_cell_evidence(
        store=store_dir,
        record_id="g25-sr-v1",
        cell_id="c1",
        run_id="r1",
        ours_arrays={"names": sa, "vals": ra},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=cc_sr.records,
    )
    assert m_sr["ours_arrays"]["names"]["shape"] == [2]


def test_s206_round2_audit_blockers_and_hardening_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = _seed_clean_record(tmp_path / "r2", "round2-4113-v1")
    audits_dir = fx["store_dir"] / "audits"

    # 1. Blocker 1: parity_readiness_tool works with catalog_dir="" when default catalog is absent
    # and returns exit_code=2 on AuditUsageError (also verified for parity_stale_tool)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_path / "nonexistent_default_cat"))
    res_ready_default = parity_readiness_tool(
        record=fx["record_id"],
        bar="preprint",
        parity_store=str(fx["store_dir"]),
        decl_path=str(fx["decl_path"]),
        result_path=str(fx["result_path"]),
        report_path=str(fx["report_path"]),
        project_root=str(fx["repo"]),
    )
    assert res_ready_default.get("error_code") != BathosErrorCode.INVALID_PARAM.value

    res_ready_missing = parity_readiness_tool(
        record=fx["record_id"],
        bar="preprint",
        parity_store=str(fx["store_dir"]),
        catalog_dir=str(tmp_path / "missing_explicit_cat"),
        project_root=str(fx["repo"]),
    )
    assert res_ready_missing["ok"] is False
    assert res_ready_missing["exit_code"] == 2

    res_stale_missing = parity_stale_tool(
        record=fx["record_id"],
        parity_store=str(fx["store_dir"]),
        catalog_dir=str(tmp_path / "missing_explicit_cat"),
        project_root=str(fx["repo"]),
    )
    assert res_stale_missing["ok"] is False
    assert res_stale_missing["exit_code"] == 2

    # 2. Blocker 2: empty result_paths=[] and whitespace explicit paths refuse with zero writes
    with pytest.raises(AuditUsageError, match="--result-paths"):
        audit_parity_record(
            fx["record_id"],
            result_paths=[],
            decl_path=fx["decl_path"],
            report_path=fx["report_path"],
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        )
    with pytest.raises(AuditUsageError, match="--result-paths"):
        audit_parity_store(fx["store_dir"], result_paths=[])

    mcp_empty_rp = parity_audit_tool(
        target=fx["record_id"],
        result_paths=[],
        decl_path=str(fx["decl_path"]),
        report_path=str(fx["report_path"]),
        parity_store=str(fx["store_dir"]),
        catalog_dir=str(fx["cat_dir"]),
        project_root=str(fx["repo"]),
    )
    assert mcp_empty_rp["ok"] is False
    assert mcp_empty_rp["exit_code"] == 2

    for bad_kw in (
        {"report_path": "   "},
        {"decl_path": "   "},
        {"result_path": "   "},
        {"parity_store": "   "},
        {"catalog_dir": "   "},
    ):
        with pytest.raises(AuditUsageError):
            audit_parity_record(
                fx["record_id"],
                **({"parity_store": fx["store_dir"], "catalog_dir": fx["cat_dir"]} | bad_kw),
            )
    assert not audits_dir.exists()

    # Dangling relative symlink target without slash/extension refuses as missing file
    dangling = tmp_path / "dangling_target"
    dangling.symlink_to(tmp_path / "does_not_exist_target.json")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AuditUsageError, match="not found"):
        audit_parity_record(
            "dangling_target",
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
        )
    assert not audits_dir.exists()

    # 3. Hardening: --force-regression-reason "" / MCP "" refuses consistently
    cli_empty_reason = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            fx["record_id"],
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
            "--decl-path",
            str(fx["decl_path"]),
            "--result-paths",
            str(fx["result_path"]),
            "--report-path",
            str(fx["report_path"]),
            "--force-regression-reason",
            "",
        ],
    )
    assert cli_empty_reason.exit_code == 2
    mcp_empty_reason = parity_audit_tool(
        target=fx["record_id"],
        parity_store=str(fx["store_dir"]),
        catalog_dir=str(fx["cat_dir"]),
        decl_path=str(fx["decl_path"]),
        report_path=str(fx["report_path"]),
        force_regression_reason="",
        project_root=str(fx["repo"]),
    )
    assert mcp_empty_reason["ok"] is False
    assert mcp_empty_reason["exit_code"] == 2
    assert not audits_dir.exists()

    # 4. Hardening: runner.py scans all --parity-store argv flags (last/any mismatch refuses)
    work = tmp_path / "multi_flag"
    work.mkdir()
    declared_store = tmp_path / "decl_store"
    declared_store.mkdir()
    other_store = tmp_path / "other_store"
    other_store.mkdir()
    decl_f = work / "rec.parity.bth.toml"
    decl_f.write_text(
        _declaration_toml("d4122-multi-v1", extra_parity=f'parity_store = "{declared_store}"'),
        encoding="utf-8",
    )
    script = work / "run_multi.py"
    marker = work / "multi_ran.txt"
    script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (work / "run_multi.bth.toml").write_text(
        '[experiment]\nhypothesis = "multi arg"\n'
        '[parity]\nrecord = "d4122-multi-v1"\ndeclaration = "rec.parity.bth.toml"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_xdg_r2"))
    rc_multi = run_script(
        argv=[
            sys.executable,
            str(script),
            "--parity-store",
            str(declared_store),
            "--parity-store",
            str(other_store),
        ],
        project_slug="demo",
        catalog_dir=fx["cat_dir"],
        output_paths=[],
        tags=[],
        cwd=work,
    )
    assert rc_multi == 1
    assert not marker.exists()

    # 5. Hardening: write_cell_evidence(..., compared_calls=[]) leaves zero CAS blobs or manifests
    ev_store = tmp_path / "ev_empty_cc"
    with pytest.raises(CellEvidenceError, match="compared_calls"):
        write_cell_evidence(
            store=ev_store,
            record_id="g25-empty-cc-v1",
            cell_id="c1",
            run_id="r1",
            ours_arrays={"scores": np.array([1.0], dtype=np.float32)},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=[],
        )
    assert not (ev_store / "objects").exists()
    assert not (ev_store / "evidence").exists()
