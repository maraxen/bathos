"""Tests for SHA-verified scope-premise lineage propagation, diamond merges, and readouts (#3711)."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from rich.console import Console

from bathos.campaign_edges import add_run_edge
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.mcp import get_run_tool, mcp_get_run_tool, mcp_run_premises_tool, run_premises_tool
from bathos.premises import (
    check_campaign_premise_sensitivity,
    effective_premises,
    effective_premises_for_runs,
    summarize_campaign_premises,
)
from bathos.rich_fmt import render_run_detail
from bathos.schema import Run
from bathos.sidecar import parse_sidecar, snapshot_sidecar_file
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _write_sidecar(path: Path, body: str) -> tuple[Path, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = textwrap.dedent(body).lstrip()
    path.write_text(content, encoding="utf-8")
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return path, sha


def _make_run(
    run_id: str,
    *,
    sidecar_path: Path | str = "",
    sidecar_sha256: str = "",
    parent_run_id: str = "",
    project_slug: str = "linproj",
    status: str = "completed",
    outcome: str = "pass",
    campaign_id: str = "",
    offset_s: int = 0,
    claim_discriminates: list[str] | None = None,
) -> Run:
    return Run(
        id=run_id,
        project_slug=project_slug,
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="deadbeef",
        git_branch="main",
        git_dirty=False,
        timestamp=datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=offset_s),
        status=status,
        exit_code=0 if status == "completed" else 1,
        outcome=outcome,
        sidecar_path=str(sidecar_path),
        sidecar_sha256=sidecar_sha256,
        parent_run_id=parent_run_id,
        campaign_id=campaign_id,
        claim_discriminates=json.dumps(claim_discriminates or []),
    )


def _base_exp_toml(extra: str = "") -> str:
    return (
        '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
        'claim_discriminates = ["H1"]\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
        f"{extra}\n"
    )


def test_lineage_inheritance_via_parent_run_id_and_run_edges(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    p_sc, p_sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "parent.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "temp_cap"
            exclusion = "Excluded T > 400K"
            reason = "Thermostat diverges"
            consequence = "Claim restricted to T <= 400K"
            decided_by = "agent_default"
            sensitivity_check = "not run"
            """
        ),
    )
    e_sc, e_sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "edge_parent.bth.toml",
        _base_exp_toml(
            """
            [premises.solvent_scope]
            scope_restriction = "Aqueous solvent only"
            reason = "Owner scoped initial sweep"
            consequence = "Does not cover organic solvents"
            decided_by = "owner_ruling"
            quote = "Restrict to water first."
            date = "2026-11-29"
            """
        ),
    )
    c_sc, c_sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "child.bth.toml",
        _base_exp_toml(),
    )

    r_p = _make_run("run-parent-1", sidecar_path=p_sc, sidecar_sha256=p_sha, offset_s=1)
    r_e = _make_run("run-edge-parent-1", sidecar_path=e_sc, sidecar_sha256=e_sha, offset_s=2)
    r_c = _make_run(
        "run-child-1",
        sidecar_path=c_sc,
        sidecar_sha256=c_sha,
        parent_run_id=r_p.id,
        offset_s=3,
    )
    for r in (r_p, r_e, r_c):
        write_run(r, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        add_run_edge(db, r_c.id, r_e.id, catalog_dir=cat)
        eff_c = effective_premises(r_c.id, db=db, catalog_dir=cat, workspace_root=tmp_path)
        eff_p = effective_premises(r_p.id, db=db, catalog_dir=cat, workspace_root=tmp_path)
    finally:
        db.close()

    # Ancestor P is never retroactively mutated by C
    assert len(eff_p) == 1
    assert eff_p[0].id == "temp_cap"
    assert eff_p[0].inherited is False

    by_id = {p.id: p for p in eff_c}
    assert set(by_id) == {"temp_cap", "solvent_scope"}
    assert by_id["temp_cap"].inherited is True
    assert by_id["temp_cap"].origin_run_id == r_p.id
    assert by_id["temp_cap"].effective_status == "agent_default"
    assert by_id["temp_cap"].sensitivity_check == "not run"

    assert by_id["solvent_scope"].inherited is True
    assert by_id["solvent_scope"].origin_run_id == r_e.id
    assert by_id["solvent_scope"].effective_status == "owner_ruling"
    assert r_e.id in by_id["solvent_scope"].via_parents


def test_frozen_snapshot_precedence_and_sha_mismatch_fail_closed(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    p_sc, p_sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "frozen.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "orig_exclusion"
            exclusion = "Excluded ligand class B"
            reason = "Unparametrized"
            consequence = "Applies only to class A"
            decided_by = "agent_default"
            sensitivity_check = "not run"
            """
        ),
    )
    r_snap = _make_run("run-snap-1", sidecar_path=p_sc, sidecar_sha256=p_sha, offset_s=1)
    p2_sc, p2_sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "nosnap.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "nosnap_exclusion"
            exclusion = "Excluded ligand class C"
            reason = "Unparametrized"
            consequence = "Applies only to class A"
            decided_by = "agent_default"
            """
        ),
    )
    r_nosnap = _make_run("run-nosnap-1", sidecar_path=p2_sc, sidecar_sha256=p2_sha, offset_s=2)
    write_run(r_snap, cat)
    write_run(r_nosnap, cat)
    snapshot_sidecar_file(p_sc, cat, sha256=p_sha, run_id=r_snap.id)
    compact(cat)

    # Mutate live files on disk after runs completed!
    _write_sidecar(
        p_sc,
        _base_exp_toml(
            """
            [[premises]]
            id = "laundered"
            exclusion = "Excluded ligand class B"
            reason = "Owner approved later"
            consequence = "None"
            decided_by = "owner_ruling"
            quote = "Backdated"
            date = "2026-11-30"
            """
        ),
    )
    _write_sidecar(p2_sc, _base_exp_toml())

    # Snapshot-backed run preserves frozen original premise
    eff_snap = effective_premises(r_snap.id, catalog_dir=cat, workspace_root=tmp_path)
    assert [p.id for p in eff_snap] == ["orig_exclusion"]
    assert eff_snap[0].effective_status == "agent_default"
    assert eff_snap[0].sensitivity_check == "not run"

    # Run without snapshot/run.started fails closed on SHA mismatch
    eff_nosnap = effective_premises(r_nosnap.id, catalog_dir=cat, workspace_root=tmp_path)
    assert len(eff_nosnap) == 1
    assert eff_nosnap[0].error_code == "unresolvable_ancestor_sidecar"


