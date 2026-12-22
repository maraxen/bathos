"""Tests for Debt #4106: parity audit / T3 bundle supersession & runner store-mismatch warning."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos import runner as runner_mod
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.compact import compact
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.record_audit import audit_parity_record, record_dispatch_actor
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0, canonical_json, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.runner import run_advisories_var, run_script
from bathos.schema import Run
from bathos.supersession import add_supersession_edge
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_env_seed import keyed_both_sides, without_declared_frameworks
from tests._parity_registry_seed import (
    DEFAULT_TEST_COMMITS,
    DEFAULT_TEST_REGISTRY_ID,
    seed_default_test_registry,
)

cli_runner = CyclopticRunner()

_REG_ID = DEFAULT_TEST_REGISTRY_ID
_DISPATCH_1 = "dsp_1111222233334444"
_DISPATCH_2 = "dsp_5555666677778888"


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@bathos.local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# debt 4106 test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _declaration_toml(
    record_id: str,
    *,
    badge_min_tier: str = "toy",
    two_cells: bool = False,
    second_cell_tier: str = "toy",
    include_assumption: bool = False,
) -> str:
    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    extra_cell = ""
    if two_cells:
        extra_cell = f"""
[[cell_plan]]
use_id = "use-tol"
component_id = "model"
knob_setting = {{ k = 2 }}
axis_value = {{ target = "2ptl" }}
data_tier = "{second_cell_tier}"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "tol-default"
"""
    assumption_sec = ""
    if include_assumption:
        assumption_sec = """
[[assumption]]
id = "asm-1"
text = "Input scaling is preserved across tiers."
load_bearing = true
status = "probed"
evidence = "Verified in fixture probe"
"""
    return without_declared_frameworks(f"""\
