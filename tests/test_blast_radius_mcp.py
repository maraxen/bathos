"""Blast-radius MCP tool tests (backlog #4551).

Calls the plain (pre-decorator) tool functions directly -- same convention as
tests/test_trust_ledger_mcp.py.
"""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from bathos.catalog import init_catalog, write_run
from bathos.schema import Run


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init"], r)
    _git(["config", "user.email", "test@example.com"], r)
    _git(["config", "user.name", "Test"], r)
    (r / "foo.py").write_text("a = 1\n")
    _git(["add", "foo.py"], r)
    _git(["commit", "-m", "initial"], r)
    return r


@pytest.fixture
def catalog_dir(tmp_path):
    cat = tmp_path / "catalog"
    init_catalog(cat)
    return cat


def _catalogued(run_id: str, catalog_dir) -> None:
    """`clear` and `blast-status` refuse a run id that is not in the catalog."""
    write_run(
        Run(
            id=run_id,
            project_slug="p",
            command="x.py",
            argv=["x.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
        ),
        catalog_dir,
    )


def test_assess_tool_flags_matching_run(repo, catalog_dir):
    from bathos.mcp import blast_radius_assess_tool

    pre_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    run = Run(
        project_slug="p", command="foo.py", argv=["foo.py"],
        git_hash=pre_sha, git_branch="main", git_dirty=False,
    )
    write_run(run, catalog_dir)

    (repo / "foo.py").write_text("a = 2\n")
    _git(["add", "foo.py"], repo)
    _git(["commit", "-m", "fix"], repo)
    fix_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    result = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir), project_root=str(repo), commit=fix_sha
    )

    assert "error" not in result
    assert result["flagged_count"] == 1
    assert len(result["affected"]) == 1


def test_assess_tool_requires_exactly_one_anchor(catalog_dir, repo):
    from bathos.mcp import blast_radius_assess_tool

    result = blast_radius_assess_tool(catalog_dir=str(catalog_dir), project_root=str(repo))
    assert "error" in result


def test_clear_tool_requires_reason(catalog_dir):
    from bathos.mcp import blast_radius_clear_tool

    result = blast_radius_clear_tool(
        catalog_dir=str(catalog_dir), entity_type="run", entity_id="run-x", reason=""
    )
    assert "error" in result


def test_status_tool_returns_clean_by_default(catalog_dir):
    from bathos.mcp import get_blast_radius_status_tool

    _catalogued("never-flagged", catalog_dir)
    result = get_blast_radius_status_tool(
        catalog_dir=str(catalog_dir), entity_type="run", entity_id="never-flagged"
    )
    assert result["status"] == "clean"


def test_assess_tool_dependency_anchor_and_campaign_propagation(repo, catalog_dir):
    from bathos.campaigns import add_run_to_campaign, connect_catalog_db, create_campaign
    from bathos.checker import hash_dependency_lock
    from bathos.compact import compact as compact_catalog
    from bathos.mcp import blast_radius_assess_tool

    (repo / "uv.lock").write_text("old\n")
    old_hash = hash_dependency_lock(repo)
    run = Run(
        project_slug="p", command="foo.py", argv=["foo.py"], git_hash="abc",
        git_branch="main", git_dirty=False, dependency_lock_sha256=old_hash,
    )
    write_run(run, catalog_dir)
    compact_catalog(catalog_dir)
    db = connect_catalog_db(catalog_dir, read_only=False)
    campaign = create_campaign(db, "camp-mcp", "p", "exploration", catalog_dir=catalog_dir)
    add_run_to_campaign(db, campaign.id, run.id, catalog_dir=catalog_dir)
    db.close()

    (repo / "uv.lock").write_text("new\n")

    result = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir), project_root=str(repo), dependency=True
    )

    assert "error" not in result
    assert result["anchor_kind"] == "dependency"
    assert result["flagged_count"] == 1
    assert result["campaign_flagged_count"] == 1


def test_status_tool_reports_unverifiable_and_surfaces_db_errors(catalog_dir, tmp_path):
    import duckdb

    from bathos.blast_radius import BlastRadiusRecord, append_ledger_record
    from bathos.index import init_index_schema
    from bathos.mcp import get_blast_radius_status_tool

    # 1. Legacy catalog with an 'unverifiable' ledger entry -> must report 'unverifiable'
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="campaign",
            entity_id="camp-unv",
            to_state="unverifiable",
            reason="DIRTY_RUN",
        ),
        catalog_dir,
    )
    res = get_blast_radius_status_tool(
        catalog_dir=str(catalog_dir), entity_type="campaign", entity_id="camp-unv"
    )
    assert "error" not in res
    assert res["status"] == "unverifiable"

    # 2. Log-mode catalog with 'unverifiable' in index.db -> must report 'unverifiable'
    log_cat = tmp_path / "log_catalog"
    log_cat.mkdir()
    (log_cat / "cutover.json").write_text('{"mode": "log"}\n')
    con = duckdb.connect(str(log_cat / "index.db"))
    try:
        init_index_schema(con)
        con.execute(
            "INSERT INTO blast_radius_ledger "
            "(id, entity_type, entity_id, from_state, to_state, amended_at) "
            "VALUES ('id-unv', 'run', 'run-log-unv', 'clean', 'unverifiable', "
            "'2026-11-01T00:00:00+00:00')"
        )
    finally:
        con.close()
    res_log = get_blast_radius_status_tool(
        catalog_dir=str(log_cat), entity_type="run", entity_id="run-log-unv"
    )
    assert "error" not in res_log
    assert res_log["status"] == "unverifiable"

    # 3. Corrupt DB -> must surface explicit error and never return 'clean'
    corrupt_cat = tmp_path / "corrupt_catalog"
    corrupt_cat.mkdir()
    (corrupt_cat / "bathos.db").write_bytes(b"corrupt db bytes")
    res_err = get_blast_radius_status_tool(
        catalog_dir=str(corrupt_cat), entity_type="run", entity_id="run-any"
    )
    assert "error" in res_err
    assert res_err["status"] != "clean"
    assert res_err["status"] == "unknown"