def test_pinned_git_ref_recovers_sidecar_on_disk_mutation(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    sc_path, sha = _write_sidecar(
        tmp_path / "scripts" / "experiments" / "pinned.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "pinned_p"
            scope_restriction = "Single seed pilot"
            reason = "Pilot cost"
            consequence = "Variance unknown"
            decided_by = "agent_default"
            """
        ),
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "update-ref", "refs/bathos/runs/run-git-pinned-1", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Mutate live disk file without snapshotting to catalog
    _write_sidecar(sc_path, _base_exp_toml())

    cat = tmp_path / "catalog"
    init_catalog(cat)
    write_run(
        _make_run("run-git-pinned-1", sidecar_path=sc_path, sidecar_sha256=sha),
        cat,
    )
    compact(cat)

    eff = effective_premises("run-git-pinned-1", catalog_dir=cat, workspace_root=tmp_path)
    assert [p.id for p in eff] == ["pinned_p"]
    assert eff[0].effective_status == "agent_default"


def test_diamond_dag_weakest_link_merge_descendant_resolution_and_conflict(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    # G declares nothing; P1 & P2 independently declare same normalized premise (weakest-link)
    g_sc, g_sha = _write_sidecar(tmp_path / "g.bth.toml", _base_exp_toml())
    p1_sc, p1_sha = _write_sidecar(
        tmp_path / "p1.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "cutoff_cap"
            exclusion = "  Excluded   atoms   > 500 "
            reason = "Memory limit"
            consequence = "Large complexes omitted"
            decided_by = "agent_default"
            sensitivity_check = "not run"
            """
        ),
    )
    p2_sc, p2_sha = _write_sidecar(
        tmp_path / "p2.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "cutoff_cap"
            exclusion = "excluded atoms > 500"
            reason = "Owner scoped small proteins"
            consequence = "Large complexes omitted"
            decided_by = "owner_ruling"
            quote = "Cap at 500 atoms."
            date = "2026-11-30"
            """
        ),
    )
    c_sc, c_sha = _write_sidecar(tmp_path / "c.bth.toml", _base_exp_toml())
    c_resolved_sc, c_resolved_sha = _write_sidecar(
        tmp_path / "c_resolved.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "cutoff_cap"
            exclusion = "excluded atoms > 500"
            reason = "Owner confirmed scope"
            consequence = "Large complexes omitted"
            decided_by = "owner_ruling"
            quote = "Verified on 1000-atom subset."
            date = "2026-11-30"
            sensitivity_check = "run-sens-ok"
            """
        ),
    )
    c_conflict_sc, c_conflict_sha = _write_sidecar(
        tmp_path / "c_conflict.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "cutoff_cap"
            exclusion = "excluded atoms > 200"
            reason = "Tightened locally"
            consequence = "Even smaller complexes"
            decided_by = "owner_ruling"
            quote = "Cap at 200."
            date = "2026-11-30"
            """
        ),
    )
    sens_sc, sens_sha = _write_sidecar(tmp_path / "sens.bth.toml", _base_exp_toml())

    runs = [
        _make_run("run-g", sidecar_path=g_sc, sidecar_sha256=g_sha, offset_s=1),
        _make_run("run-p1", sidecar_path=p1_sc, sidecar_sha256=p1_sha, parent_run_id="run-g", offset_s=2),
        _make_run("run-p2", sidecar_path=p2_sc, sidecar_sha256=p2_sha, parent_run_id="run-g", offset_s=3),
        _make_run("run-c", sidecar_path=c_sc, sidecar_sha256=c_sha, parent_run_id="run-p1", offset_s=4),
        _make_run("run-c-res", sidecar_path=c_resolved_sc, sidecar_sha256=c_resolved_sha, parent_run_id="run-p1", offset_s=5),
        _make_run("run-c-conf", sidecar_path=c_conflict_sc, sidecar_sha256=c_conflict_sha, parent_run_id="run-p1", offset_s=6),
        _make_run("run-sens-ok", sidecar_path=sens_sc, sidecar_sha256=sens_sha, offset_s=7),
    ]
    for r in runs:
        write_run(r, cat)
    compact(cat)

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        add_run_edge(db, "run-c", "run-p2", catalog_dir=cat)
        add_run_edge(db, "run-c-res", "run-p2", catalog_dir=cat)
        add_run_edge(db, "run-c-conf", "run-p2", catalog_dir=cat)

        # Conservative weakest-link across independent siblings P1 and P2
        eff_c = effective_premises("run-c", db=db, catalog_dir=cat, workspace_root=tmp_path)
        assert len(eff_c) == 1
        assert eff_c[0].effective_decided_by == "agent_default"
        assert eff_c[0].effective_status == "agent_default"
        assert eff_c[0].sensitivity_check == "not run"
        assert eff_c[0].origin_run_ids == ("run-p1", "run-p2")
        assert eff_c[0].conflict is False
        assert len(eff_c[0].lineage_history) == 2

        # Strict descendant C resolves earlier agent_default / not run
        eff_res = effective_premises("run-c-res", db=db, catalog_dir=cat, workspace_root=tmp_path)
        assert len(eff_res) == 1
        assert eff_res[0].effective_status == "owner_ruling"
        assert eff_res[0].sensitivity_check == "run-sens-ok"
        assert eff_res[0].inherited is True
        assert len(eff_res[0].lineage_history) == 3

        # Changed normalized exclusion under same ID retains both with conflict=True
        eff_conf = effective_premises("run-c-conf", db=db, catalog_dir=cat, workspace_root=tmp_path)
        assert len(eff_conf) == 2
        assert all(p.conflict for p in eff_conf)
        assert all(p.error_code == "premise_lineage_conflict" for p in eff_conf)
    finally:
        db.close()


def test_cross_run_assumes_premises_conditional_and_cycle_detection(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)

    p_sc, p_sha = _write_sidecar(
        tmp_path / "p_cyc.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "A"
            scope_restriction = "Scope A"
            reason = "r"
            consequence = "c"
            decided_by = "agent_default"
            assumes_premises = ["B"]

            [[premises]]
            id = "B"
            scope_restriction = "Scope B"
            reason = "r"
            consequence = "c"
            decided_by = "agent_default"
            """
        ),
    )
    c_cond_sc, c_cond_sha = _write_sidecar(
        tmp_path / "c_cond.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "X"
            scope_restriction = "Scope X"
            reason = "r"
            consequence = "c"
            decided_by = "owner_ruling"
            quote = "Assuming B holds."
            date = "2026-11-30"
            assumes_premises = ["B"]
            """
        ),
    )
    c_cyc_sc, c_cyc_sha = _write_sidecar(
        tmp_path / "c_cyc.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "B"
            scope_restriction = "Scope B"
            reason = "r"
            consequence = "c"
            decided_by = "agent_default"
            assumes_premises = ["A"]
            """
        ),
    )

    write_run(_make_run("run-p-cyc", sidecar_path=p_sc, sidecar_sha256=p_sha, offset_s=1), cat)
    write_run(
        _make_run(
            "run-c-cond",
            sidecar_path=c_cond_sc,
            sidecar_sha256=c_cond_sha,
            parent_run_id="run-p-cyc",
            offset_s=2,
        ),
        cat,
    )
    write_run(
        _make_run(
            "run-c-cyc",
            sidecar_path=c_cyc_sc,
            sidecar_sha256=c_cyc_sha,
            parent_run_id="run-p-cyc",
            offset_s=3,
        ),
        cat,
    )
    compact(cat)

    # Conditional owner ruling when assuming upstream agent_default B
    eff_cond = {
        p.id: p for p in effective_premises("run-c-cond", catalog_dir=cat, workspace_root=tmp_path)
    }
    assert eff_cond["X"].effective_status == "conditional_owner_ruling"
    assert "B" in eff_cond["X"].transitive_non_owner_deps
    assert eff_cond["B"].effective_status == "agent_default"  # never promoted!

    # Cross-run cycle A -> B (parent) and B -> A (child)
    eff_cyc = {
        p.id: p for p in effective_premises("run-c-cyc", catalog_dir=cat, workspace_root=tmp_path)
    }
    assert eff_cyc["A"].error_code == "premise_assumes_cycle"
    assert eff_cyc["B"].error_code == "premise_assumes_cycle"
    assert eff_cyc["A"].effective_status == "unverified"
    assert eff_cyc["B"].effective_status == "unverified"


