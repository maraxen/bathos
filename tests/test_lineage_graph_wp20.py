"""Tests for WP20: multi-parent lineage --graph, cycle reporting, and ancestor citations."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.campaign_edges import add_run_edge
from bathos.catalog import init_catalog, write_run
from bathos.cite import format_citation
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.mcp import (
    cite_run_tool,
    lineage_prov_tool,
    mcp_cite_run_tool,
    mcp_lineage_prov_tool,
)
from bathos.query import lineage
from bathos.schema import Run


def _make_run(
    run_id: str,
    idx: int,
    *,
    parent_run_id: str = "",
    sidecar_sha256: str = "",
    declaration_blob_sha256: str | None = None,
    env_blob_sha256: str | None = None,
) -> Run:
    base = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    return Run(
        id=run_id,
        project_slug="wp20_proj",
        command=f"uv run python step_{idx}.py",
        argv=["uv", "run", "python", f"step_{idx}.py"],
        git_hash=f"gitsha_{idx:04d}",
        git_branch="main",
        git_dirty=False,
        timestamp=base + timedelta(minutes=idx),
        status="completed",
        exit_code=0,
        outcome="pass",
        parent_run_id=parent_run_id,
        sidecar_sha256=sidecar_sha256,
        declaration_blob_sha256=declaration_blob_sha256,
        env_blob_sha256=env_blob_sha256,
    )


@pytest.fixture
def multiparent_catalog(tmp_path: Path) -> tuple[Path, dict[str, Run]]:
    """Create a DAG: child has 2 parents (p1 via parent_run_id, p2 via run_edges); p1 has grandparent gp."""
    cat = tmp_path / "catalog"
    init_catalog(cat)

    gp = _make_run(
        "00000001-0000-0000-0000-000000000001",
        1,
        sidecar_sha256="a" * 64,
        declaration_blob_sha256="1" * 64,
        env_blob_sha256="e1" + "0" * 62,
    )
    p1 = _make_run(
        "00000002-0000-0000-0000-000000000002",
        2,
        parent_run_id=gp.id,
        sidecar_sha256="b" * 64,
        declaration_blob_sha256="2" * 64,
        env_blob_sha256="e2" + "0" * 62,
    )
    p2 = _make_run(
        "00000003-0000-0000-0000-000000000003",
        3,
        sidecar_sha256="c" * 64,
        declaration_blob_sha256="3" * 64,
        env_blob_sha256="e3" + "0" * 62,
    )
    child = _make_run(
        "00000004-0000-0000-0000-000000000004",
        4,
        parent_run_id=p1.id,
        sidecar_sha256="d" * 64,
        declaration_blob_sha256="4" * 64,
        env_blob_sha256="e4" + "0" * 62,
    )
    for r in (gp, p1, p2, child):
        write_run(r, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        add_run_edge(db, child.id, p2.id, catalog_dir=cat)
        db.commit()
    finally:
        db.close()

    return cat, {"gp": gp, "p1": p1, "p2": p2, "child": child}


def test_lineage_graph_includes_two_parents_and_grandparent(multiparent_catalog):
    """Run with 2 parents and a grandparent shows all 3 ancestors in lineage_graph & lineage --graph."""
    from bathos.query import lineage_graph

    cat, runs = multiparent_catalog
    child = runs["child"]
    res = lineage_graph(child.id, cat)

    ids = {r.id for r in res.runs}
    assert ids == {runs["gp"].id, runs["p1"].id, runs["p2"].id, child.id}
    assert res.cycle_detected is False
    assert res.cycles == []
    assert set(res.parent_edges[child.id]) == {runs["p1"].id, runs["p2"].id}
    assert set(res.parent_edges[runs["p1"].id]) == {runs["gp"].id}

    tool_res = lineage_prov_tool(child.id, catalog_dir=str(cat), graph=True)
    prov = tool_res["prov"]
    assert len(prov["entity"]) == 4
    derived_pairs = {
        (v["prov:generatedEntity"], v["prov:usedEntity"])
        for v in prov["wasDerivedFrom"].values()
    }
    assert (f"bth:run_{child.id[:8]}", f"bth:run_{runs['p1'].id[:8]}") in derived_pairs
    assert (f"bth:run_{child.id[:8]}", f"bth:run_{runs['p2'].id[:8]}") in derived_pairs
    assert (f"bth:run_{runs['p1'].id[:8]}", f"bth:run_{runs['gp'].id[:8]}") in derived_pairs
    assert tool_res["cycle_detected"] is False
    assert len(tool_res["graph"]["nodes"]) == 4


def test_lineage_graph_cli_and_mcp_wiring(multiparent_catalog, capsys):
    """CLI `bth lineage --graph` and MCP `mcp_lineage_prov_tool(..., graph=True)` expose full DAG."""
    cat, runs = multiparent_catalog
    child = runs["child"]

    mcp_res = asyncio.run(mcp_lineage_prov_tool(child.id, catalog_dir=str(cat), graph=True))
    assert len(mcp_res["prov"]["entity"]) == 4
    assert mcp_res["cycle_detected"] is False

    app(["lineage", child.id, "--catalog-dir", str(cat), "--graph"])
    out = json.loads(capsys.readouterr().out)
    assert len(out["prov"]["entity"]) == 4
    assert out["cycle_detected"] is False


def test_nc_single_parent_lineage_unchanged(multiparent_catalog):
    """NC: single-parent `bth lineage` output (without --graph) remains strictly unchanged."""
    cat, runs = multiparent_catalog
    child = runs["child"]

    # query.lineage() still follows single parent_run_id only: gp -> p1 -> child
    single_chain = lineage(child.id, cat)
    assert [r.id for r in single_chain] == [runs["gp"].id, runs["p1"].id, child.id]

    tool_res = lineage_prov_tool(child.id, catalog_dir=str(cat))
    assert "graph" not in tool_res
    assert "cycle_detected" not in tool_res
    assert len(tool_res["prov"]["entity"]) == 3
    assert len(tool_res["prov"]["wasDerivedFrom"]) == 2


def test_nc_cyclic_edge_set_terminates_and_reports_cycle(tmp_path: Path):
    """NC: cyclic edge set in storage terminates cleanly and reports the cycle."""
    from bathos.query import lineage_graph

    cat = tmp_path / "catalog"
    init_catalog(cat)
    r1 = _make_run("11111111-0000-0000-0000-000000000001", 1)
    r2 = _make_run("22222222-0000-0000-0000-000000000002", 2)
    r3 = _make_run("33333333-0000-0000-0000-000000000003", 3)
    for r in (r1, r2, r3):
        write_run(r, cat)
    compact(cat)

    # Inject cycle r3 -> r2 -> r1 -> r3 directly in storage bypassing add_run_edge guard
    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        db.execute(
            "INSERT INTO run_edges (child_run_id, parent_run_id) VALUES (?, ?), (?, ?), (?, ?)",
            [r3.id, r2.id, r2.id, r1.id, r1.id, r3.id],
        )
        db.commit()
    finally:
        db.close()

    res = lineage_graph(r3.id, cat)
    assert res.cycle_detected is True
    assert len(res.cycles) >= 1
    flat = [node for cyc in res.cycles for node in cyc]
    assert r3.id in flat and r1.id in flat

    tool_res = lineage_prov_tool(r3.id, catalog_dir=str(cat), graph=True)
    assert tool_res["cycle_detected"] is True
    assert len(tool_res["cycles"]) >= 1


def test_cite_lists_all_ancestors_sidecar_and_env_shas(multiparent_catalog):
    """`bth cite` traverses all ancestors via run_edges + parent_run_id and lists sidecar & env SHAs."""
    cat, runs = multiparent_catalog
    child = runs["child"]

    md_res = cite_run_tool(child.id, catalog_dir=str(cat), format="markdown", workspace_root="")
    md_text = md_res["citation"]
    for key in ("gp", "p1", "p2"):
        anc = runs[key]
        assert anc.id in md_text
        assert anc.sidecar_sha256 in md_text
        assert anc.declaration_blob_sha256 in md_text
        assert anc.env_blob_sha256 in md_text

    json_res = asyncio.run(
        mcp_cite_run_tool(child.id, catalog_dir=str(cat), format="json", workspace_root="")
    )
    cited = json.loads(json_res["citation"])
    assert len(cited["ancestors"]) == 3
    by_id = {a["run_id"]: a for a in cited["ancestors"]}
    for key in ("gp", "p1", "p2"):
        anc = runs[key]
        assert by_id[anc.id]["sidecar_sha256"] == anc.sidecar_sha256
        assert by_id[anc.id]["declaration_blob_sha256"] == anc.declaration_blob_sha256
        assert by_id[anc.id]["env_blob_sha256"] == anc.env_blob_sha256

    # Direct format_citation without catalog_dir/ancestors stays backward-compatible
    plain = format_citation(child, fmt="json")
    assert "ancestors" not in json.loads(plain)