[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "confirmatory"
strictness = "inconclusive_blocks"
badge_min_tier = "{badge_min_tier}"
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
{extra_cell}{assumption_sec}
[environment]
pool_critical = [{pool_str}]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
""")


def _seed_store_boilerplate(store_dir: Path) -> None:
    record_dispatch_actor(store_dir, _DISPATCH_1, agent_name="metric-author")
    record_dispatch_actor(store_dir, _DISPATCH_2, agent_name="tol-author")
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


def _store_env_blob(store: ParityStore, git_sha: str, *, tag: str = "clean") -> str:
    return store.put_bytes(
        canonical_json(
            {
                "schema": "env_blob/1",
                "tag": tag,
                "env_completeness": "complete",
                "git": {
                    "status": "captured",
                    "commit": {"status": "captured", "value": git_sha},
                    "dirty": {"status": "captured", "value": False},
                },
            }
        ).encode("utf-8")
    )


def _setup_repo_and_decl(
    base: Path,
    record_id: str,
    *,
    badge_min_tier: str = "toy",
    two_cells: bool = False,
    second_cell_tier: str = "toy",
    include_assumption: bool = False,
) -> dict[str, Any]:
    repo = base / "repo"
    repo.mkdir(parents=True)
    git_sha = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = base / "store"
    cat_dir = base / "catalog"
    init_catalog(cat_dir)
    store = ParityStore(store_dir)
    _seed_store_boilerplate(store_dir)

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(
        _declaration_toml(
            record_id,
            badge_min_tier=badge_min_tier,
            two_cells=two_cells,
            second_cell_tier=second_cell_tier,
            include_assumption=include_assumption,
        ),
        encoding="utf-8",
    )
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cell_ids = [
        compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        for pc in decl["cell_plan"]
    ]
    declare_parity_record(decl_path, parity_store=store_dir)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    ours_in_sha = put_input_bytes(store, b"ours-input-4106").sha256
    ref_in_sha = put_input_bytes(store, b"ref-input-4106").sha256
    return {
        "repo": repo,
        "git_sha": git_sha,
        "store_dir": store_dir,
        "store": store,
        "cat_dir": cat_dir,
        "decl_path": decl_path,
        "decl_sha": decl_sha,
        "record_id": record_id,
        "cell_ids": cell_ids,
        "ours_in_sha": ours_in_sha,
        "ref_in_sha": ref_in_sha,
    }


def _write_run_and_evidence(
    fx: dict[str, Any],
    *,
    run_id: str,
    cell_ids: list[str],
    timestamp: datetime,
    env_sha: str | None,
    ref_env_sha: str | None,
    decl_blob_sha: str | None,
    status: str = "completed",
    outcome: str = "pass",
) -> None:
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash=fx["git_sha"],
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=env_sha,
            declaration_blob_sha256=decl_blob_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=run_id,
            timestamp=timestamp,
            exit_code=0 if status == "completed" else 1,
            status=status,
            outcome=outcome,
        ),
        fx["cat_dir"],
    )
    scores_arr = np.array([1.0, 2.0], dtype=np.float32)
    calls = keyed_both_sides(
        fx["store_dir"],
        run_id,
        package="aminx",
        ours_arrays={"scores": scores_arr},
        ref_arrays={"scores": scores_arr},
    )
    for rec in calls:
        rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    for cid in cell_ids:
        write_cell_evidence(
            store=fx["store_dir"],
            record_id=fx["record_id"],
            cell_id=cid,
            run_id=run_id,
            ours_arrays={"scores": scores_arr},
            reference_arrays={"scores": scores_arr},
            input_sha256={"ours": [fx["ours_in_sha"]], "reference": [fx["ref_in_sha"]]},
            ref_env_blob_sha256=ref_env_sha,
            witnesses={"reference_checkout": {"commit": DEFAULT_TEST_COMMITS["test"], "dirty": False, "status": "ok"}},
            compared_calls=calls,
        )


# ---------------------------------------------------------------------------
# (a) Superseded run with pre-declaration timestamp + missing env blob
# ---------------------------------------------------------------------------


def test_superseded_run_pre_decl_and_missing_env_passes_audit_and_excluded_from_t3(
    tmp_path: Path,
) -> None:
    fx = _setup_repo_and_decl(tmp_path, "debt4106-sup-clean-v1")
    cid = fx["cell_ids"][0]
    store = fx["store"]

    missing_env_sha = "a" * 64
    missing_ref_env_sha = "b" * 64
    valid_env_sha = _store_env_blob(store, fx["git_sha"], tag="valid-rerun")

    r_old = "run-old-superseded"
    r_new = "run-new-clean"

    # Superseded run has: pre-declaration timestamp, non-terminal status, mismatched decl sha, missing env blobs
    _write_run_and_evidence(
        fx,
        run_id=r_old,
        cell_ids=[cid],
        timestamp=LEDGER_CLOCK - timedelta(hours=2),
        env_sha=missing_env_sha,
        ref_env_sha=missing_ref_env_sha,
        decl_blob_sha=None,
        status="running",
        outcome="unknown",
    )
    _write_run_and_evidence(
        fx,
        run_id=r_new,
        cell_ids=[cid],
        timestamp=LEDGER_CLOCK + timedelta(minutes=15),
        env_sha=valid_env_sha,
        ref_env_sha=valid_env_sha,
        decl_blob_sha=fx["decl_sha"],
        status="completed",
        outcome="pass",
    )
    compact(fx["cat_dir"])
    add_supersession_edge(
        "run",
        r_old,
        "run",
        r_new,
        "pre-declaration failed run replaced by clean post-declaration rerun",
        catalog_dir=fx["cat_dir"],
    )

    graded = grade_parity_record(
        fx["decl_path"],
        parity_store=fx["store_dir"],
        catalog_dir=fx["cat_dir"],
        track_run=False,
    )
    register_parity_record(fx["decl_path"], parity_store=fx["store_dir"], catalog_dir=fx["cat_dir"])
    report_path, _rep = build_parity_report(
        graded.result_path,
        decl_path=fx["decl_path"],
        parity_store=fx["store_dir"],
        catalog_dir=fx["cat_dir"],
    )

    t3_path = fx["store_dir"] / "bundles" / f"{fx['record_id']}.parity.bundle.json"
    t3_manifest = json.loads(t3_path.read_text(encoding="utf-8"))
    env_blob_shas_in_t3 = {e.get("sha256") for e in t3_manifest["env_blobs"] if "sha256" in e}
    assert env_blob_shas_in_t3 == {valid_env_sha}
    assert missing_env_sha not in env_blob_shas_in_t3
    assert missing_ref_env_sha not in env_blob_shas_in_t3
    assert all(e["status"] == "present" for e in t3_manifest["env_blobs"])

    cli_res = cli_runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(graded.result_path),
            "--report-path",
            str(report_path),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    data = json.loads(cli_res.stdout)
    assert data["ok"] is True
    assert data["breaks"] == []
    assert data["downgrades"] == []
    assert data["absent_member_count"] == 0
    assert data["superseded_runs_count"] == 1
    assert len(data["superseded_runs"]) == 1
    assert data["superseded_runs"][0]["run_id"] == r_old
    assert r_new in data["superseded_runs"][0]["superseded_by"]


# ---------------------------------------------------------------------------
# (b) Non-superseded / forged-supersession runs still fail closed
# ---------------------------------------------------------------------------


def test_non_superseded_and_unqualified_supersession_still_fail_closed(tmp_path: Path) -> None:
    # 1. Non-superseded run with ORDER_VIOLATION (pre-declaration timestamp) -> fails closed
    fx1 = _setup_repo_and_decl(tmp_path / "order_viol", "debt4106-order-v1")
    cid1 = fx1["cell_ids"][0]
    env_sha1 = _store_env_blob(fx1["store"], fx1["git_sha"])
    _write_run_and_evidence(
        fx1,
        run_id="run-pre-decl-active",
        cell_ids=[cid1],
        timestamp=LEDGER_CLOCK - timedelta(minutes=30),
        env_sha=env_sha1,
        ref_env_sha=env_sha1,
        decl_blob_sha=fx1["decl_sha"],
    )
    graded1 = grade_parity_record(
        fx1["decl_path"], parity_store=fx1["store_dir"], catalog_dir=fx1["cat_dir"], track_run=False
    )
    res1 = audit_parity_record(
        graded1.result_path, parity_store=fx1["store_dir"], catalog_dir=fx1["cat_dir"], track_run=False
    )
    assert res1["ok"] is False
    assert any(b["code"] == "ORDER_VIOLATION" for b in res1["breaks"])

    # 2. Non-superseded run with ENV_BLOB_MISSING -> fails closed
    fx2 = _setup_repo_and_decl(tmp_path / "env_miss", "debt4106-envmiss-v1")
    cid2 = fx2["cell_ids"][0]
    env_sha2 = _store_env_blob(fx2["store"], fx2["git_sha"])
    _write_run_and_evidence(
        fx2,
        run_id="run-env-missing-active",
        cell_ids=[cid2],
        timestamp=LEDGER_CLOCK + timedelta(minutes=10),
        env_sha=env_sha2,
        ref_env_sha=env_sha2,
        decl_blob_sha=fx2["decl_sha"],
    )
    graded2 = grade_parity_record(
        fx2["decl_path"], parity_store=fx2["store_dir"], catalog_dir=fx2["cat_dir"], track_run=False
    )
    fx2["store"].blob_path(env_sha2).unlink()
    res2 = audit_parity_record(
        graded2.result_path, parity_store=fx2["store_dir"], catalog_dir=fx2["cat_dir"], track_run=False
    )
    assert res2["ok"] is False
    assert any(b["code"] == "ENV_BLOB_MISSING" for b in res2["breaks"])

    # 3. Negative control: result.json claims supersession, but catalog edge has empty reason (unqualified) -> fails closed
    fx3 = _setup_repo_and_decl(tmp_path / "unqual", "debt4106-unqual-v1")
    cid3 = fx3["cell_ids"][0]
    valid_sha3 = _store_env_blob(fx3["store"], fx3["git_sha"])
    missing_sha3 = "c" * 64
    _write_run_and_evidence(
        fx3,
        run_id="run-unqual-old",
        cell_ids=[cid3],
        timestamp=LEDGER_CLOCK - timedelta(minutes=20),
        env_sha=missing_sha3,
        ref_env_sha=missing_sha3,
        decl_blob_sha=fx3["decl_sha"],
    )
    _write_run_and_evidence(
        fx3,
        run_id="run-unqual-new",
        cell_ids=[cid3],
        timestamp=LEDGER_CLOCK + timedelta(minutes=10),
        env_sha=valid_sha3,
        ref_env_sha=valid_sha3,
        decl_blob_sha=fx3["decl_sha"],
    )
    compact(fx3["cat_dir"])
    # Empty reason is non-qualifying under _qualifying_superseded_runs_for_cell
    add_supersession_edge("run", "run-unqual-old", "run", "run-unqual-new", "   ", catalog_dir=fx3["cat_dir"])
    graded3 = grade_parity_record(
        fx3["decl_path"], parity_store=fx3["store_dir"], catalog_dir=fx3["cat_dir"], track_run=False
    )
    # Even if someone tampers result.json to claim run-unqual-old was superseded & not counted:
    res_obj3 = json.loads(graded3.result_path.read_text(encoding="utf-8"))
    res_obj3["superseded_run_ids"] = ["run-unqual-old"]
    res_obj3["cells"][0]["superseded_run_ids"] = ["run-unqual-old"]
    for er in res_obj3["evidence_runs"]:
        if er["run_id"] == "run-unqual-old":
            er["validity_state"] = "superseded"
            er["cited_by_counted_cell"] = False
    graded3.result_path.write_text(json.dumps(res_obj3, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    res3 = audit_parity_record(
        graded3.result_path, parity_store=fx3["store_dir"], catalog_dir=fx3["cat_dir"], track_run=False
    )
    assert res3["ok"] is False
    codes3 = {b["code"] for b in res3["breaks"]}
    assert "ORDER_VIOLATION" in codes3
    assert "ENV_BLOB_MISSING" in codes3
    assert res3["superseded_runs_count"] == 0

    # 4. Non-superseded run in uncounted toy cell (badge_min_tier="production_shape") -> still fails closed
    fx4 = _setup_repo_and_decl(
        tmp_path / "toy_uncounted",
        "debt4106-toy-v1",
        badge_min_tier="production_shape",
        two_cells=True,
        second_cell_tier="production_shape",
        include_assumption=True,
    )
    cid4 = fx4["cell_ids"][0]
    env_sha4 = _store_env_blob(fx4["store"], fx4["git_sha"])
    _write_run_and_evidence(
        fx4,
        run_id="run-toy-broken",
        cell_ids=[cid4],
        timestamp=LEDGER_CLOCK - timedelta(minutes=10),
        env_sha=env_sha4,
        ref_env_sha=env_sha4,
        decl_blob_sha=fx4["decl_sha"],
    )
    graded4 = grade_parity_record(
        fx4["decl_path"], parity_store=fx4["store_dir"], catalog_dir=fx4["cat_dir"], track_run=False
    )
    res4 = audit_parity_record(
        graded4.result_path, parity_store=fx4["store_dir"], catalog_dir=fx4["cat_dir"], track_run=False
    )
    assert res4["ok"] is False
    assert any(b["code"] == "ORDER_VIOLATION" for b in res4["breaks"])


# ---------------------------------------------------------------------------
# (c) Superseded in cell 0, still cited in counted cell 1 -> fails closed if broken
# ---------------------------------------------------------------------------


def test_run_superseded_in_one_cell_but_cited_in_counted_cell_fails_closed(tmp_path: Path) -> None:
    fx = _setup_repo_and_decl(
        tmp_path,
        "debt4106-partial-v1",
        badge_min_tier="toy",
        two_cells=True,
        second_cell_tier="production_shape",
        include_assumption=True,
    )
    cid0, cid1 = fx["cell_ids"]
    store = fx["store"]
    shared_env_sha = _store_env_blob(store, fx["git_sha"], tag="shared-run")
    clean_env_sha = _store_env_blob(store, fx["git_sha"], tag="cell0-rerun")

    r_shared = "run-shared-partial"
    r_c0_new = "run-c0-replacement"

    _write_run_and_evidence(
        fx,
        run_id=r_shared,
        cell_ids=[cid0, cid1],
        timestamp=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=shared_env_sha,
        ref_env_sha=shared_env_sha,
        decl_blob_sha=fx["decl_sha"],
    )
    _write_run_and_evidence(
        fx,
        run_id=r_c0_new,
        cell_ids=[cid0],
        timestamp=LEDGER_CLOCK + timedelta(minutes=15),
        env_sha=clean_env_sha,
        ref_env_sha=clean_env_sha,
        decl_blob_sha=fx["decl_sha"],
    )
    compact(fx["cat_dir"])
    add_supersession_edge(
        "run",
        r_shared,
        "run",
        r_c0_new,
        "superseded in cell 0 only; cell 1 still uses r_shared",
        catalog_dir=fx["cat_dir"],
    )

    graded = grade_parity_record(
        fx["decl_path"], parity_store=fx["store_dir"], catalog_dir=fx["cat_dir"], track_run=False
    )
    ev_by_id = {er["run_id"]: er for er in graded.result["evidence_runs"]}
    assert ev_by_id[r_shared]["cited_by_counted_cell"] is True
    assert ev_by_id[r_shared]["validity_state"] == "current"

    # Build report while intact: T3 bundle must KEEP shared_env_sha because cell 1 still cites r_shared
    report_path, _rep = build_parity_report(
        graded.result_path, decl_path=fx["decl_path"], parity_store=fx["store_dir"], catalog_dir=fx["cat_dir"]
    )
    t3_manifest = json.loads(
        (fx["store_dir"] / "bundles" / f"{fx['record_id']}.parity.bundle.json").read_text(encoding="utf-8")
    )
    env_shas_t3 = {e.get("sha256") for e in t3_manifest["env_blobs"] if "sha256" in e}
    assert env_shas_t3 == {shared_env_sha, clean_env_sha}

    # Clean audit succeeds
    clean_audit = audit_parity_record(
        graded.result_path,
        report_path=report_path,
        parity_store=fx["store_dir"],
        catalog_dir=fx["cat_dir"],
        track_run=False,
    )
    assert clean_audit["ok"] is True
    assert clean_audit["superseded_runs_count"] == 0

    # Delete r_shared's env blob -> MUST fail closed with ENV_BLOB_MISSING (and T3 broken)
    store.blob_path(shared_env_sha).unlink()
    broken_audit = audit_parity_record(
        graded.result_path,
        report_path=report_path,
        parity_store=fx["store_dir"],
        catalog_dir=fx["cat_dir"],
        track_run=False,
    )
    assert broken_audit["ok"] is False
    assert any(b["code"] == "ENV_BLOB_MISSING" and b.get("sha256") == shared_env_sha for b in broken_audit["breaks"])


# ---------------------------------------------------------------------------
# (d) bth run store-mismatch warning fires cleanly
# ---------------------------------------------------------------------------


def test_bth_run_store_mismatch_warning_fires_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Each script directory is its own git root with no commit or remote (#4272). The parity stores
    # live under tmp_path/ext, outside those roots, because the store refuses a path inside a .git root.
    ext = tmp_path / "ext"
    ext.mkdir()
    # 1. BTH_PARITY_STORE unset (cwd resolves to no store) while script writes cell evidence to another store
    sub1 = tmp_path / "unset_vs_evidence"
    sub1.mkdir()
    subprocess.run(["git", "init", "-q", str(sub1)], check=True)
    cat1 = sub1 / "catalog"
    init_catalog(cat1)
    other_store = ext / "other_parity_store"
    other_store.mkdir()

    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sub1 / "empty_xdg"))

    script1 = sub1 / "write_ev.py"
    script1.write_text(
        "import os\n"
        "import numpy as np\n"
        "from bathos.parity.compared_call import compared_call\n"
        "from bathos.parity.evidence import write_cell_evidence\n"
        f"store_dir = {str(other_store)!r}\n"
        "rid = os.environ['BTH_CHILD_RUN_ID']\n"
        "calls = []\n"
        "for side in ('ours', 'reference'):\n"
        "    with compared_call(side=side, frameworks=['none']) as cc:\n"
        "        cc.call(lambda x: x, np.array([1.0], dtype=np.float32))\n"
        "    calls.extend(cc.records)\n"
        "write_cell_evidence(\n"
        "    store=store_dir,\n"
        "    record_id='rec-mismatch-v1',\n"
        "    cell_id='cell-1',\n"
        "    run_id=rid,\n"
        "    ours_arrays={'scores': np.array([1.0], dtype=np.float32)},\n"
        "    reference_arrays={'scores': np.array([1.0], dtype=np.float32)},\n"
        "    input_sha256={'ours': ['a' * 64], 'reference': ['b' * 64]},\n"
        "    compared_calls=calls,\n"
        ")\n",
        encoding="utf-8",
    )

    advisories1: list[dict[str, Any]] = []
    events1: list[tuple[str, dict[str, Any]]] = []
    orig_event = runner_mod.event
    monkeypatch.setattr(
        runner_mod,
        "event",
        lambda name, **kw: (events1.append((name, kw)), orig_event(name, **kw))[1],
    )
    tok1 = run_advisories_var.set(advisories1)
    try:
        rc1 = run_script(
            argv=[sys.executable, str(script1)],
            project_slug="demo",
            catalog_dir=cat1,
            output_paths=[],
            tags=[],
            cwd=sub1,
            no_sidecar=True,
        )
    finally:
        run_advisories_var.reset(tok1)
    assert rc1 == 0
    err1 = capsys.readouterr().err
    assert "Parity store mismatch" in err1
    assert str(other_store.resolve()) in err1
    assert any(a["code"] == "parity_store_mismatch" for a in advisories1)
    assert any(name == "run.parity_store_mismatch" for name, _ in events1)

    # 2. BTH_PARITY_STORE points to store_a while script's sidecar declaration resolves to store_b
    sub2 = tmp_path / "env_vs_decl"
    sub2.mkdir()
    subprocess.run(["git", "init", "-q", str(sub2)], check=True)
    store_a = ext / "store_a"
    store_b = ext / "store_b"
    store_a.mkdir()
    store_b.mkdir()
    decl_repo = sub2 / "decl_repo"
    decl_repo.mkdir()
    (decl_repo / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{store_b}"\n',
        encoding="utf-8",
    )
    (decl_repo / "rec.parity.bth.toml").write_text(
        '[parity]\nrecord_id = "rec-decl-v1"\n',
        encoding="utf-8",
    )
    (sub2 / "eval.py").write_text("print('ok')\n", encoding="utf-8")
    (sub2 / "eval.bth.toml").write_text(
        '[experiment]\nhypothesis = "store mismatch check"\n'
        '[parity]\nrecord = "rec-decl-v1"\ndeclaration = "decl_repo/rec.parity.bth.toml"\n',
        encoding="utf-8",
    )
    # Point cwd's pyproject.toml to store_a (with BTH_PARITY_STORE unset) so decl_repo resolves store_b
    (sub2 / "pyproject.toml").write_text(
        f'[tool.bathos.parity]\nstore = "{store_a}"\n',
        encoding="utf-8",
    )
    cat2 = sub2 / "catalog"
    init_catalog(cat2)

    advisories2: list[dict[str, Any]] = []
    tok2 = run_advisories_var.set(advisories2)
    try:
        rc2 = run_script(
            argv=[sys.executable, str(sub2 / "eval.py")],
            project_slug="demo",
            catalog_dir=cat2,
            output_paths=[],
            tags=[],
            cwd=sub2,
        )
    finally:
        run_advisories_var.reset(tok2)
    assert rc2 == 0
    err2 = capsys.readouterr().err
    assert "Parity store mismatch" in err2
    assert str(store_a.resolve()) in err2
    assert str(store_b.resolve()) in err2
    assert any(a["code"] == "parity_store_mismatch" for a in advisories2)

    # 2b. Script invoked with --parity-store <store_c> while BTH_PARITY_STORE is unset
    sub2b = tmp_path / "argv_store"
    sub2b.mkdir()
    store_c = sub2b / "store_c"
    store_c.mkdir()
    cat2b = sub2b / "catalog"
    init_catalog(cat2b)
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sub2b / "empty_xdg"))
    (sub2b / "arg_script.py").write_text("import sys; print(sys.argv)\n", encoding="utf-8")
    advisories2b: list[dict[str, Any]] = []
    tok2b = run_advisories_var.set(advisories2b)
    try:
        rc2b = run_script(
            argv=[sys.executable, str(sub2b / "arg_script.py"), "--parity-store", str(store_c)],
            project_slug="demo",
            catalog_dir=cat2b,
            output_paths=[],
            tags=[],
            cwd=sub2b,
            no_sidecar=True,
        )
    finally:
        run_advisories_var.reset(tok2b)
    assert rc2b == 0
    err2b = capsys.readouterr().err
    assert "Parity store mismatch" in err2b
    assert str(store_c.resolve()) in err2b
    assert any(a["code"] == "parity_store_mismatch" for a in advisories2b)

    # 3. Negative control: when BTH_PARITY_STORE matches the evidence store, no mismatch warning fires
    sub3 = tmp_path / "matching_store"
    sub3.mkdir()
    cat3 = sub3 / "catalog"
    init_catalog(cat3)
    same_store = sub3 / "same_store"
    same_store.mkdir()
    monkeypatch.setenv("BTH_PARITY_STORE", str(same_store))
    script3 = sub3 / "write_same.py"
    script3.write_text(
        "import os\n"
        "import numpy as np\n"
        "from bathos.parity.compared_call import compared_call\n"
        "from bathos.parity.evidence import write_cell_evidence\n"
        f"store_dir = {str(same_store)!r}\n"
        "rid = os.environ['BTH_CHILD_RUN_ID']\n"
        "calls = []\n"
        "for side in ('ours', 'reference'):\n"
        "    with compared_call(side=side, frameworks=['none']) as cc:\n"
        "        cc.call(lambda x: x, np.array([1.0], dtype=np.float32))\n"
        "    calls.extend(cc.records)\n"
        "write_cell_evidence(\n"
        "    store=store_dir,\n"
        "    record_id='rec-match-v1',\n"
        "    cell_id='cell-1',\n"
        "    run_id=rid,\n"
        "    ours_arrays={'scores': np.array([1.0], dtype=np.float32)},\n"
        "    reference_arrays={'scores': np.array([1.0], dtype=np.float32)},\n"
        "    input_sha256={'ours': ['a' * 64], 'reference': ['b' * 64]},\n"
        "    compared_calls=calls,\n"
        ")\n",
        encoding="utf-8",
    )
    advisories3: list[dict[str, Any]] = []
    tok3 = run_advisories_var.set(advisories3)
    try:
        rc3 = run_script(
            argv=[sys.executable, str(script3)],
            project_slug="demo",
            catalog_dir=cat3,
            output_paths=[],
            tags=[],
            cwd=sub3,
            no_sidecar=True,
        )
    finally:
        run_advisories_var.reset(tok3)
    assert rc3 == 0
    err3 = capsys.readouterr().err
    assert "Parity store mismatch" not in err3
    assert not any(a["code"] == "parity_store_mismatch" for a in advisories3)