def test_assess_tool_noncode_anchors_pep440_where_and_clear_audit_fields(
    repo, catalog_dir, tmp_path, monkeypatch
):
    from bathos.mcp import (
        blast_radius_assess_tool,
        blast_radius_clear_tool,
        mcp_blast_radius_assess_tool,
        mcp_blast_radius_clear_tool,
    )
    from bathos.mcp_auth import get_or_create_token

    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
    token = get_or_create_token()

    sc_dir = repo / "scripts" / "experiments"
    sc_dir.mkdir(parents=True)
    (sc_dir / "exp_mcp.bth.toml").write_text('[experiment]\nhypothesis = "h"\n')

    r_hit = Run(
        project_slug="p",
        command="python scripts/experiments/exp_mcp.py --data data/bad.parquet",
        argv=["python", "scripts/experiments/exp_mcp.py", "--data", "data/bad.parquet"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        sidecar_path="scripts/experiments/exp_mcp.bth.toml",
        dependency_provenance=json.dumps({"aminx_version": "0.5.4"}),
        metadata=json.dumps({"parity_regime": {"multichain": True}}),
    )
    r_miss = Run(
        project_slug="p",
        command="python clean.py",
        argv=["python", "clean.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        dependency_provenance=json.dumps({"aminx_version": "0.5.4"}),
        metadata=json.dumps({"parity_regime": {"multichain": False}}),
    )
    write_run(r_hit, catalog_dir)
    write_run(r_miss, catalog_dir)

    # 7-anchor exclusivity & verbatim where="" check
    err_multi = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir),
        project_root=str(repo),
        sidecar="scripts/experiments/exp_mcp.bth.toml",
        instrument="aminx<0.5.6",
    )
    assert "error" in err_multi

    err_empty_where = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir),
        project_root=str(repo),
        instrument="aminx<0.5.6",
        where="",
        flag=False,
    )
    assert "error" in err_empty_where

    err_non_inst_where = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir),
        project_root=str(repo),
        sidecar="scripts/experiments/exp_mcp.bth.toml",
        where="true",
        flag=False,
    )
    assert "error" in err_non_inst_where

    # sidecar & input_artifact anchors via blast_radius_assess_tool
    res_sc = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir),
        project_root=str(repo),
        sidecar="scripts/experiments/exp_mcp.bth.toml",
        flag=False,
    )
    assert "error" not in res_sc
    assert [m["run_id"] for m in res_sc["affected"]] == [r_hit.id]

    res_art = blast_radius_assess_tool(
        catalog_dir=str(catalog_dir),
        project_root=str(repo),
        input_artifact="data/bad.parquet",
        flag=False,
    )
    assert "error" not in res_art
    assert [m["run_id"] for m in res_art["affected"]] == [r_hit.id]

    # Async MCP wrapper forwards instrument + where cleanly
    res_inst = asyncio.run(
        mcp_blast_radius_assess_tool(
            catalog_dir=str(catalog_dir),
            project_root=str(repo),
            instrument="aminx<0.5.6",
            where="parity_regime.multichain = true",
            flag=True,
            token=token,
        )
    )
    assert res_inst["ok"] is True
    assert res_inst["anchor_value"] == "aminx<0.5.6 [where: parity_regime.multichain = true]"
    assert [m["run_id"] for m in res_inst["affected"]] == [r_hit.id]
    assert res_inst["flagged_count"] == 1

    # Sync + async clear tools forward anchor_kind and anchor_value
    cleared_sync = blast_radius_clear_tool(
        catalog_dir=str(catalog_dir),
        entity_type="run",
        entity_id=r_hit.id,
        reason="verified clean",
        anchor_kind="instrument",
        anchor_value=res_inst["anchor_value"],
    )
    assert cleared_sync["to_state"] == "cleared"
    assert cleared_sync["anchor_kind"] == "instrument"
    assert cleared_sync["anchor_value"] == res_inst["anchor_value"]

    cleared_mcp = asyncio.run(
        mcp_blast_radius_clear_tool(
            catalog_dir=str(catalog_dir),
            entity_type="run",
            entity_id=r_hit.id,
            reason="exempt r1",
            anchor_kind="dependency_range",
            anchor_value="AMINX-2026-001@r1",
            token=token,
        )
    )
    assert cleared_mcp["ok"] is True
    assert cleared_mcp["anchor_kind"] == "dependency_range"
    assert cleared_mcp["anchor_value"] == "AMINX-2026-001@r1"
