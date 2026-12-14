"""Tests for WP47: parity history, history diff, schema upgrade registry, and probe_contract_version."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_parity_history_tool, parity_history_tool
from bathos.parity.badge import validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.history import ParityHistoryError, diff_parity_history, query_parity_history
from bathos.parity.register import register_parity_record
from bathos.parity.report import (
    ParityReportVerifyError,
    build_parity_report,
    render_report_html,
    render_report_markdown,
    validate_report_structure,
    verify_report_tier_chain_in_memory,
)
from bathos.parity.schema import (
    STANDARD_VERSION,
    SchemaVersionError,
    compute_cell_id,
    get_probe_contract_version,
    register_record_upgrader,
    register_schema_upgrader,
    unregister_schema_upgrader,
    upgrade_record_view,
    upgrade_v0_record_fixture,
)
from bathos.probe_bridge import CONTRACT_VERSION
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import install_declare_seed, render_test_declaration

runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _init_git_repo(repo_dir: Path) -> str:
    env = _git_env()
    subprocess.run(["git", "init"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), env=env, check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _cell_id_from_decl(decl: Mapping[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _declare_grade_register_version(
    *,
    repo: Path,
    store: Path,
    cat: Path,
    record_id: str,
    tool_name: str,
    ref_id: str,
    ref_commit: str,
    run_id: str,
    ours_vals: list[float],
    ref_vals: list[float],
    supersedes: str = "",
) -> dict[str, Any]:
    raw_toml = render_test_declaration(record_id, impl_name=tool_name)
    raw_toml = raw_toml.replace(
        'id = "upstream-ref"',
        f'id = "{ref_id}"',
    )
    raw_toml = raw_toml.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/{ref_id}", '
        f'commit = "{ref_commit}" }}',
    )
    if supersedes:
        raw_toml = raw_toml.replace(
            f'record_id = "{record_id}"\n',
            f'record_id = "{record_id}"\nsupersedes = "{supersedes}"\n',
        )
        raw_toml += (
            '\n[amendment]\n'
            'reason = "New release comparison"\n'
            'judgement_id = "jdg_3f6a9c1204b8e7d5"\n'
            'derived_from_observation = "obs_001"\n'
        )
    raw_toml = without_declared_frameworks(raw_toml)
    raw_toml = raw_toml.replace('data_tier = "production_shape"', 'data_tier = "toy"')
    raw_toml = raw_toml.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw_toml, encoding="utf-8")
    decl = tomllib.loads(raw_toml)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()

    declare_parity_record(decl_path, parity_store=store)
    cid = _cell_id_from_decl(decl)
    write_run(
        Run(
            project_slug="demo",
            command=f"bth run {run_id}.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=run_id,
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    ours_arr = {"scores": np.array(ours_vals, dtype=np.float32)}
    ref_arr = {"scores": np.array(ref_vals, dtype=np.float32)}
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cid,
        run_id=run_id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, run_id, ours_arrays=ours_arr, ref_arrays=ref_arr),
        witnesses={
            "reference_checkout": {
                "commit": ref_commit,
                "dirty": False,
                "status": "ok",
            }
        },
        ref_env_blob_sha256=complete_reference_env_blob(store),
    )
    seed_passing_nc(store, cat, record_id, "score-main", decl_sha=decl_sha, project_slug="demo")
    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-11-30T12:00:00Z",
        track_run=False,
    )
    reg = register_parity_record(
        decl_path,
        result_path=graded.result_path,
        parity_store=store,
        catalog_dir=cat,
    )
    return {
        "record_id": record_id,
        "decl_sha": decl_sha,
        "revision": f"{record_id}@{decl_sha[:12]}",
        "decl_path": decl_path,
        "result_path": graded.result_path,
        "result": graded.result,
        "register": reg,
    }


class TestWP47HistoryAndSchemaEvolution:
    def test_acceptance_three_versions_across_two_reference_releases_and_mcp(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)

        ref_rel_1 = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
        ref_rel_2 = "7e4a9c2d1f8b6e3a5c0d2f4b8e1a3c5d7f9b2e4a"

        v1 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="hist-rec-v1",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit=ref_rel_1,
            run_id="run-hist-1",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
        )
        v2 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="hist-rec-v2",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit=ref_rel_1,
            run_id="run-hist-2",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
            supersedes=v1["revision"],
        )
        v3 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="hist-rec-v3",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit=ref_rel_2,
            run_id="run-hist-3",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
            supersedes=v2["revision"],
        )

        # CLI: bth parity history --tool aminx --reference upstream-lib --json
        cli_res = runner.invoke(
            app,
            [
                "parity",
                "history",
                "--tool",
                "aminx",
                "--reference",
                "upstream-lib",
                "--parity-store",
                str(store),
                "--json",
            ],
        )
        assert cli_res.exit_code == 0, cli_res.output
        payload = json.loads(cli_res.output)
        assert payload["count"] == 3
        assert [r["record_id"] for r in payload["records"]] == [
            "hist-rec-v1",
            "hist-rec-v2",
            "hist-rec-v3",
        ]
        assert [r["reference_release"] for r in payload["records"]] == [
            ref_rel_1,
            ref_rel_1,
            ref_rel_2,
        ]
        for rec in payload["records"]:
            assert rec["badge"] is not None
            assert f"std {STANDARD_VERSION}" in rec["badge"]["t0"]
            assert f"probe {CONTRACT_VERSION}" in rec["badge"]["t0"]
            assert f"std {STANDARD_VERSION}" in rec["badge"]["t1"]
            assert f"probe {CONTRACT_VERSION}" in rec["badge"]["t1"]
            assert rec["probe_contract_version"] == CONTRACT_VERSION

        # MCP parity_history accepting store_root & project_root
        mcp_res = asyncio.run(
            mcp_parity_history_tool(
                tool="aminx",
                reference="upstream-lib",
                store_root=str(store),
                project_root=str(repo),
            )
        )
        assert mcp_res["ok"] is True
        assert mcp_res["count"] == 3
        assert [r["revision"] for r in mcp_res["records"]] == [
            v1["revision"],
            v2["revision"],
            v3["revision"],
        ]

    def test_nc_planted_pass_to_fail_regression_reported_by_history_diff(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)

        ref_commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
        v1 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="reg-rec-v1",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit=ref_commit,
            run_id="run-reg-1",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
        )
        v2 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="reg-rec-v2",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit=ref_commit,
            run_id="run-reg-2",
            ours_vals=[1.0, 99.0],
            ref_vals=[1.0, 2.0],
            supersedes=v1["revision"],
        )
        assert v1["result"]["cells"][0]["verdict"] == "pass"
        assert v2["result"]["cells"][0]["verdict"] == "fail"

        diff_cli = runner.invoke(
            app,
            [
                "parity",
                "history",
                "diff",
                v1["revision"],
                v2["revision"],
                "--parity-store",
                str(store),
                "--json",
            ],
        )
        assert diff_cli.exit_code == 0, diff_cli.output
        diff_obj = json.loads(diff_cli.output)
        assert diff_obj["has_regressions"] is True
        assert any(
            r["kind"] == "cell_verdict_regression" and r["from"] == "pass" and r["to"] == "fail"
            for r in diff_obj["regressions"]
        )
        assert any(
            r["kind"] == "clause_result_regression" and r["from"].startswith("PASSES") and r["to"] == "FAILS"
            for r in diff_obj["regressions"]
        )

        # Also check MCP parity_history diff mode
        mcp_diff = parity_history_tool(
            rev_a=v1["revision"],
            rev_b=v2["revision"],
            parity_store=str(store),
        )
        assert mcp_diff["ok"] is True
        assert mcp_diff["has_regressions"] is True

    def test_acceptance_fixture_upgrader_reads_older_major_and_labels_view(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity import schema as schema_mod

        monkeypatch.setattr(schema_mod, "_SCHEMA_UPGRADERS", {})
        monkeypatch.setattr(schema_mod, "_RECORD_UPGRADERS", {})

        # Without registered upgrader, strict upgrade_record_view refuses
        older_record = {
            "schema_version": "parity_report.v1",
            "standard_version": "0.5.0",
            "record_id": "legacy-v0-rec",
            "record_sha256": "a" * 64,
            "result_sha256": "b" * 64,
            "tool": {"name": "aminx", "repo": "https://example.com/aminx", "revision": "0" * 40, "licence": "MIT"},
            "references": [
                {"id": "ref0", "role": "comparator", "kind": "upstream_live", "identity": {"commit": "1" * 40}}
            ],
            "cells": [],
            "clauses": [],
            "gates": [],
            "evidence_level": "self_reported",
            "bundle_sha256": "c" * 64,
            "cell_counts": {"required": 0, "passing": 0, "not_run": 0, "not_covered": 0, "waived": 0},
            "parity_metadata": {"mode": "confirmatory", "layer_under_test": "model", "badge_min_tier": "toy"},
        }
        with pytest.raises(SchemaVersionError, match="no upgrader is registered"):
            upgrade_record_view(older_record)

        # Register the tested fixture upgrader and read + label the view
        register_schema_upgrader(0, upgrade_v0_record_fixture)
        register_record_upgrader(0, upgrade_v0_record_fixture)
        try:
            upgraded, sv_res = upgrade_record_view(older_record)
            assert sv_res.label == "upgraded from 0.5.0"
            assert upgraded["standard_version"] == STANDARD_VERSION
            assert upgraded["probe_contract_version"] == get_probe_contract_version()
            assert upgraded["schema_label"] == "upgraded from 0.5.0"
            assert upgraded["schema_upgrade"]["from_version"] == "0.5.0"

            # Also test through parity history query with an older-major report on disk
            store = tmp_path / "store"
            (store / "reports").mkdir(parents=True)
            (store / "reports" / "legacy-v0-rec.parity.report.json").write_text(
                json.dumps(older_record), encoding="utf-8"
            )
            hist = query_parity_history(tool="aminx", parity_store=store)
            assert hist["count"] == 1
            rec = hist["records"][0]
            assert rec["upgraded"] is True
            assert rec["upgraded_from"] == "0.5.0"
            assert rec["schema_label"] == "upgraded from 0.5.0"
        finally:
            unregister_schema_upgrader(0)

    def test_nc_unknown_newer_major_refused_in_history_cli_mcp_and_upgrade(
        self, tmp_path: Path
    ) -> None:
        future_record = {
            "schema_version": "parity_report.v1",
            "standard_version": "2.0.0",
            "record_id": "future-v2-rec",
            "record_sha256": "a" * 64,
        }
        with pytest.raises(SchemaVersionError, match="newer major"):
            upgrade_record_view(future_record)

        store = tmp_path / "store"
        (store / "reports").mkdir(parents=True)
        (store / "reports" / "future-v2-rec.parity.report.json").write_text(
            json.dumps(future_record), encoding="utf-8"
        )
        with pytest.raises(SchemaVersionError, match="newer major"):
            query_parity_history(parity_store=store)

        cli_res = runner.invoke(
            app,
            ["parity", "history", "--parity-store", str(store), "--json"],
        )
        assert cli_res.exit_code == 1
        err_json = json.loads(cli_res.output)
        assert err_json["ok"] is False
        assert "newer major" in err_json["error"]

        mcp_res = parity_history_tool(parity_store=str(store))
        assert mcp_res["ok"] is False
        assert mcp_res["error_code"] in (
            BathosErrorCode.PARITY_HISTORY_ERROR.value,
            BathosErrorCode.DOCUMENT_INVALID.value,
        )
        assert "newer major" in mcp_res["error"]

    def test_probe_contract_version_in_report_and_nc_badge_missing_version_pair(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)

        v1 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="ver-pair-rec",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
            run_id="run-vp-1",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
        )
        assert v1["result"]["probe_contract_version"] == CONTRACT_VERSION

        rep_path, rep = build_parity_report(
            v1["result_path"],
            decl_path=v1["decl_path"],
            parity_store=store,
            catalog_dir=cat,
        )
        assert rep["standard_version"] == STANDARD_VERSION
        assert rep["probe_contract_version"] == CONTRACT_VERSION
        assert validate_report_structure(rep) == []
        verify_report_tier_chain_in_memory(rep)

        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert f"standard `{STANDARD_VERSION}`, probe contract `{CONTRACT_VERSION}`" in md
        assert f"probe contract <code>{CONTRACT_VERSION}</code>" in html_doc

        t0 = rep["badge"]["t0"]
        t1 = rep["badge"]["t1"]
        assert f"std {STANDARD_VERSION} · probe {CONTRACT_VERSION}" in t0
        assert f"std {STANDARD_VERSION} · probe {CONTRACT_VERSION}" in t1
        assert validate_badge(t0, t1, rep) == []

        # NC: badge missing std x.y.z -> validation error
        t0_no_std = t0.replace(f"std {STANDARD_VERSION} · ", "")
        errs_no_std = validate_badge(t0_no_std, t1, rep)
        assert any("std x.y.z" in e for e in errs_no_std), errs_no_std

        # NC: badge missing version pair (probe <ver>) -> validation error
        t0_no_probe = t0.replace(f"probe {CONTRACT_VERSION} · ", "")
        t1_no_probe = t1.replace(f"probe {CONTRACT_VERSION} · ", "")
        errs_no_probe = validate_badge(t0_no_probe, t1_no_probe, rep)
        assert any("version pair token" in e for e in errs_no_probe), errs_no_probe

        # verify_report_tier_chain_in_memory rejects missing version pair
        bad_rep = json.loads(rep_path.read_text(encoding="utf-8"))
        bad_rep["badge"]["t0"] = t0_no_probe
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN"):
            verify_report_tier_chain_in_memory(bad_rep)

    def test_corrupt_store_malformed_revision_and_mcp_project_root_boundaries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.store import ParityStore

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)

        v1 = _declare_grade_register_version(
            repo=repo,
            store=store,
            cat=cat,
            record_id="hist-err-rec",
            tool_name="aminx",
            ref_id="upstream-lib",
            ref_commit="3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
            run_id="run-err-1",
            ours_vals=[1.0, 2.0],
            ref_vals=[1.0, 2.0],
        )

        # 1. Malformed @ revision ("hist-err-rec@" or "@abc" or "hist-err-rec@zzzz") raises ParityHistoryError
        for bad_rev in ("hist-err-rec@", "@abc123", "hist-err-rec@nothex"):
            with pytest.raises(ParityHistoryError, match="Malformed revision"):
                diff_parity_history(bad_rev, v1["revision"], parity_store=store)

        # 2. Corrupt blob in store raises ParityHistoryError (wrapped cleanly in MCP & CLI)
        ps = ParityStore(store)
        blob_file = ps.blob_path(v1["decl_sha"])
        saved_blob = blob_file.read_bytes()
        try:
            blob_file.write_bytes(b"not = valid [toml")
            with pytest.raises(ParityHistoryError, match="Failed reading|Malformed TOML"):
                query_parity_history(parity_store=store)
            mcp_corrupt = asyncio.run(mcp_parity_history_tool(parity_store=str(store)))
            assert mcp_corrupt["ok"] is False
            assert mcp_corrupt["error_code"] == BathosErrorCode.PARITY_HISTORY_ERROR.value
        finally:
            blob_file.write_bytes(saved_blob)

        # 3. Corrupt parity ledger raises ParityHistoryError (and MCP parity_history_error / CLI exit 1)
        ledger_files = list((store / "ledger").rglob("*.parquet")) + list((store / "ledger").glob("*.json*"))
        assert ledger_files, f"Expected ledger artifacts under {store / 'ledger'}"
        corrupt_target = ledger_files[0]
        saved_ledger = corrupt_target.read_bytes()
        try:
            corrupt_target.write_bytes(b"corrupt-ledger-bytes")
            with pytest.raises(ParityHistoryError, match="Failed reading parity ledger"):
                query_parity_history(parity_store=store)
            mcp_ledger = asyncio.run(mcp_parity_history_tool(parity_store=str(store)))
            assert mcp_ledger["ok"] is False
            assert mcp_ledger["error_code"] == BathosErrorCode.PARITY_HISTORY_ERROR.value
        finally:
            corrupt_target.write_bytes(saved_ledger)

        # 4. MCP mcp_parity_history_tool fails closed on missing project_root (invalid_param + missing_path)
        missing_root = tmp_path / "does-not-exist"
        mcp_missing = asyncio.run(mcp_parity_history_tool(project_root=str(missing_root)))
        assert mcp_missing["ok"] is False
        assert mcp_missing["error_code"] == BathosErrorCode.INVALID_PARAM.value
        assert str(missing_root) in mcp_missing.get("missing_path", "")

        # 5. MCP mcp_parity_history_tool fails closed when no store, project_root, or BTH_PARITY_STORE is given (no CWD walk)
        monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
        monkeypatch.chdir(repo)
        mcp_no_ctx = asyncio.run(mcp_parity_history_tool())
        assert mcp_no_ctx["ok"] is False
        assert mcp_no_ctx["error_code"] == BathosErrorCode.INVALID_PARAM.value
        assert "cwd" in mcp_no_ctx["error"].lower()