def test_show_run_premises_cli_mcp_and_render_run_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

    p_sc, p_sha = _write_sidecar(
        tmp_path / "p.bth.toml",
        _base_exp_toml(
            """
            [[premises]]
            id = "low_temp_only"
            exclusion = "Excluded T > 350K"
            reason = "Denaturation"
            consequence = "Restricted to T <= 350K"
            decided_by = "agent_default"
            sensitivity_check = "not run"
            """
        ),
    )
    c_sc, c_sha = _write_sidecar(tmp_path / "c.bth.toml", _base_exp_toml())
    r_p = _make_run("run-parent-show-1", sidecar_path=p_sc, sidecar_sha256=p_sha, offset_s=1)
    r_c = _make_run(
        "run-child-show-1",
        sidecar_path=c_sc,
        sidecar_sha256=c_sha,
        parent_run_id=r_p.id,
        offset_s=2,
    )
    write_run(r_p, cat)
    write_run(r_c, cat)
    compact(cat)

    show_payload = get_run_tool(run_id=r_c.id, catalog_dir=str(cat), project_root=str(tmp_path))
    assert len(show_payload["effective_premises"]) == 1
    assert show_payload["effective_premises"][0]["id"] == "low_temp_only"
    assert show_payload["effective_premises"][0]["inherited"] is True
    assert show_payload["scope_premise_summary"]["unrun_sensitivity_count"] == 1

    import asyncio

    mcp_show = asyncio.run(
        mcp_get_run_tool(run_id=r_c.id, catalog_dir=str(cat), project_root=str(tmp_path))
    )
    assert mcp_show["effective_premises"][0]["id"] == "low_temp_only"

    rp_tool = run_premises_tool(run_id=r_c.id, catalog_dir=str(cat), project_root=str(tmp_path))
    assert rp_tool["ok"] is True
    assert rp_tool["run_id"] == r_c.id
    assert rp_tool["premises"][0]["id"] == "low_temp_only"
    assert rp_tool["summary"]["inherited_count"] == 1

    mcp_rp = asyncio.run(
        mcp_run_premises_tool(run_id=r_c.id, catalog_dir=str(cat), project_root=str(tmp_path))
    )
    assert mcp_rp["ok"] is True
    assert mcp_rp["premises"][0]["id"] == "low_temp_only"

    cli_res = runner.invoke(
        app,
        ["run-premises", "--run-id", r_c.id, "--catalog-dir", str(cat), "--project-root", str(tmp_path)],
    )
    assert cli_res.exit_code == 0, cli_res.output
    cli_json = json.loads(cli_res.output)
    assert cli_json["run_id"] == r_c.id
    assert cli_json["premises"][0]["id"] == "low_temp_only"

    buf = io.StringIO()
    render_run_detail(
        r_c,
        console=Console(file=buf, force_terminal=False, width=160),
        catalog_dir=cat,
        workspace_root=tmp_path,
    )
    rendered = buf.getvalue()
    assert "Scope Premises (Effective)" in rendered
    assert "low_temp_only" in rendered
    assert "inherited from run-pare" in rendered
    assert "not run" in rendered

    batch = effective_premises_for_runs(
        [r_p.id, r_c.id], catalog_dir=cat, workspace_root=tmp_path
    )
    assert len(batch[r_p.id]) == 1
    assert len(batch[r_c.id]) == 1

    summary = summarize_campaign_premises([r_p.id, r_c.id], catalog_dir=cat, workspace_root=tmp_path)
    assert summary["total_premises"] == 1
    assert summary["non_owner_ruling_count"] == 1
    assert summary["unrun_sensitivity_count"] == 1
    assert summary["premises"][0]["affected_run_ids"] == [r_c.id, r_p.id]

    # Silence unused import warning check if any
    assert parse_sidecar(p_sc).premises[0].id == "low_temp_only"
    assert check_campaign_premise_sensitivity is not None
