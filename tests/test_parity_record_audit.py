"""Tests for WP29a: Record-level audit core (Decision A4), all 16 broken-link/downgrade codes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import tomllib
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, read_runs, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.mcp import mcp_parity_audit_tool
from bathos.parity import ledger as pl
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement, judgement_root, with_transcript
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    append_entry,
    entry_hash_of,
    read_entries,
)
from bathos.parity.record_audit import (
    AuditUsageError,
    audit_parity_record,
    record_dispatch_actor,
)
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0, canonical_json, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_env_seed import keyed_both_sides, without_declared_frameworks
from tests._parity_registry_seed import (
    DEFAULT_TEST_COMMITS,
    DEFAULT_TEST_REGISTRY_ID,
    seed_verified_registry,
)

runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


_REG_ID = DEFAULT_TEST_REGISTRY_ID
_DISPATCH_1 = "dsp_1111222233334444"
_DISPATCH_2 = "dsp_5555666677778888"


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@bathos.local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# audit test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _declaration_toml(record_id: str, *, mode: str = "confirmatory", extra: str = "") -> str:
    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    return f"""\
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
{extra}
"""


def _seed_judgements(
    store_dir: Path,
    *,
    transcript_path: Path | None = None,
    dispatch_1: str = _DISPATCH_1,
    dispatch_2: str = _DISPATCH_2,
    register_dispatches: bool = True,
) -> None:
    if register_dispatches:
        record_dispatch_actor(store_dir, dispatch_1, agent_name="metric-author")
        record_dispatch_actor(store_dir, dispatch_2, agent_name="tol-author")

    j1: dict[str, Any] = {
        "id": "jdg_1111000000000001",
        "step": "choose_metric",
        "subject": "record/use:use-tol",
        "choice": "max_abs_diff <= 1e-4",
        "rationale": "Exact elementwise bound for fp32 port.",
        "alternatives": [{"option": "rtol=1e-2", "why_set_aside": "too loose for fp32"}],
        "wrong_if": "any residue score exceeds 1e-4",
        "actor": {"kind": "agent", "name": "metric-author", "dispatch_id": dispatch_1},
        "created_at": "2026-11-23T10:00:00+00:00",
    }
    if transcript_path is not None:
        j1 = with_transcript(j1, transcript_path)
    append_judgement(store_dir, j1)

    j2: dict[str, Any] = {
        "id": "jdg_1111000000000002",
        "step": "set_tolerance",
        "subject": "record/tolerance:tol-default",
        "choice": "atol=1e-4, rtol=1e-4",
        "rationale": "Standard fp32 numerical precision floor.",
        "wrong_if": "fp64 reference shows < 1e-6 discrepancy",
        "actor": {"kind": "agent", "name": "tol-author", "dispatch_id": dispatch_2},
        "created_at": "2026-11-23T10:01:00+00:00",
    }
    append_judgement(store_dir, j2)


def _seed_registry(store_dir: Path, *, drift_status: str = "pass", drift_run_id: str = "drift-clean-1") -> None:
    store = ParityStore(store_dir)
    seed_verified_registry(
        store,
        drift_status=drift_status,
        drift_timestamp=datetime.now(UTC).isoformat(),
        drift_run_id=drift_run_id,
    )


def _build_clean_fixture(
    tmp_path: Path,
    *,
    record_id: str = "wp29a-clean-v1",
    mode: str = "confirmatory",
    store_inputs_in_cas: bool = True,
    with_report: bool = True,
    with_transcript_file: bool = True,
) -> dict[str, Any]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git_sha = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    store = ParityStore(store_dir)

    transcript_path: Path | None = None
    if with_transcript_file:
        transcript_path = tmp_path / "transcript.jsonl"
        transcript_path.write_text('{"event":"choose_metric","ok":true}\n', encoding="utf-8")

    _seed_judgements(store_dir, transcript_path=transcript_path)
    _seed_registry(store_dir)

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(without_declared_frameworks(_declaration_toml(record_id, mode=mode)), encoding="utf-8")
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

    env_blob_bytes = canonical_json(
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
    env_sha = store.put_bytes(env_blob_bytes)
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
            epistemic_class="confirmatory" if mode == "confirmatory" else "exploratory",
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

    ours_in_bytes = b"ours-input-bytes-1ubq"
    ref_in_bytes = b"ref-input-bytes-1ubq"
    if store_inputs_in_cas:
        ours_in_sha = put_input_bytes(store, ours_in_bytes).sha256
        ref_in_sha = put_input_bytes(store, ref_in_bytes).sha256
    else:
        ours_in_sha = hashlib.sha256(ours_in_bytes).hexdigest()
        ref_in_sha = hashlib.sha256(ref_in_bytes).hexdigest()

    scores_arr = np.array([1.0, 2.0], dtype=np.float32)
    calls = keyed_both_sides(
        store_dir,
        run_id,
        package="aminx",
        ours_arrays={"scores": scores_arr},
        ref_arrays={"scores": scores_arr},
    )
    for rec in calls:
        if rec.get("side") == "reference":
            rec["runtime_versions"] = {"ours": "none", "reference": "none"}
        else:
            rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id=run_id,
        ours_arrays={"scores": scores_arr},
        reference_arrays={"scores": scores_arr},
        input_sha256={"ours": [ours_in_sha], "reference": [ref_in_sha]},
        ref_env_blob_sha256=env_sha,
        witnesses={"reference_checkout": {"commit": DEFAULT_TEST_COMMITS["test"], "dirty": False, "status": "ok"}},
        compared_calls=calls,
    )

    graded = grade_parity_record(
        decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        track_run=False,
    )
    register_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir)

    report_path: Path | None = None
    if with_report:
        report_path, _rep = build_parity_report(
            graded.result_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
        )

    return {
        "repo": repo,
        "store_dir": store_dir,
        "store": store,
        "cat_dir": cat_dir,
        "decl_path": decl_path,
        "result_path": graded.result_path,
        "report_path": report_path,
        "record_id": record_id,
        "cell_id": cid,
        "run_id": run_id,
        "env_sha": env_sha,
        "ours_in_sha": ours_in_sha,
        "ref_in_sha": ref_in_sha,
        "transcript_path": transcript_path,
    }


def test_wp29a_clean_record_zero_breaks_anchored_and_tracked_run(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path)
    # Audit by record_id via CLI
    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            fx["record_id"],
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
    assert data["exit_code"] == 0
    assert data["audit_sha256"]
    assert fx["store"].has(data["audit_sha256"])

    # Anchored audit record file written in store
    audit_file = fx["store_dir"] / "audits" / f"{fx['record_id']}.json"
    assert audit_file.is_file()

    # Recorded as a tracked bth run
    runs = read_runs(fx["cat_dir"])
    audit_runs = [r for r in runs if "parity_audit" in (r.tags or [])]
    assert len(audit_runs) == 1
    assert audit_runs[0].status == "completed"
    assert audit_runs[0].exit_code == 0

    # Also works by passing result file path and via MCP
    mcp_res = asyncio.run(
        mcp_parity_audit_tool(
            target=str(fx["result_path"]),
            parity_store=str(fx["store_dir"]),
            catalog_dir=str(fx["cat_dir"]),
            json_output=True,
        )
    )
    assert mcp_res["ok"] is True
    assert mcp_res["breaks"] == []


def test_wp29a_report_file_returns_exit_2(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path)
    assert fx["report_path"] is not None
    with pytest.raises(AuditUsageError):
        audit_parity_record(
            fx["report_path"],
            parity_store=fx["store_dir"],
            catalog_dir=fx["cat_dir"],
            track_run=False,
        )
    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(fx["report_path"]),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
        ],
    )
    assert cli_res.exit_code == 2


def test_wp29a_nc1_run_missing(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Delete the run parquet from catalog
    for p in (fx["cat_dir"] / "runs").rglob("*.parquet"):
        p.unlink()
    db_file = fx["cat_dir"] / "bathos.db"
    if db_file.exists():
        db_file.unlink()
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "RUN_MISSING" for b in data["breaks"])


def test_wp29a_nc2_sha_mismatch_edited_declaration(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    fx["decl_path"].write_text(fx["decl_path"].read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "SHA_MISMATCH" for b in data["breaks"])


def test_wp29a_nc3_declaration_unanchored(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Remove declaration/registration ledger entries
    shutil.rmtree(fx["store_dir"] / "ledger")
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "DECLARATION_UNANCHORED" for b in data["breaks"])


def test_wp29a_nc4_order_violation_run_before_ledger(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Rewrite the run with a timestamp BEFORE the ledger entry's appended_at
    for p in (fx["cat_dir"] / "runs").rglob("*.parquet"):
        p.unlink()
    db_file = fx["cat_dir"] / "bathos.db"
    if db_file.exists():
        db_file.unlink()
    decl_sha = hashlib.sha256(fx["decl_path"].read_bytes()).hexdigest()
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=fx["env_sha"],
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=fx["run_id"],
            timestamp=datetime(2020, 1, 1, tzinfo=UTC),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        fx["cat_dir"],
    )
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "ORDER_VIOLATION" for b in data["breaks"])


def test_wp29a_nc5_judgement_missing(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    shutil.rmtree(judgement_root(fx["store_dir"]))
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "JUDGEMENT_MISSING" for b in data["breaks"])


def test_wp29a_nc6_judgement_incomplete_missing_wrong_if(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Replace the first judgement ledger entry with an incomplete judgement (empty wrong_if)
    j_root = judgement_root(fx["store_dir"])
    entries = read_entries(j_root)
    first = entries[0]
    payload = json.loads(first.payload)
    payload["wrong_if"] = ""
    fields = {k: v for k, v in asdict(first).items() if k != "entry_hash"}
    fields["payload"] = json.dumps(payload, sort_keys=True)
    patched = ParityLedgerEntry(**fields, entry_hash=entry_hash_of(fields))
    pl.PARITY_LEDGER.write_fragment(patched, j_root)

    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "JUDGEMENT_INCOMPLETE" for b in data["breaks"])


def test_wp29a_nc7_actor_unresolved_dangling_dispatch_id(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Delete the dispatch record for _DISPATCH_1
    dsp_file = fx["store_dir"] / "dispatches" / f"{_DISPATCH_1}.json"
    dsp_file.unlink()
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "ACTOR_UNRESOLVED" for b in data["breaks"])


def test_wp29a_nc8_env_blob_missing(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    fx["store"].blob_path(fx["env_sha"]).unlink()
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "ENV_BLOB_MISSING" for b in data["breaks"])


def test_wp29a_nc9_input_sha_mismatch(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    # Tamper input blob bytes in store
    fx["store"].blob_path(fx["ours_in_sha"]).write_bytes(b"corrupted-input-bytes")
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "INPUT_SHA_MISMATCH" for b in data["breaks"])


def test_wp29a_nc10_amendment_without_reason(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, mode="exploratory", with_report=False)
    # Append an amendment declaration entry without reason & edit decl with [amendment] missing reason
    raw_v2 = _declaration_toml(
        fx["record_id"],
        mode="exploratory",
        extra='[amendment]\nphase = "post_results"\nreason = ""\n',
    )
    fx["decl_path"].write_text(raw_v2, encoding="utf-8")
    v2_sha = fx["store"].put_bytes(raw_v2.encode("utf-8"))
    entries = read_entries(fx["store_dir"])
    append_entry(
        fx["store_dir"],
        kind=KIND_DECLARATION,
        record_id=fx["record_id"],
        declaration_sha256=v2_sha,
        pair_key=entries[0].pair_key,
        payload={"record_id": fx["record_id"], "declaration_sha256": v2_sha, "amendment_reason": ""},
        supersedes=entries[0].entry_id,
    )
    res_obj = json.loads(fx["result_path"].read_text(encoding="utf-8"))
    res_obj["record_sha256"] = v2_sha
    fx["result_path"].write_text(json.dumps(res_obj), encoding="utf-8")

    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "AMENDMENT_WITHOUT_REASON" for b in data["breaks"])


def test_wp29a_nc11_registry_unverified_not_run(tmp_path: Path) -> None:
    # Subcase A: record graded with drift status="not_run" directly
    sub_a = tmp_path / "a"
    repo = sub_a / "repo"
    repo.mkdir(parents=True)
    git_sha = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = sub_a / "store"
    cat_dir = sub_a / "catalog"
    init_catalog(cat_dir)
    _seed_judgements(store_dir)
    _seed_registry(store_dir, drift_status="not_run", drift_run_id="drift-notrun-a")
    decl_path = repo / "wp29a-notrun-v1.parity.bth.toml"
    decl_path.write_text(without_declared_frameworks(_declaration_toml("wp29a-notrun-v1")), encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store_dir)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    store = ParityStore(store_dir)
    env_sha = store.put_bytes(
        canonical_json(
            {
                "schema": "env_blob/1",
                "env_completeness": "complete",
                "git": {"status": "captured", "commit": {"status": "captured", "value": git_sha}, "dirty": {"status": "captured", "value": False}},
            }
        ).encode("utf-8")
    )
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
            id="run-notrun-a",
            timestamp=LEDGER_CLOCK + timedelta(minutes=10),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    pc = decl["cell_plan"][0]
    cid = compute_cell_id(pc["component_id"], pc["use_id"], pc["knob_setting"], pc["axis_value"], pc["data_tier"], pc["pairing"])
    nr_arr = np.array([1.0], dtype=np.float32)
    calls = keyed_both_sides(
        store_dir,
        "run-notrun-a",
        package="aminx",
        ours_arrays={"scores": nr_arr},
        ref_arrays={"scores": nr_arr},
    )
    for rec in calls:
        rec["runtime_versions"] = {"ours": "none", "reference": "none"}
    write_cell_evidence(
        store=store_dir,
        record_id="wp29a-notrun-v1",
        cell_id=cid,
        run_id="run-notrun-a",
        ours_arrays={"scores": nr_arr},
        reference_arrays={"scores": nr_arr},
        input_sha256={"ours": [put_input_bytes(store, b"o").sha256], "reference": [put_input_bytes(store, b"r").sha256]},
        ref_env_blob_sha256=env_sha,
        witnesses={"reference_checkout": {"commit": DEFAULT_TEST_COMMITS["test"], "dirty": False, "status": "ok"}},
        compared_calls=calls,
    )
    graded = grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
    cli_a = runner.invoke(
        cli_app,
        ["parity", "audit", str(graded.result_path), "--parity-store", str(store_dir), "--catalog-dir", str(cat_dir), "--json"],
    )
    assert cli_a.exit_code == 1
    data_a = json.loads(cli_a.stdout)
    assert any(b["code"] == "REGISTRY_UNVERIFIED" for b in data_a["breaks"])

    # Subcase B: pinned drift replaced with status="not_run"
    sub_b = tmp_path / "b"
    fx = _build_clean_fixture(sub_b, with_report=False)
    for p in (fx["store_dir"] / "drifts").glob("*.json"):
        p.unlink()
    _seed_registry(fx["store_dir"], drift_status="not_run", drift_run_id="drift-notrun-1")
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "REGISTRY_UNVERIFIED" for b in data["breaks"])


def test_wp29a_nc12_transcript_unavailable_exit_0(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=False)
    assert fx["transcript_path"] is not None
    fx["transcript_path"].unlink()
    cli_res = runner.invoke(
        cli_app,
        ["parity", "audit", str(fx["result_path"]), "--parity-store", str(fx["store_dir"]), "--catalog-dir", str(fx["cat_dir"]), "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.output
    data = json.loads(cli_res.stdout)
    assert data["ok"] is True
    assert data["breaks"] == []
    assert any(d["code"] == "TRANSCRIPT_UNAVAILABLE" for d in data["downgrades"])


def test_wp29a_nc13_tier_link_broken_t1(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=True)
    assert fx["report_path"] is not None
    rep = json.loads(fx["report_path"].read_text(encoding="utf-8"))
    rep["badge"]["t1"] = rep["badge"]["t1"] + " TAMPERED"
    fx["report_path"].write_text(json.dumps(rep), encoding="utf-8")

    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(fx["result_path"]),
            "--report-path",
            str(fx["report_path"]),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
            "--json",
        ],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "TIER_LINK_BROKEN:T1" for b in data["breaks"])


def test_wp29a_nc14_tier_link_broken_t2(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=True)
    assert fx["report_path"] is not None
    rep = json.loads(fx["report_path"].read_text(encoding="utf-8"))
    rep["summary"] = {"tampered": True}
    fx["report_path"].write_text(json.dumps(rep), encoding="utf-8")

    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(fx["result_path"]),
            "--report-path",
            str(fx["report_path"]),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
            "--json",
        ],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "TIER_LINK_BROKEN:T2" for b in data["breaks"])


def test_wp29a_nc15_tier_link_broken_t3_bundle_member_changed(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, with_report=True)
    assert fx["report_path"] is not None
    rep = json.loads(fx["report_path"].read_text(encoding="utf-8"))
    bundle_sha = rep["bundle_sha256"]
    t3_manifest = json.loads(fx["store"].get_bytes(bundle_sha).decode("utf-8"))
    # Tamper an array bundle member bytes on disk
    arr_sha = t3_manifest["arrays"][0]["bundle_sha256"]
    fx["store"].blob_path(arr_sha).write_bytes(b"corrupted-array-bundle")

    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(fx["result_path"]),
            "--report-path",
            str(fx["report_path"]),
            "--parity-store",
            str(fx["store_dir"]),
            "--catalog-dir",
            str(fx["cat_dir"]),
            "--json",
        ],
    )
    assert cli_res.exit_code == 1
    data = json.loads(cli_res.stdout)
    assert any(b["code"] == "TIER_LINK_BROKEN:T3" for b in data["breaks"])


def test_wp29a_nc16_bundle_member_absent_exit_0_with_count(tmp_path: Path) -> None:
    fx = _build_clean_fixture(tmp_path, store_inputs_in_cas=False, with_report=True)
    assert fx["report_path"] is not None
    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            str(fx["result_path"]),
            "--report-path",
            str(fx["report_path"]),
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
    assert data["absent_member_count"] == 2
    absent_dgs = [d for d in data["downgrades"] if d["code"] == "BUNDLE_MEMBER_ABSENT"]
    assert len(absent_dgs) == 1
    assert "2" in absent_dgs[0]["message"]


def test_wp29a_nc17_run_not_terminal_basis_evidence_ordering_and_omitted_decl_path(tmp_path: Path) -> None:
    """P1 #9: RUN_NOT_TERMINAL, basis_evidence.run_id ordering, omitted decl_path SHA check, exploratory blob mismatch."""
    # 1. Non-terminal evidence run -> RUN_NOT_TERMINAL
    fx1 = _build_clean_fixture(tmp_path / "non_term", with_report=False)
    for p in (fx1["cat_dir"] / "runs").rglob("*.parquet"):
        p.unlink()
    db_f = fx1["cat_dir"] / "bathos.db"
    if db_f.exists():
        db_f.unlink()
    decl_sha1 = hashlib.sha256(fx1["decl_path"].read_bytes()).hexdigest()
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=fx1["env_sha"],
            declaration_blob_sha256=decl_sha1,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=fx1["run_id"],
            timestamp=LEDGER_CLOCK + timedelta(minutes=10),
            exit_code=0,
            status="running",
            outcome="unknown",
        ),
        fx1["cat_dir"],
    )
    res_nt = audit_parity_record(
        fx1["result_path"],
        parity_store=fx1["store_dir"],
        catalog_dir=fx1["cat_dir"],
        track_run=False,
    )
    assert res_nt["ok"] is False
    assert any(b["code"] == "RUN_NOT_TERMINAL" for b in res_nt["breaks"])

    # 2. Omitting decl_path when result record_sha256 has no matching ledger entry -> SHA_MISMATCH
    fx2 = _build_clean_fixture(tmp_path / "omit_decl", with_report=False)
    res_obj = json.loads(fx2["result_path"].read_text(encoding="utf-8"))
    res_obj["record_sha256"] = "0" * 64
    tampered_res = tmp_path / "omit_decl" / "tampered.parity.result.json"
    tampered_res.write_text(json.dumps(res_obj), encoding="utf-8")
    res_omit = audit_parity_record(
        tampered_res,
        parity_store=fx2["store_dir"],
        catalog_dir=fx2["cat_dir"],
        track_run=False,
    )
    assert res_omit["ok"] is False
    assert any(b["code"] == "SHA_MISMATCH" for b in res_omit["breaks"])

    # 3. Exploratory run with mismatched declaration_blob_sha256 -> ORDER_VIOLATION
    fx3 = _build_clean_fixture(tmp_path / "exp_mismatch", mode="exploratory", with_report=False)
    for p in (fx3["cat_dir"] / "runs").rglob("*.parquet"):
        p.unlink()
    db_f3 = fx3["cat_dir"] / "bathos.db"
    if db_f3.exists():
        db_f3.unlink()
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            env_blob_sha256=fx3["env_sha"],
            declaration_blob_sha256="9" * 64,
            epistemic_class="exploratory",
            stage_name="validation",
            env_completeness="complete",
            id=fx3["run_id"],
            timestamp=LEDGER_CLOCK + timedelta(minutes=10),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        fx3["cat_dir"],
    )
    res_exp = audit_parity_record(
        fx3["result_path"],
        parity_store=fx3["store_dir"],
        catalog_dir=fx3["cat_dir"],
        track_run=False,
    )
    assert res_exp["ok"] is False
    assert any(b["code"] == "ORDER_VIOLATION" for b in res_exp["breaks"])

    # 4. [[tolerance]].basis_evidence.run_id missing / later than evidence run -> RUN_MISSING / ORDER_VIOLATION
    fx4 = _build_clean_fixture(tmp_path / "tol_basis", with_report=False)
    # Inject a tolerance basis_evidence.run_id that ran AFTER the evidence run
    basis_rid = "run-tol-basis-late"
    write_run(
        Run(
            project_slug="demo",
            command="bth run tol.py",
            argv=[],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            id=basis_rid,
            timestamp=LEDGER_CLOCK + timedelta(minutes=60),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        fx4["cat_dir"],
    )
    decl_txt = fx4["decl_path"].read_text(encoding="utf-8").replace(
        'basis = "owner_stated"\n',
        f'basis = "owner_stated"\nbasis_evidence = {{ run_id = "{basis_rid}", data_tier = "toy", shapes = ["2"], dtypes = ["float32"] }}\n',
    )
    fx4["decl_path"].write_text(decl_txt, encoding="utf-8")
    new_decl_sha = hashlib.sha256(fx4["decl_path"].read_bytes()).hexdigest()
    fx4["store"].put_bytes(fx4["decl_path"].read_bytes())
    # Re-point ledger & result to updated declaration
    decl_entries = [e for e in read_entries(fx4["store_dir"]) if e.kind == KIND_DECLARATION]
    append_entry(
        fx4["store_dir"],
        kind=KIND_DECLARATION,
        record_id=fx4["record_id"],
        declaration_sha256=new_decl_sha,
        pair_key=decl_entries[-1].pair_key,
        payload={"record_id": fx4["record_id"], "declaration_sha256": new_decl_sha},
    )
    res_obj4 = json.loads(fx4["result_path"].read_text(encoding="utf-8"))
    res_obj4["record_sha256"] = new_decl_sha
    fx4["result_path"].write_text(json.dumps(res_obj4), encoding="utf-8")
    res_tol = audit_parity_record(
        fx4["result_path"],
        decl_path=fx4["decl_path"],
        parity_store=fx4["store_dir"],
        catalog_dir=fx4["cat_dir"],
        track_run=False,
    )
    assert res_tol["ok"] is False
    assert any(b["code"] == "ORDER_VIOLATION" and b.get("tolerance_id") == "tol-default" for b in res_tol["breaks"])


def test_wp29a_audit_prefers_report_companion_and_result_paths_over_stale_reg_meta(
    tmp_path: Path,
) -> None:
    """#7134: isolated store audit with --report-path / result_paths must not grab stale reg_meta result."""
    fx = _build_clean_fixture(tmp_path / "orig", record_id="wp29a-iso-v1", with_report=True)
    assert fx["report_path"] is not None

    # Simulate an isolated copy where registrations/<record_id>.json still points to an OLD/stale result file
    iso_dir = tmp_path / "isolated"
    iso_dir.mkdir()
    iso_store = tmp_path / "iso_store"
    shutil.copytree(fx["store_dir"], iso_store)
    iso_cat = tmp_path / "iso_cat"
    shutil.copytree(fx["cat_dir"], iso_cat)

    stale_dir = tmp_path / "stale_orig"
    stale_dir.mkdir()
    stale_res = stale_dir / "wp29a-iso-v1.parity.result.json"
    stale_obj = json.loads(fx["result_path"].read_text(encoding="utf-8"))
    stale_obj["grade_inputs"]["as_of"] = "2020-01-01T00:00:00+00:00"
    stale_res.write_text(json.dumps(stale_obj), encoding="utf-8")
    # Also poison store/results/<record_id>.parity.result.json if present and reg_meta
    reg_file = iso_store / "registrations" / "wp29a-iso-v1.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(
        json.dumps({"record_id": "wp29a-iso-v1", "result_path": str(stale_res), "decl_path": str(fx["decl_path"])}),
        encoding="utf-8",
    )

    iso_decl = iso_dir / "wp29a-iso-v1.parity.bth.toml"
    iso_res = iso_dir / "wp29a-iso-v1.parity.result.json"
    iso_rep = iso_dir / "wp29a-iso-v1.parity.report.json"
    shutil.copy2(fx["decl_path"], iso_decl)
    shutil.copy2(fx["result_path"], iso_res)
    shutil.copy2(fx["report_path"], iso_rep)

    # 1. Record-id audit with --report-path (even when reg_meta points to stale_res) resolves iso_res!
    cli_res = runner.invoke(
        cli_app,
        [
            "parity",
            "audit",
            "wp29a-iso-v1",
            "--report-path",
            str(iso_rep),
            "--parity-store",
            str(iso_store),
            "--catalog-dir",
            str(iso_cat),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    data = json.loads(cli_res.stdout)
    assert data["ok"] is True
    assert data["breaks"] == []
    assert data["result_sha256"] == hashlib.sha256(iso_res.read_bytes()).hexdigest()

    # 2. Direct audit_parity_record(..., result_paths=[...]) honors explicit result_paths even across dirs
    moved_res = tmp_path / "elsewhere" / "custom_res.json"
    moved_res.parent.mkdir()
    shutil.copy2(fx["result_path"], moved_res)
    res_rp = audit_parity_record(
        "wp29a-iso-v1",
        result_paths=[moved_res],
        report_path=iso_rep,
        parity_store=iso_store,
        catalog_dir=iso_cat,
        track_run=False,
    )
    assert res_rp["ok"] is True
    assert res_rp["result_sha256"] == hashlib.sha256(moved_res.read_bytes()).hexdigest()

    from bathos.mcp import parity_audit_tool

    mcp_rp = parity_audit_tool(
        target="wp29a-iso-v1",
        result_paths=[str(moved_res)],
        report_path=str(iso_rep),
        parity_store=str(iso_store),
        catalog_dir=str(iso_cat),
    )
    assert mcp_rp["ok"] is True, mcp_rp
    assert mcp_rp["result_sha256"] == hashlib.sha256(moved_res.read_bytes()).hexdigest()

    # 3. Negative control: mismatched result_paths vs report_path still emits TIER_LINK_BROKEN:T2
    bad_rp = audit_parity_record(
        "wp29a-iso-v1",
        result_paths=[stale_res],
        report_path=iso_rep,
        parity_store=iso_store,
        catalog_dir=iso_cat,
        track_run=False,
    )
    assert bad_rp["ok"] is False
    assert any(b["code"] == "TIER_LINK_BROKEN:T2" for b in bad_rp["breaks"])

    # 4. Negative control: tampered companion result next to report_path still emits TIER_LINK_BROKEN:T2
    iso_res.write_bytes(stale_res.read_bytes())
    bad_comp = audit_parity_record(
        "wp29a-iso-v1",
        report_path=iso_rep,
        parity_store=iso_store,
        catalog_dir=iso_cat,
        track_run=False,
    )
    assert bad_comp["ok"] is False
    assert any(b["code"] == "TIER_LINK_BROKEN:T2" for b in bad_comp["breaks"])
