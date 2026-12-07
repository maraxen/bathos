"""CLI and MCP integration tests for ``bth registry`` and ``registry_*`` MCP tools (WP10a)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from bathos import mcp_auth
from bathos.catalog import init_catalog, read_runs
from bathos.cli_cyclopts import app
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_registry_drift_tool, mcp_registry_show_tool
from bathos.mcp_auth import get_or_create_token
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()

AMINO_SURFACES = Path("/home/marielle/projects/aminx/tests/knob_gate/reference_surfaces.py")
AMINO_ALIAS_MAP = Path("/home/marielle/projects/aminx/tests/knob_gate/alias_map.toml")


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "upstream"
    repo.mkdir()
    _git(["init"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "cli.py").write_text(
        """import argparse
p = argparse.ArgumentParser()
p.add_argument("--alpha", type=float, default=0.5)
""",
        encoding="utf-8",
    )
    _git(["add", "cli.py"], repo)
    _git(["commit", "-m", "init"], repo)
    return repo, _git(["rev-parse", "HEAD"], repo)


def test_cli_extract_build_show_drift_roundtrip(tmp_path: Path) -> None:
    repo, pin = _make_repo(tmp_path)
    store_dir = tmp_path / "parity_store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    surface_out = tmp_path / "surface.json"
    cfg_file = tmp_path / "extract.toml"
    cfg_file.write_text('repo = "demo"\nextract_argparse = true\n', encoding="utf-8")

    res_ext = runner.invoke(
        app,
        [
            "registry",
            "extract",
            str(repo),
            "--commit",
            pin,
            "--config",
            str(cfg_file),
            "--out",
            str(surface_out),
            "--catalog-dir",
            str(cat_dir),
            "--json",
        ],
    )
    assert res_ext.exit_code == 0, res_ext.output
    ext_payload = json.loads(res_ext.output)
    assert ext_payload["knob_count"] == 1

    res_build = runner.invoke(
        app,
        [
            "registry",
            "build",
            "--surface",
            str(surface_out),
            "--config",
            str(cfg_file),
            "--family",
            "demo",
            "--parity-store",
            str(store_dir),
            "--json",
        ],
    )
    assert res_build.exit_code == 0, res_build.output
    reg_id = json.loads(res_build.output)["registry_id"]

    res_show = runner.invoke(
        app,
        [
            "registry",
            "show",
            reg_id,
            "--parity-store",
            str(store_dir),
            "--json",
        ],
    )
    assert res_show.exit_code == 0, res_show.output
    assert json.loads(res_show.output)["registry"]["registry_id"] == reg_id

    # Drift pass
    res_drift = runner.invoke(
        app,
        [
            "registry",
            "drift",
            reg_id,
            "--checkout",
            str(repo),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            "--json",
        ],
    )
    assert res_drift.exit_code == 0, res_drift.output
    assert json.loads(res_drift.output)["status"] == "pass"

    # Absent checkout -> nonzero exit + tracked run
    res_absent = runner.invoke(
        app,
        [
            "registry",
            "drift",
            reg_id,
            "--checkout",
            str(tmp_path / "missing"),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            "--json",
        ],
    )
    assert res_absent.exit_code == 1, res_absent.output
    absent_payload = json.loads(res_absent.output)
    assert absent_payload["status_detail"] == "not_run(checkout_absent)"
    runs = read_runs(cat_dir)
    assert any(r.id == absent_payload["bth_run_id"] and r.exit_code == 1 for r in runs)


def test_cli_import_aminx_frustra(tmp_path: Path) -> None:
    if not (AMINO_SURFACES.is_file() and AMINO_ALIAS_MAP.is_file()):
        return
    store_dir = tmp_path / "parity_store"
    res = runner.invoke(
        app,
        [
            "registry",
            "import-aminx",
            str(AMINO_SURFACES),
            str(AMINO_ALIAS_MAP),
            "--family",
            "frustra",
            "--parity-store",
            str(store_dir),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["family"] == "frustra"
    assert payload["knob_count"] == 16
    assert payload["alias_count"] == 17


def test_mcp_registry_tools_auth_and_roundtrip(tmp_path: Path, monkeypatch) -> None:
    token_file = tmp_path / "mcp_token"
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(token_file))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    monkeypatch.delenv("BTH_MCP_REQUIRE_TOKEN", raising=False)

    repo, pin = _make_repo(tmp_path)
    store_dir = tmp_path / "parity_store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    surface_out = tmp_path / "surface.json"
    cfg_file = tmp_path / "extract.toml"
    cfg_file.write_text('repo = "demo"\nextract_argparse = true\n', encoding="utf-8")

    runner.invoke(
        app,
        [
            "registry",
            "extract",
            str(repo),
            "--commit",
            pin,
            "--config",
            str(cfg_file),
            "--out",
            str(surface_out),
            "--catalog-dir",
            str(cat_dir),
        ],
    )
    build_res = runner.invoke(
        app,
        [
            "registry",
            "build",
            "--surface",
            str(surface_out),
            "--config",
            str(cfg_file),
            "--family",
            "demo",
            "--parity-store",
            str(store_dir),
            "--json",
        ],
    )
    reg_id = json.loads(build_res.output)["registry_id"]

    # Read-only registry_show needs no token
    show_res = asyncio.run(mcp_registry_show_tool(registry_id=reg_id, parity_store=str(store_dir)))
    assert show_res["ok"] is True
    assert show_res["registry_id"] == reg_id

    # Write tool registry_drift requires token
    unauth = asyncio.run(mcp_registry_drift_tool(registry_id=reg_id, parity_store=str(store_dir)))
    assert unauth["ok"] is False
    assert unauth["error_code"] == BathosErrorCode.AUTH_ERROR.value

    token = get_or_create_token()
    authed = asyncio.run(
        mcp_registry_drift_tool(
            registry_id=reg_id,
            checkout=str(repo),
            parity_store=str(store_dir),
            catalog_dir=str(cat_dir),
            token=token,
        )
    )
    assert authed["ok"] is True
    assert authed["status"] == "pass"
