"""Tests for WP15: Hash-chained metric-choice ledger, queries, verify, G18 data, OD16, and seeds."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app as cli_app
from bathos.mcp import app as mcp_app
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.ledger import append_entry
from bathos.parity.metric_ledger import (
    SEED_PRECEDENTS,
    MetricLedgerUnregisteredError,
    append_metric_choice_entry,
    build_od16_graduation_report,
    lookup_g18_precedent_data,
    metric_ledger_root,
    query_metric_precedents,
    query_metrics_by_output,
    query_metrics_by_tool,
    query_metrics_list,
    record_metric_outcome,
    verify_metric_ledger,
)
from bathos.parity.register import register_parity_record
from bathos.parity.schema import CORRELATION_RANK_METRICS, PARITY_KINDS, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK
from tests._parity_compared_calls import matching_both_sides

runner = CyclopticRunner()


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@bathos.local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _write_two_use_declaration(
    decl_path: Path,
    *,
    record_id: str,
    tool_name: str = "aminx",
    output_type: str = "scores",
    purpose: str = "Verify residue score equivalence",
    metric_id_1: str = "max_abs_diff",
    metric_id_2: str = "atol_rtol",
) -> str:
    from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0

    pool_str = ", ".join(f'"{k}"' for k in STANDARD_POOL_CRITICAL_1_0_0)
    toml_text = f"""\
[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "model"
instrumentation = "instrumented"
mode = "exploratory"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false

[implementation]
name = "{tool_name}"
repo = "https://github.com/bathos-tests/{tool_name}"
licence = "MIT"
third_party = false

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }}
licence = "MIT"

[registry]
registry_id = "9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f0a9b8c7d"
drift_status_max_age_days = 30

[[use]]
id = "use-bitwise"
purpose = "{purpose}"
output_type = "{output_type}"
quantity = "scores"
parity_kind = "bitwise"
metric = {{ id = "{metric_id_1}", impl = "bathos.parity.metrics:compare_bitwise" }}
negative_control = {{ kind = "perturbed_weights", impl = "nc.py", expect = "fail" }}
judgement_id = "jdg_1111000000000001"
precedent = {{ followed = ["seed_bland_altman_1986"], departure_reason = "" }}

[[use]]
id = "use-tol"
purpose = "{purpose} (tolerant)"
output_type = "{output_type}"
quantity = "logits"
parity_kind = "within_tolerance"
metric = {{ id = "{metric_id_2}", impl = "bathos.parity.metrics:compare_within_tolerance" }}
negative_control = {{ kind = "perturbed_weights", impl = "nc.py", expect = "fail" }}
judgement_id = "jdg_1111000000000002"
precedent = {{ followed = [], departure_reason = "Elementwise tolerance bounds required for fp32 port" }}

[[tolerance]]
id = "tol-default"
dtype = "float32"
applies_to = ["model"]
atol = 1e-4
rtol = 1e-4
basis = "owner_stated"
judgement_id = "jdg_1111000000000003"

