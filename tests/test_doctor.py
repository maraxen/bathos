"""Tests for `bth doctor [--fix-ignores]` and fail-closed `bth claim register` guard (#4146)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from bathos.authoring.render import render_claim
from bathos.authoring.scaffolds import scaffold_claim_payload
from bathos.campaigns import connect_catalog_db, create_campaign
from bathos.catalog import init_catalog
from bathos.claim import register_claim
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.doctor import run_doctor
from bathos.errors import BathosErrorCode, BthDoctorError, ClaimPathIgnoredError
from bathos.git_pin import BOOKKEEPING_IGNORE_LINES, inspect_bth_excludes
from bathos.init import init_project
from bathos.mcp import claim_register_tool, mcp_doctor_tool


def _init_git_project(root: Path, catalog: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
    init_project(root, slug="docproj", catalog_dir=catalog)
    subprocess.run(["git", "add", ".bth.toml", ".gitignore", "scripts"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


def _exclude_path(repo: Path) -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else (repo / p)


def _setup_claim(repo: Path, catalog: Path) -> tuple[str, Path]:
    init_catalog(catalog)
    compact(catalog)
    db = connect_catalog_db(catalog, read_only=False)
    assert db is not None
    try:
        camp = create_campaign(db, name="c1", project_slug="docproj", mode="confirmation")
        claims_dir = repo / ".bth" / "claims"
        claims_dir.mkdir(parents=True, exist_ok=True)
        claim_path = claims_dir / "c1.claim.toml"
        claim_path.write_text(render_claim(scaffold_claim_payload()), encoding="utf-8")
        return camp.id, claim_path
    finally:
        db.close()


def test_claim_register_refuses_ignored_path_and_allows_waiver(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    catalog = tmp_path / "cat"
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    _init_git_project(repo, catalog)
    # Use a minimal .gitignore without bookkeeping lines so doctor must populate info/exclude.
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "minimal gitignore"], cwd=repo, check=True)
    camp_id, claim_path = _setup_claim(repo, catalog)

    exc_file = _exclude_path(repo)
    exc_file.write_text("*.tmp\n/.bth/\n", encoding="utf-8")

    db = connect_catalog_db(catalog, read_only=False)
    try:
        with pytest.raises(ClaimPathIgnoredError) as exc_info:
            register_claim(claim_path, camp_id, db, repo, catalog_dir=catalog)
        msg = str(exc_info.value)
        assert ".bth/claims/c1.claim.toml" in msg
        assert "info/exclude:2:/.bth/" in msg
        assert "bth doctor --fix-ignores" in msg

        # MCP/CLI wrapper also surfaces PROVENANCE_PATH_IGNORED cleanly.
        res_err = claim_register_tool(
            str(claim_path.relative_to(repo)),
            camp_id,
            catalog_dir=str(catalog),
            workspace_root=str(repo),
        )
        assert res_err["ok"] is False
        assert res_err["error_code"] == BathosErrorCode.PROVENANCE_PATH_IGNORED.value

        # Explicit --allow-ignored-reason logs waiver and succeeds.
        res_ok = claim_register_tool(
            str(claim_path.relative_to(repo)),
            camp_id,
            catalog_dir=str(catalog),
            workspace_root=str(repo),
            allow_ignored_reason="legacy mirror test waiver",
        )
        assert res_ok["ok"] is True
    finally:
        db.close()


@pytest.mark.parametrize("pattern", ["/.bth/", "/.bth/**", ".bth/*"])
def test_doctor_fix_ignores_handles_blanket_patterns_and_unblocks_claim_register(
    tmp_path: Path, monkeypatch, pattern: str
):
    repo = tmp_path / "repo"
    catalog = tmp_path / "cat"
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    _init_git_project(repo, catalog)
    # Use a minimal .gitignore without bookkeeping lines so doctor must populate info/exclude.
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "minimal gitignore"], cwd=repo, check=True)
    camp_id, claim_path = _setup_claim(repo, catalog)

    exc_file = _exclude_path(repo)
    exc_file.write_text(f"# keep comment\n{pattern}\n", encoding="utf-8")

    # Dry run does not mutate disk.
    before_text = exc_file.read_text(encoding="utf-8")
    dry = run_doctor(fix_ignores=True, dry_run=True, project_root=repo)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert len(dry["removed_rules"]) >= 1
    assert exc_file.read_text(encoding="utf-8") == before_text

    # Real fix removes rule, backs up .bak, adds BOOKKEEPING_IGNORE_LINES, unblocks claim register.
    fixed = run_doctor(fix_ignores=True, dry_run=False, project_root=repo)
    assert fixed["ok"] is True
    assert fixed["validation_ok"] is True
    assert fixed["backup_path"] is not None
    assert Path(fixed["backup_path"]).read_text(encoding="utf-8") == before_text

    lines = exc_file.read_text(encoding="utf-8").splitlines()
    assert "# keep comment" in lines
    assert pattern not in lines
    for bk in BOOKKEEPING_IGNORE_LINES:
        assert bk in lines

    report = inspect_bth_excludes(repo)
    assert report.ok is True

    res = claim_register_tool(
        str(claim_path.relative_to(repo)),
        camp_id,
        catalog_dir=str(catalog),
        workspace_root=str(repo),
    )
    assert res["ok"] is True


def test_doctor_fix_ignores_iterative_stacked_rules_dry_run_and_apply(tmp_path: Path):
    repo = tmp_path / "repo"
    catalog = tmp_path / "cat"
    _init_git_project(repo, catalog)
    exc_file = _exclude_path(repo)
    exc_file.write_text(".bth/\n.bth/*\nkeep_other/\n", encoding="utf-8")

    dry = run_doctor(fix_ignores=True, dry_run=True, project_root=repo)
    assert dry["ok"] is True
    assert {r["pattern"] for r in dry["removed_rules"]} == {".bth/", ".bth/*"}
    assert exc_file.read_text(encoding="utf-8") == ".bth/\n.bth/*\nkeep_other/\n"

    applied = run_doctor(fix_ignores=True, dry_run=False, project_root=repo)
    assert applied["ok"] is True
    assert {r["pattern"] for r in applied["removed_rules"]} == {".bth/", ".bth/*"}
    final_lines = exc_file.read_text(encoding="utf-8").splitlines()
    assert "keep_other/" in final_lines
    assert ".bth/" not in final_lines
    assert ".bth/*" not in final_lines


def test_doctor_leaves_gitignore_untouched_and_reports_bth_doctor_error(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    catalog = tmp_path / "cat"
    _init_git_project(repo, catalog)
    gitignore = repo / ".gitignore"
    gitignore.write_text("/.bth/\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "blanket gitignore"], cwd=repo, check=True)

    with pytest.raises(BthDoctorError):
        run_doctor(fix_ignores=True, project_root=repo, raise_on_unfixable=True)

    # CLI returns exit 1 and prints complete JSON on stdout without modifying .gitignore.
    with pytest.raises(SystemExit) as exc:
        app(["doctor", "--fix-ignores", "--project-root", str(repo)])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["validation_ok"] is False
    assert out["error_code"] == BathosErrorCode.BTH_DOCTOR_ERROR.value
    assert len(out["unfixable_rules"]) >= 1
    assert ".gitignore:1:/.bth/" in out["unfixable_rules"][0]["rule"]
    assert gitignore.read_text(encoding="utf-8") == "/.bth/\n"


def test_mcp_doctor_requires_write_token(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    catalog = tmp_path / "cat"
    _init_git_project(repo, catalog)
    monkeypatch.setenv("BTH_MCP_REQUIRE_TOKEN", "1")
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
    (tmp_path / "mcp_token").write_text("secret-token\n", encoding="utf-8")
    (tmp_path / "mcp_token").chmod(0o600)

    denied = asyncio.run(mcp_doctor_tool(fix_ignores=True, project_root=str(repo), token="wrong"))
    assert denied["ok"] is False
    assert denied["error_code"] == BathosErrorCode.AUTH_ERROR.value

    res = asyncio.run(
        mcp_doctor_tool(fix_ignores=False, project_root=str(repo), token="secret-token")
    )
    assert res["ok"] is True
