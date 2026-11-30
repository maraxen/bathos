"""CLI & MCP integration tests for `bth avenue` / `avenue_*` tools (#3350)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.closures import get_closures_path
from bathos.mcp import (
    mcp_avenue_list_tool,
    mcp_avenue_record_tool,
    mcp_avenue_reopen_tool,
    mcp_avenue_show_tool,
    mcp_avenue_update_tool,
    mcp_avenue_validate_tool,
)
from bathos.mcp_auth import get_or_create_token
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _setup_workspace(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    ws = tmp_path / "repo"
    ws.mkdir()
    cat = tmp_path / "catalog"
    init_catalog(cat)
    (ws / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{ws}"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=ws, check=True, capture_output=True)
    (ws / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws, check=True, capture_output=True)
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(ws))
    return ws, cat


def test_cli_avenue_lifecycle_and_reopen_guard(tmp_path: Path, monkeypatch):
    ws, cat = _setup_workspace(tmp_path, monkeypatch)
    r1 = Run(
        id="aaaaaaaa-1111-1111-1111-111111111111",
        project_slug="testproj",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="deadbeef",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    write_run(r1, cat)

    # Record via CLI
    res = runner.invoke(
        app,
        [
            "avenue",
            "record",
            "--id",
            "cli-av-1",
            "--title",
            "CLI Avenue",
            "--status",
            "CLOSED-MECHANISM",
            "--limiting-mechanism",
            "Capacity collapse",
            "--evidence-strength",
            "confirmatory",
            "--reopen-condition",
            "Only if skip connections added",
            "--run-ids",
            r1.id[:8],
        ],
    )
    assert res.exit_code == 0, res.output
    closures_bytes = get_closures_path(ws).read_bytes()

    # Reopen without --reason fails closed (exit 1) and leaves closures.toml unchanged
    res_bad_reopen = runner.invoke(app, ["avenue", "reopen", "cli-av-1"])
    assert res_bad_reopen.exit_code == 1
    assert get_closures_path(ws).read_bytes() == closures_bytes

    # Update CLOSED-MECHANISM -> CLOSED-SCOPED without --reopen-reason fails closed
    res_bad_loosen = runner.invoke(
        app,
        ["avenue", "update", "cli-av-1", "--status", "CLOSED-SCOPED", "--scope-n", "10"],
    )
    assert res_bad_loosen.exit_code == 1
    assert get_closures_path(ws).read_bytes() == closures_bytes

    # Record --supersedes closed avenue without --reopen-reason fails closed
    res_bad_sup = runner.invoke(
        app,
        [
            "avenue",
            "record",
            "--id",
            "cli-av-2",
            "--title",
            "Follow-up",
            "--status",
            "UNTESTED",
            "--supersedes",
            "cli-av-1",
        ],
    )
    assert res_bad_sup.exit_code == 1
    assert get_closures_path(ws).read_bytes() == closures_bytes

    # Valid reopen with --reason succeeds
    res_reopen = runner.invoke(
        app,
        [
            "avenue",
            "reopen",
            "cli-av-1",
            "--reason",
            "Skip connection branch implemented",
            "--status",
            "UNTESTED",
        ],
    )
    assert res_reopen.exit_code == 0, res_reopen.output

    res_show = runner.invoke(app, ["avenue", "show", "cli-av-1"])
    assert res_show.exit_code == 0, res_show.output
    assert "UNTESTED" in res_show.output

    res_list = runner.invoke(app, ["avenue", "list"])
    assert res_list.exit_code == 0, res_list.output
    assert "Found 1 avenue(s)" in res_list.output

    res_val = runner.invoke(app, ["avenue", "validate", "--check-links"])
    assert res_val.exit_code == 0, res_val.output


def test_mcp_avenue_tools_and_error_codes(tmp_path: Path, monkeypatch):
    ws, cat = _setup_workspace(tmp_path, monkeypatch)
    tok = get_or_create_token()

    # Write token required on write verbs
    unauth = asyncio.run(
        mcp_avenue_record_tool(
            id="mcp-av",
            title="MCP Av",
            status="UNTESTED",
            project_root=str(ws),
            catalog_dir=str(cat),
            token="wrong-token",
        )
    )
    assert unauth["ok"] is False
    assert unauth["error_code"] == "auth_error"

    rec = asyncio.run(
        mcp_avenue_record_tool(
            id="mcp-av",
            title="MCP Av",
            status="CLOSED-SCOPED",
            scope={"n": 16, "model": "gpt-mini", "regime": "cold"},
            limiting_mechanism="OOM above n=16",
            evidence_strength="exploratory",
            reopen_condition="Re-test on 80GB GPU",
            verdict_ids=["verdict-1"],
            project_root=str(ws),
            catalog_dir=str(cat),
            token=tok,
        )
    )
    assert rec["ok"] is True
    assert rec["avenue"]["scope"]["n"] == 16

    # Reopen without reason -> avenue_reopen_reason_required
    bad = asyncio.run(
        mcp_avenue_reopen_tool(
            id="mcp-av",
            reason="",
            project_root=str(ws),
            catalog_dir=str(cat),
            token=tok,
        )
    )
    assert bad["ok"] is False
    assert bad["error_code"] == "avenue_reopen_reason_required"

    # Update with reason succeeds
    upd = asyncio.run(
        mcp_avenue_update_tool(
            id="mcp-av",
            status="PARKED",
            reopen_reason="Waiting for H100 allocation",
            project_root=str(ws),
            catalog_dir=str(cat),
            token=tok,
        )
    )
    assert upd["ok"] is True
    assert len(upd["avenue"]["history"]) == 1

    # Show & list & validate
    shown = asyncio.run(mcp_avenue_show_tool(id="mcp-av", project_root=str(ws), catalog_dir=str(cat)))
    assert shown["ok"] is True
    assert shown["avenue"]["status"] == "PARKED"

    missing = asyncio.run(
        mcp_avenue_show_tool(id="no-such-av", project_root=str(ws), catalog_dir=str(cat))
    )
    assert missing["ok"] is False
    assert missing["error_code"] == "avenue_not_found"

    listed = asyncio.run(mcp_avenue_list_tool(project_root=str(ws), catalog_dir=str(cat)))
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["counts_by_status"] == {"PARKED": 1}

    validated = asyncio.run(mcp_avenue_validate_tool(project_root=str(ws), catalog_dir=str(cat)))
    assert validated["ok"] is True
    assert validated["count"] == 1