[[cell_plan]]
use_id = "use-bitwise"
component_id = "comp-encoder"
knob_setting = {{ k = 1 }}
axis_value = {{ target = "1ubq" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "tol-default"

[[cell_plan]]
use_id = "use-tol"
component_id = "comp-head"
knob_setting = {{ k = 1 }}
axis_value = {{ target = "1ubq" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
tolerance_id = "tol-default"

[environment]
pool_critical = [{pool_str}]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
"""
    decl_path.write_text(toml_text, encoding="utf-8")
    return toml_text


def _register_clean_record(
    tmp_path: Path,
    *,
    name: str,
    record_id: str,
    tool_name: str = "aminx",
    output_type: str = "scores",
    purpose: str = "Verify residue score equivalence",
    input_digest_ours: str | None = None,
    input_digest_ref: str | None = None,
    session_id: str | None = None,
    dataset_id: str | None = None,
) -> tuple[Path, Path, Path]:
    sub = tmp_path / name
    repo = sub / "repo"
    repo.mkdir(parents=True)
    git_sha = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = sub / "store"
    cat_dir = sub / "catalog"
    init_catalog(cat_dir)

    decl_path = repo / f"{record_id}.parity.bth.toml"
    raw = _write_two_use_declaration(
        decl_path,
        record_id=record_id,
        tool_name=tool_name,
        output_type=output_type,
        purpose=purpose,
    )
    import tomllib

    decl = tomllib.loads(raw)
    declare_parity_record(decl_path, parity_store=store_dir)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()

    rid = f"run-{record_id}"
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash=git_sha,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="cli",
            declaration_blob_sha256=decl_sha,
            epistemic_class="exploratory",
            stage_name="validation",
            env_completeness="complete",
            id=rid,
            timestamp=LEDGER_CLOCK + timedelta(minutes=5),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    in_o = input_digest_ours or hashlib.sha256(f"ours-{record_id}".encode()).hexdigest()
    in_r = input_digest_ref or hashlib.sha256(f"ref-{record_id}".encode()).hexdigest()
    for pc in decl["cell_plan"]:
        cid = compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        ours_arr = {"scores": np.array([1.0], dtype=np.float32)}
        ref_arr = {"scores": np.array([1.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_dir,
            record_id=record_id,
            cell_id=cid,
            run_id=rid,
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            input_sha256={"ours": [in_o], "reference": [in_r]},
            compared_calls=matching_both_sides(ours_arr, ref_arr),
        )

    grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
    register_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir)
    if session_id or dataset_id:
        record_metric_outcome(
            store_dir,
            record_id=record_id,
            use_id="use-bitwise",
            outcome="pass",
            discriminated=True,
            session_id=session_id,
            dataset_id=dataset_id,
        )
    return store_dir, cat_dir, decl_path


def test_wp15_two_uses_yield_two_entries_and_seed_precedents(tmp_path: Path) -> None:
    store_dir, _cat, _decl = _register_clean_record(tmp_path, name="rec2", record_id="wp15-two-uses-v1")
    entries = query_metrics_list(store_dir, include_seeds=False)
    assert len(entries) == 2
    assert {e["use_id"] for e in entries} == {"use-bitwise", "use-tol"}
    assert all(e["record_id"] == "wp15-two-uses-v1" for e in entries)
    assert all(e["tool"] == "aminx" for e in entries)

    # Verify 2 seed precedents exist and leave closed sets unchanged
    assert len(SEED_PRECEDENTS) == 2
    seed_citations = {s["citation"] for s in SEED_PRECEDENTS}
    assert "Bland & Altman 1986" in seed_citations
    assert "Lin 1989" in seed_citations
    assert "bland_altman_loa" not in CORRELATION_RANK_METRICS
    assert "lin_ccc" not in CORRELATION_RANK_METRICS
    assert frozenset(
        {"bitwise", "within_tolerance", "distributional", "association", "behavioural", "approximate"}
    ) == PARITY_KINDS

    ver = verify_metric_ledger(store_dir)
    assert ver["ok"] is True
    assert ver["entries_checked"] == 2
    assert ver["orphans"] == []


def test_wp15_nc_direct_entry_without_registered_record_refused(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    ParityStore(store_dir)
    with pytest.raises(MetricLedgerUnregisteredError):
        append_metric_choice_entry(
            store_dir,
            record_id="unregistered-rec-v1",
            declaration_sha256="a" * 64,
            use_id="use-1",
            tool="aminx",
            component="comp",
            purpose="score check",
            output_type="scores",
            layer="numerical",
            parity_kind="bitwise",
            metric_id="max_abs_diff",
            metric_impl="m.py",
            threshold="0",
            threshold_basis="exact",
            judgement_id="jdg_1111000000000001",
            evidence_run_ids=[],
            precedent={"followed": [], "departure_reason": "test"},
        )
    with pytest.raises(MetricLedgerUnregisteredError):
        record_metric_outcome(
            store_dir,
            record_id="unregistered-rec-v1",
            use_id="use-1",
            outcome="pass",
            discriminated=True,
        )


def test_wp15_nc_orphan_entry_detected_by_verify(tmp_path: Path) -> None:
    store_dir, _cat, _decl = _register_clean_record(tmp_path, name="orphan", record_id="wp15-clean-v1")
    # Manually append an orphan entry directly to the metric_ledger hash chain
    append_entry(
        metric_ledger_root(store_dir),
        kind="metric_choice",
        record_id="manual-orphan-v1",
        declaration_sha256="b" * 64,
        pair_key="",
        payload={
            "entry_type": "metric_choice",
            "record_id": "manual-orphan-v1",
            "declaration_sha256": "b" * 64,
            "use_id": "use-manual",
            "metric_id": "max_abs_diff",
        },
    )
    ver = verify_metric_ledger(store_dir)
    assert ver["ok"] is False
    assert len(ver["orphans"]) == 1
    assert ver["orphans"][0]["record_id"] == "manual-orphan-v1"

    cli_fail = runner.invoke(
        cli_app, ["parity", "metrics", "verify", "--parity-store", str(store_dir), "--json"]
    )
    assert cli_fail.exit_code != 0


def test_wp15_four_queries_cli_and_mcp_and_g18_lookup(tmp_path: Path) -> None:
    store_dir, _cat, _decl = _register_clean_record(
        tmp_path,
        name="q1",
        record_id="wp15-q1-v1",
        tool_name="tool-alpha",
        output_type="scores",
        purpose="Check score agreement",
    )
    record_metric_outcome(
        store_dir,
        record_id="wp15-q1-v1",
        use_id="use-tol",
        outcome="overturned",
        judged_wrong=True,
        judgement_id="jdg_9999000000000001",
    )

    # 1. list
    assert len(query_metrics_list(store_dir, record_id="wp15-q1-v1", include_seeds=False)) == 2
    assert len(query_metrics_list(store_dir, kind="within_tolerance", include_seeds=False)) == 1
    assert len(query_metrics_list(store_dir, overturned=True, include_seeds=False)) == 1

    # 2. by-output
    by_out = query_metrics_by_output(store_dir, "scores", same_purpose="Check score agreement", include_seeds=False)
    assert len(by_out) == 1
    assert by_out[0]["use_id"] == "use-bitwise"

    # 3. by-tool
    by_tool = query_metrics_by_tool(store_dir, "tool-alpha")
    assert len(by_tool) == 2

    # 4. precedents (includes 2 seeds + derived)
    precs = query_metric_precedents(store_dir, output_type="scores", include_seeds=True)
    citations = {p.get("citation") for p in precs}
    assert {"Bland & Altman 1986", "Lin 1989"} <= citations

    # CLI checks for all 4 queries
    for argv in (
        ["parity", "metrics", "list", "--parity-store", str(store_dir), "--json"],
        ["parity", "metrics", "by-output", "scores", "--parity-store", str(store_dir), "--json"],
        ["parity", "metrics", "by-tool", "tool-alpha", "--parity-store", str(store_dir), "--json"],
        ["parity", "metrics", "precedents", "--parity-store", str(store_dir), "--json"],
    ):
        res = runner.invoke(cli_app, argv)
        assert res.exit_code == 0, res.output
        data = json.loads(res.stdout)
        assert data["ok"] is True

    # MCP tools exposed
    exposed = {t.name for t in asyncio.run(mcp_app.list_tools())}
    assert {
        "parity_metrics_list",
        "parity_metrics_by_output",
        "parity_metrics_by_tool",
        "parity_metric_precedent",
        "parity_metrics_verify",
        "parity_metrics_graduation_report",
    } <= exposed

    # G18 lookup
    g18_seed = lookup_g18_precedent_data(
        store_dir,
        precedent={"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
    )
    assert g18_seed["valid"] is True
    assert g18_seed["followed_resolved"] == ["seed_bland_altman_1986"]

    g18_missing = lookup_g18_precedent_data(
        store_dir,
        precedent={"followed": ["nonexistent_prec"], "departure_reason": ""},
    )
    assert g18_missing["valid"] is False
    assert g18_missing["followed_unresolved"] == ["nonexistent_prec"]


def test_wp15_od16_graduation_report_and_ncs(tmp_path: Path) -> None:
    # NC1: 3 records from 1 tool -> NOT proposed
    s1 = tmp_path / "one_tool"
    shared_store = s1 / "store"
    for i in range(3):
        sub_name = f"r{i}"
        repo = s1 / sub_name / "repo"
        repo.mkdir(parents=True)
        git_sha = _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        cat_dir = s1 / sub_name / "cat"
        init_catalog(cat_dir)
        rid_rec = f"od16-1tool-{i}-v1"
        decl_path = repo / f"{rid_rec}.parity.bth.toml"
        _write_two_use_declaration(decl_path, record_id=rid_rec, tool_name="same-tool", purpose="OD16 check")
        declare_parity_record(decl_path, parity_store=shared_store)
        decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash=git_sha,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="cli",
                declaration_blob_sha256=decl_sha,
                epistemic_class="exploratory",
                stage_name="validation",
                env_completeness="complete",
                id=f"run-1t-{i}",
                timestamp=LEDGER_CLOCK + timedelta(minutes=i + 1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        import tomllib

        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        for pc in decl["cell_plan"]:
            cid = compute_cell_id(
                pc["component_id"],
                pc["use_id"],
                pc["knob_setting"],
                pc["axis_value"],
                pc["data_tier"],
                pc["pairing"],
            )
            ours_1t = {"scores": np.array([1.0], dtype=np.float32)}
            ref_1t = {"scores": np.array([1.0], dtype=np.float32)}
            write_cell_evidence(
                store=shared_store,
                record_id=rid_rec,
                cell_id=cid,
                run_id=f"run-1t-{i}",
                ours_arrays=ours_1t,
                reference_arrays=ref_1t,
                input_sha256={
                    "ours": [hashlib.sha256(f"ds-o-{i}".encode()).hexdigest()],
                    "reference": [hashlib.sha256(f"ds-r-{i}".encode()).hexdigest()],
                },
                compared_calls=matching_both_sides(ours_1t, ref_1t),
            )
        grade_parity_record(decl_path, parity_store=shared_store, catalog_dir=cat_dir, track_run=False)
        register_parity_record(decl_path, parity_store=shared_store, catalog_dir=cat_dir)
        record_metric_outcome(
            shared_store,
            record_id=rid_rec,
            use_id="use-bitwise",
            outcome="pass",
            discriminated=True,
            session_id=f"sess-1t-{i}",
            dataset_id=f"dataset-1t-{i}",
        )

    rep_one_tool = build_od16_graduation_report(shared_store)
    assert rep_one_tool["proposals"] == []
    assert rep_one_tool["cards_written"] == 0
    assert any("tool" in r["reason"].lower() for r in rep_one_tool["rejected"])

    # NC2: 3 records from 2 tools sharing 1 dataset -> NOT proposed
    s2 = tmp_path / "shared_ds"
    shared_store2 = s2 / "store"
    for idx, tname in enumerate(["tool-a", "tool-b", "tool-a"]):
        sub_name = f"r{idx}"
        repo = s2 / sub_name / "repo"
        repo.mkdir(parents=True)
        git_sha = _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        cat_dir = s2 / sub_name / "cat"
        init_catalog(cat_dir)
        rid_rec = f"od16-share-{idx}-v1"
        decl_path = repo / f"{rid_rec}.parity.bth.toml"
        _write_two_use_declaration(decl_path, record_id=rid_rec, tool_name=tname, purpose="OD16 shared ds")
        declare_parity_record(decl_path, parity_store=shared_store2)
        decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash=git_sha,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="cli",
                declaration_blob_sha256=decl_sha,
                epistemic_class="exploratory",
                stage_name="validation",
                env_completeness="complete",
                id=f"run-sd-{idx}",
                timestamp=LEDGER_CLOCK + timedelta(minutes=idx + 1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        import tomllib

        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        for pc in decl["cell_plan"]:
            cid = compute_cell_id(
                pc["component_id"],
                pc["use_id"],
                pc["knob_setting"],
                pc["axis_value"],
                pc["data_tier"],
                pc["pairing"],
            )
            ours_sd = {"scores": np.array([1.0], dtype=np.float32)}
            ref_sd = {"scores": np.array([1.0], dtype=np.float32)}
            write_cell_evidence(
                store=shared_store2,
                record_id=rid_rec,
                cell_id=cid,
                run_id=f"run-sd-{idx}",
                ours_arrays=ours_sd,
                reference_arrays=ref_sd,
                input_sha256={"ours": ["c" * 64], "reference": ["d" * 64]},
                compared_calls=matching_both_sides(ours_sd, ref_sd),
            )
        grade_parity_record(decl_path, parity_store=shared_store2, catalog_dir=cat_dir, track_run=False)
        register_parity_record(decl_path, parity_store=shared_store2, catalog_dir=cat_dir)
        record_metric_outcome(
            shared_store2,
            record_id=rid_rec,
            use_id="use-bitwise",
            outcome="pass",
            discriminated=True,
            session_id=f"sess-sd-{idx}",
            dataset_id="shared-dataset-1",
        )

    rep_shared_ds = build_od16_graduation_report(shared_store2)
    assert rep_shared_ds["proposals"] == []
    assert rep_shared_ds["cards_written"] == 0
    assert any("dataset" in r["reason"].lower() for r in rep_shared_ds["rejected"])

    # Positive case: 3 independent records from 2 tools, 3 distinct sessions, 3 distinct datasets, all discriminated
    s3 = tmp_path / "grad_ok"
    shared_store3 = s3 / "store"
    for idx, tname in enumerate(["tool-x", "tool-y", "tool-x"]):
        sub_name = f"r{idx}"
        repo = s3 / sub_name / "repo"
        repo.mkdir(parents=True)
        git_sha = _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        cat_dir = s3 / sub_name / "cat"
        init_catalog(cat_dir)
        rid_rec = f"od16-ok-{idx}-v1"
        decl_path = repo / f"{rid_rec}.parity.bth.toml"
        _write_two_use_declaration(decl_path, record_id=rid_rec, tool_name=tname, purpose="OD16 grad ok")
        declare_parity_record(decl_path, parity_store=shared_store3)
        decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash=git_sha,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="cli",
                declaration_blob_sha256=decl_sha,
                epistemic_class="exploratory",
                stage_name="validation",
                env_completeness="complete",
                id=f"run-ok-{idx}",
                timestamp=LEDGER_CLOCK + timedelta(minutes=idx + 1),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        import tomllib

        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        for pc in decl["cell_plan"]:
            cid = compute_cell_id(
                pc["component_id"],
                pc["use_id"],
                pc["knob_setting"],
                pc["axis_value"],
                pc["data_tier"],
                pc["pairing"],
            )
            ours_ok = {"scores": np.array([1.0], dtype=np.float32)}
            ref_ok = {"scores": np.array([1.0], dtype=np.float32)}
            write_cell_evidence(
                store=shared_store3,
                record_id=rid_rec,
                cell_id=cid,
                run_id=f"run-ok-{idx}",
                ours_arrays=ours_ok,
                reference_arrays=ref_ok,
                input_sha256={
                    "ours": [hashlib.sha256(f"ok-o-{idx}".encode()).hexdigest()],
                    "reference": [hashlib.sha256(f"ok-r-{idx}".encode()).hexdigest()],
                },
                compared_calls=matching_both_sides(ours_ok, ref_ok),
            )
        grade_parity_record(decl_path, parity_store=shared_store3, catalog_dir=cat_dir, track_run=False)
        register_parity_record(decl_path, parity_store=shared_store3, catalog_dir=cat_dir)
        record_metric_outcome(
            shared_store3,
            record_id=rid_rec,
            use_id="use-bitwise",
            outcome="pass",
            discriminated=True,
            session_id=f"sess-ok-{idx}",
            dataset_id=f"dataset-ok-{idx}",
        )

    design_dir = Path(__file__).resolve().parent.parent / "agent_assets" / "corpus" / "design"
    before_cards = sorted(p.name for p in design_dir.glob("*.md"))
    rep_ok = build_od16_graduation_report(shared_store3)
    after_cards = sorted(p.name for p in design_dir.glob("*.md"))
    assert before_cards == after_cards, "OD16 report must NEVER write corpus cards"
    assert rep_ok["cards_written"] == 0
    assert len(rep_ok["proposals"]) == 1
    assert rep_ok["proposals"][0]["metric_id"] == "max_abs_diff"
    assert rep_ok["proposals"][0]["purpose"] == "OD16 grad ok"
    assert rep_ok["proposals"][0]["severity"] == "info"
    assert rep_ok["proposals"][0]["target_dir"] == "agent_assets/corpus/design/"


def test_wp15_derives_layer_under_test_shadow_g23_discriminated_and_metric_basis(tmp_path: Path) -> None:
    """P1 #5: derives layer_under_test, sets discriminated=True across G23 shadow/advisory/enforce, and reads metric.basis."""
    import tomllib

    from bathos.parity.metric_ledger import (
        _extract_use_threshold,
        derive_metric_entries_on_register,
    )

    store_dir, _cat, decl_path = _register_clean_record(tmp_path, name="p1_5", record_id="wp15-p15-v1")
    entries = query_metrics_list(store_dir, record_id="wp15-p15-v1", include_seeds=False)
    assert len(entries) == 2
    assert all(e["layer"] == "model" for e in entries), entries

    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    for idx, stage in enumerate(("shadow", "advisory", "enforce")):
        sub_store, _sub_cat, sub_decl_path = _register_clean_record(
            tmp_path / f"stage_{stage}", name="rec", record_id=f"wp15-g23-{idx}-v1"
        )
        sub_decl = tomllib.loads(sub_decl_path.read_text(encoding="utf-8"))
        # Append a synthetic use id to test derive_metric_entries_on_register directly at this G23 stage
        use_id = f"use-stage-{stage}"
        sub_decl["use"].append(
            {
                "id": use_id,
                "purpose": "Stage G23 check",
                "output_type": "scores",
                "parity_kind": "association",
                "threshold": 0.85,
                "metric": {"id": "spearman", "impl": "bathos.parity.metrics:compare_spearman", "basis": "published_threshold"},
                "judgement_id": "jdg_1111000000000001",
                "precedent": {"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
            }
        )
        derived = derive_metric_entries_on_register(
            sub_store,
            declaration=sub_decl,
            result={
                "cells": [
                    {"use_id": use_id, "component_id": "comp-encoder", "verdict": "pass", "flags": []}
                ],
                "gates": [{"code": "G23", "stage": stage}],
            },
            record_id=f"wp15-g23-{idx}-v1",
            declaration_sha256=hashlib.sha256(sub_decl_path.read_bytes()).hexdigest(),
        )
        assert len(derived) == 1
        row = json.loads(derived[0].payload)
        assert row["layer"] == "model"
        assert row["discriminated"] is True
        assert row["threshold_basis"] == "published_threshold"

    thr, basis = _extract_use_threshold(
        {
            "id": "use-assoc",
            "parity_kind": "association",
            "threshold": 0.9,
            "metric": {"id": "spearman", "impl": "bathos.parity.metrics:compare_spearman", "basis": "published_threshold"},
        },
        decl,
    )
    assert thr == "0.9"
    assert basis == "published_threshold"
