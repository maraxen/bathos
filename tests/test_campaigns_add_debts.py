"""Tests for #2841: bth campaign add resolution, token independence, and MCP posture."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from bathos import mcp_auth
from bathos.campaigns import create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_campaign_add_tool
from bathos.mcp_auth import get_or_create_token
from bathos.runlog.emit import emit_event, run_event_data
from bathos.runlog.ingest import run_ingest
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner


def _make_run(run_id: str, project_slug: str = "tev_design") -> Run:
    return Run(
        id=run_id,
        project_slug=project_slug,
        command=f"python {run_id}.py",
        argv=["python", f"{run_id}.py"],
        git_hash="deadbeef",
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.now(UTC),
        status="completed",
        exit_code=0,
    )


def _setup_log_mode_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws = tmp_path / "tev_design"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / ".bth.toml").write_text('[project]\nslug = "tev_design"\n')
    assign_project_id(ws)
    register_main_root(ws)
    (ws / ".gitignore").write_text("/.bth/log/\n")

    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir()
    cutover_marker_path(cat_dir).write_text(
        json.dumps({"at": "2020-01-01T00:00:00Z", "bathos": "test", "attempt": "t", "segments": []})
    )
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    return ws, cat_dir


def test_cli_campaign_add_works_without_mcp_token_in_legacy_and_swapped_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2841: bth campaign add works without ~/.bth/mcp_token and resolves <campaign_id> <run_id>."""
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    run_a = _make_run("run-legacy-1", "tev_design")
    run_b = _make_run("run-legacy-2", "tev_design")
    write_run(run_a, cat_dir)
    write_run(run_b, cat_dir)
    compact(cat_dir)

    db = duckdb.connect(str(cat_dir / "bathos.db"))
    try:
        camp = create_campaign(
            db, name="tev-camp", project_slug="tev_design", mode="exploration", catalog_dir=cat_dir
        )
    finally:
        db.close()

    # Point token path to an inaccessible location and ensure no token file exists
    ro_parent = tmp_path / "ro_home"
    ro_parent.mkdir()
    ro_parent.chmod(0o500)
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(ro_parent / "sub" / "mcp_token"))

    cli = CyclopticRunner()
    try:
        # Standard order with short campaign prefix
        res1 = cli.invoke(
            app,
            ["campaign", "add", run_a.id, "--campaign-id", camp.id[:8], "--catalog-dir", str(cat_dir)],
        )
        assert res1.exit_code == 0, res1.output
        assert run_a.id in res1.output

        # Swapped positional order: bth campaign add <campaign_id> <run_id>
        res2 = cli.invoke(
            app,
            ["campaign", "add", camp.id[:8], run_b.id, "--catalog-dir", str(cat_dir)],
        )
        assert res2.exit_code == 0, res2.output
        assert run_b.id in res2.output
    finally:
        ro_parent.chmod(0o700)

    db = duckdb.connect(str(cat_dir / "bathos.db"), read_only=True)
    try:
        members = {
            r[0]
            for r in db.execute(
                "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [camp.id]
            ).fetchall()
        }
        assert members == {run_a.id, run_b.id}
    finally:
        db.close()


def test_cli_campaign_add_works_in_log_mode_without_token_and_with_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2841: Log-mode index.db resolves campaign by prefix and <campaign_id> <run_id> without mcp_token."""
    ws, cat_dir = _setup_log_mode_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "missing" / "mcp_token"))

    from bathos.runlog.index import connect_read

    db = connect_read(cat_dir)
    try:
        camp = create_campaign(
            db, name="log-camp", project_slug="tev_design", mode="exploration", catalog_dir=cat_dir, cwd=ws
        )
    finally:
        db.close()

    run = _make_run("run-log-1", "tev_design")
    emit_event(
        kind="run.started",
        entity=[run.id],
        data={**run_event_data(run), "argv": run.argv, "campaign_id": None},
        cwd=ws,
        hard_fail=True,
    )

    cli = CyclopticRunner()
    res = cli.invoke(
        app,
        ["campaign", "add", camp.id[:8], run.id, "--catalog-dir", str(cat_dir)],
    )
    assert res.exit_code == 0, res.output

    run_ingest(cat_dir)
    rdb = connect_read(cat_dir)
    try:
        rows = rdb.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [camp.id]
        ).fetchall()
        assert [r[0] for r in rows] == [run.id]
    finally:
        rdb.close()


def test_cli_campaign_add_negative_controls_absent_and_cross_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2841: nonexistent campaign gives a clear error; cross-project attachment warns and succeeds."""
    ws, cat_dir = _setup_log_mode_catalog(tmp_path, monkeypatch)
    from bathos.runlog.index import connect_read

    db = connect_read(cat_dir)
    try:
        camp = create_campaign(
            db, name="tev-only", project_slug="tev_design", mode="exploration", catalog_dir=cat_dir, cwd=ws
        )
    finally:
        db.close()

    other_run = _make_run("run-other-proj", "other_project")
    emit_event(
        kind="run.started",
        entity=[other_run.id],
        data={**run_event_data(other_run), "argv": other_run.argv, "campaign_id": None},
        cwd=ws,
        hard_fail=True,
    )

    cli = CyclopticRunner()
    # 1. Truly absent campaign
    missing = cli.invoke(
        app,
        ["campaign", "add", other_run.id, "--campaign-id", "no-such-camp", "--catalog-dir", str(cat_dir)],
    )
    assert missing.exit_code == 1
    assert "Campaign not found: no-such-camp" in missing.output
    assert "bth campaign ls" in missing.output

    # 2. Cross-project attachment is allowed with an advisory warning
    mismatch = cli.invoke(
        app,
        ["campaign", "add", other_run.id, "--campaign-id", camp.id, "--catalog-dir", str(cat_dir)],
    )
    assert mismatch.exit_code == 0, mismatch.output
    assert "Warning: cross-project attachment" in mismatch.stderr
    assert "other_project" in mismatch.stderr
    assert "tev_design" in mismatch.stderr

    run_ingest(cat_dir)
    rdb = connect_read(cat_dir)
    try:
        rows = rdb.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [camp.id]
        ).fetchall()
        assert [r[0] for r in rows] == [other_run.id]
    finally:
        rdb.close()


def test_mcp_campaign_add_keeps_write_token_and_documents_cli_alternative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2841: MCP campaign_add retains @require_write_token outside stdio and documents CLI alternative."""
    token_file = tmp_path / "mcp_token"
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(token_file))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    monkeypatch.delenv("BTH_MCP_REQUIRE_TOKEN", raising=False)

    # Without token -> auth_error with CLI alternative hint
    denied = asyncio.run(
        mcp_campaign_add_tool(run_id="r1", campaign_id="c1", catalog_dir=str(tmp_path))
    )
    assert denied["ok"] is False
    assert denied["error_code"] == BathosErrorCode.AUTH_ERROR.value
    assert "bth" in denied["error"]

    # With valid token -> passes auth gate (reaches business check)
    tok = get_or_create_token()
    allowed = asyncio.run(
        mcp_campaign_add_tool(run_id="r1", campaign_id="c1", catalog_dir=str(tmp_path), token=tok)
    )
    assert allowed.get("error_code") != BathosErrorCode.AUTH_ERROR.value
