"""Tests for offline-safe branch-aware artifact & catalog ancestry detection (#3351)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path

import pytest

from bathos.branch_records import (
    scan_branch_artifacts,
    scan_branch_records,
    scan_catalog_branch_ancestry,
)
from bathos.campaigns import add_run_to_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.closures import record_avenue
from bathos.compact import compact
from bathos.doc_store import extract_doc_citations
from bathos.findings import create_finding
from bathos.mcp import check_tool, mcp_check_tool, mcp_session_start_tool, session_start_tool
from bathos.schema import Run
from bathos.session_start import generate_session_start_cache
from bathos.supersession import add_supersession_edge
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=merged_env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, slug: str = "proj") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@t.com")
    _git(root, "config", "user.name", "Test")
    (root / ".bth.toml").write_text(
        f'[project]\nslug = "{slug}"\nroot = "{root}"\n', encoding="utf-8"
    )
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    return root


def test_doc_citations_extracts_avenue_ids():
    doc = """---
status: active
avenues:
  - avenue:av-frontmatter
avenue_ids:
  - av-second
---
See avenue:av-inline and run:12345678 for details.
"""
    cites = extract_doc_citations(doc)
    assert set(cites.avenue_ids) == {"av-frontmatter", "av-second", "av-inline"}
    assert "12345678" in cites.run_ids


def test_off_head_files_all_5_categories_and_remotes_and_ref_sorting(tmp_path: Path, monkeypatch):
    ws = _init_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))

    # Commit 5 artifact categories on unmerged local branch feat/x
    _git(ws, "checkout", "-b", "feat/x")
    (ws / ".bth" / "findings").mkdir(parents=True)
    (ws / ".bth" / "findings" / "other.toml").write_text(
        'id = "finding-1111-2222-3333"\nquestion_slug = "other"\nstatus = "tentative"\n',
        encoding="utf-8",
    )
    (ws / ".bth" / "closures.toml").write_text(
        'schema_version = "1.0"\n\n[[avenues]]\nid = "branch-av"\ntitle = "On branch"\nstatus = "UNTESTED"\n',
        encoding="utf-8",
    )
    (ws / ".praxia" / "docs" / "decisions").mkdir(parents=True)
    (ws / ".praxia" / "docs" / "decisions" / "d.md").write_text("# Decision\n", encoding="utf-8")
    (ws / ".bth" / "claims").mkdir(parents=True)
    (ws / ".bth" / "claims" / "c.claim.toml").write_text('[claim]\nid = "c1"\n', encoding="utf-8")
    (ws / "scripts" / "experiments").mkdir(parents=True)
    (ws / "scripts" / "experiments" / "e.bth.toml").write_text(
        '[experiment]\nhypothesis = "H"\n', encoding="utf-8"
    )
    # Ignored paths
    (ws / "tests" / "fixtures").mkdir(parents=True)
    (ws / "tests" / "fixtures" / "ignored.bth.toml").write_text(
        '[experiment]\nhypothesis = "X"\n', encoding="utf-8"
    )
    (ws / ".bth" / "cache").mkdir(parents=True)
    (ws / ".bth" / "cache" / "ignored.toml").write_text("x = 1\n", encoding="utf-8")
    (ws / "scripts" / "experiments" / "e.bth.12345678.bth.lock.toml").write_text(
        "x = 1\n", encoding="utf-8"
    )

    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "feat x artifacts")

    # Also create an unmerged remote-tracking ref refs/remotes/origin/exp-y
    _git(ws, "checkout", "main")
    _git(ws, "checkout", "--detach")
    (ws / ".bth" / "docs").mkdir(parents=True, exist_ok=True)
    (ws / ".bth" / "docs" / "remote_note.md").write_text("# Remote note\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "remote exp-y")
    remote_sha = _git(ws, "rev-parse", "HEAD")
    _git(ws, "update-ref", "refs/remotes/origin/exp-y", remote_sha)
    _git(ws, "checkout", "main")

    scan = scan_branch_artifacts(ws)
    assert scan.git_available is True
    found_paths = {a.path: a for a in scan.artifacts}

    assert found_paths[".bth/findings/other.toml"].category == "finding"
    assert found_paths[".bth/closures.toml"].category == "closure"
    assert found_paths[".praxia/docs/decisions/d.md"].category == "decision"
    assert found_paths[".bth/claims/c.claim.toml"].category == "verdict"
    assert found_paths["scripts/experiments/e.bth.toml"].category == "sidecar"
    assert found_paths[".bth/docs/remote_note.md"].category == "decision"
    assert "origin/exp-y" in found_paths[".bth/docs/remote_note.md"].branches

    # Exclusions respected
    assert "tests/fixtures/ignored.bth.toml" not in found_paths
    assert ".bth/cache/ignored.toml" not in found_paths
    assert "scripts/experiments/e.bth.12345678.bth.lock.toml" not in found_paths

    # check_tool & session_start surface off-HEAD files
    chk = check_tool(catalog_dir=str(cat), project_root=str(ws))
    assert chk["branch_warning_count"] >= 6
    assert "error" not in chk

    ss = session_start_tool(catalog_dir=str(cat), project_root=str(ws))
    assert "~ BRANCH FILES:" in ss["message"]
    assert ss["branch_warning_count"] >= 6


def test_max_refs_prioritizes_newest_committerdate(tmp_path: Path):
    ws = _init_repo(tmp_path / "repo")
    (ws / ".bth.toml").write_text(
        f'[project]\nslug = "proj"\nroot = "{ws}"\n\n[branch_awareness]\nmax_refs = 2\n',
        encoding="utf-8",
    )
    _git(ws, "add", ".bth.toml")
    _git(ws, "commit", "-m", "cfg")

    # Create 3 unmerged branches with distinct committerdates (newest is "aaa-newest"?)
    # Deliberately name older ones lexicographically earlier than "zzz-newest" to verify --sort=-committerdate!
    for name, date_str, fname in [
        ("aaa-old-1", "2025-01-01T00:00:00Z", "old1.bth.toml"),
        ("bbb-old-2", "2025-02-01T00:00:00Z", "old2.bth.toml"),
        ("zzz-newest", "2026-11-01T00:00:00Z", "newest.bth.toml"),
    ]:
        _git(ws, "checkout", "-b", name, "main")
        (ws / "scripts").mkdir(exist_ok=True)
        (ws / "scripts" / fname).write_text('[experiment]\nhypothesis = "H"\n', encoding="utf-8")
        _git(ws, "add", ".")
        _git(
            ws,
            "commit",
            "-m",
            name,
            env={"GIT_AUTHOR_DATE": date_str, "GIT_COMMITTER_DATE": date_str},
        )
    _git(ws, "checkout", "main")

    scan = scan_branch_artifacts(ws)
    assert "refs_truncated" in scan.notices
    paths = {a.path for a in scan.artifacts}
    assert "scripts/newest.bth.toml" in paths
    assert "scripts/old2.bth.toml" in paths
    assert "scripts/old1.bth.toml" not in paths


def test_closure_divergence_and_all_history_deleted_artifact(tmp_path: Path):
    ws = _init_repo(tmp_path / "repo")
    record_avenue(
        id="shared-av",
        title="Shared",
        status="UNTESTED",
        workspace_root=ws,
    )
    _git(ws, "add", ".bth/closures.toml")
    _git(ws, "commit", "-m", "head closures")

    _git(ws, "checkout", "-b", "feat/div")
    record_avenue(
        id="branch-only-av",
        title="Branch only",
        status="PARKED",
        reopen_condition="When ready",
        workspace_root=ws,
    )
    # Add and then delete a finding on branch
    (ws / ".bth" / "findings").mkdir(parents=True, exist_ok=True)
    (ws / ".bth" / "findings" / "ephemeral.toml").write_text(
        'id = "finding-aaaa-bbbb-cccc"\nquestion_slug = "ephemeral"\nstatus = "tentative"\n',
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "add branch closure and finding")
    _git(ws, "rm", ".bth/findings/ephemeral.toml")
    _git(ws, "commit", "-m", "delete ephemeral finding")
    _git(ws, "checkout", "main")

    rep = scan_branch_records(ws, include_history=True)
    assert any(
        d.avenue_id == "branch-only-av" and d.kind == "missing_on_head"
        for d in rep.closure_divergences
    )
    assert any(
        a.path == ".bth/findings/ephemeral.toml" and a.deleted_on_branch for a in rep.off_head_files
    )


def test_ancestor_vs_non_ancestor_campaigns_citations_and_cli_exit_behavior(
    tmp_path: Path, monkeypatch
):
    ws = _init_repo(tmp_path / "repo", slug="proj-a")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj-a")

    # Merged feature branch commit (git_branch="feat/merged", but IS an ancestor of HEAD!)
    _git(ws, "checkout", "-b", "feat/merged")
    (ws / "m.txt").write_text("merged\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "merged work")
    merged_sha = _git(ws, "rev-parse", "HEAD")
    _git(ws, "checkout", "main")
    _git(ws, "merge", "--no-ff", "feat/merged", "-m", "merge feat/merged")
    head_sha = _git(ws, "rev-parse", "HEAD")

    # Unmerged feature branch commit + off-HEAD finding & closure
    _git(ws, "checkout", "-b", "feat/unmerged", merged_sha)
    (ws / "u.txt").write_text("unmerged\n", encoding="utf-8")
    (ws / ".bth" / "findings").mkdir(parents=True)
    (ws / ".bth" / "findings" / "off_f.toml").write_text(
        'id = "finding-9999-8888-7777"\nquestion_slug = "off_f"\nstatus = "tentative"\n',
        encoding="utf-8",
    )
    (ws / ".bth" / "closures.toml").write_text(
        'schema_version = "1.0"\n\n[[avenues]]\nid = "off-av"\ntitle = "Off"\nstatus = "UNTESTED"\n',
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "unmerged work")
    unmerged_sha = _git(ws, "rev-parse", "HEAD")
    _git(ws, "checkout", "main")

    # Runs in catalog:
    r_merged = Run(
        id="11111111-aaaa-1111-1111-111111111111",
        project_slug="proj-a",
        command="python m.py",
        argv=["python", "m.py"],
        git_hash=merged_sha,
        git_branch="feat/merged",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    r_unmerged = Run(
        id="22222222-bbbb-2222-2222-222222222222",
        project_slug="proj-a",
        command="python u.py",
        argv=["python", "u.py"],
        git_hash=unmerged_sha,
        git_branch="feat/unmerged",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    r_void = Run(
        id="33333333-cccc-3333-3333-333333333333",
        project_slug="proj-a",
        command="python v.py",
        argv=["python", "v.py"],
        git_hash=unmerged_sha,
        git_branch="feat/unmerged",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    r_repl = Run(
        id="44444444-dddd-4444-4444-444444444444",
        project_slug="proj-a",
        command="python ok.py",
        argv=["python", "ok.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    r_foreign = Run(
        id="55555555-eeee-5555-5555-555555555555",
        project_slug="other-proj",
        command="python other.py",
        argv=["python", "other.py"],
        git_hash=unmerged_sha,
        git_branch="feat/unmerged",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    for r in (r_merged, r_unmerged, r_void, r_repl, r_foreign):
        write_run(r, cat)
    compact(cat)

    # Hide r_void via supersession
    add_supersession_edge(
        "run", r_void.id, "run", r_repl.id, "voided", catalog_dir=cat, workspace_root=ws
    )

    # Campaign containing r_unmerged
    from bathos.index import connect_read

    con = connect_read(cat, read_only=False)
    try:
        camp = create_campaign(con, "off-camp", "proj-a", "exploration", "Q?", "H", catalog_dir=cat)
        add_run_to_campaign(con, camp.id, r_unmerged.id, catalog_dir=cat)
    finally:
        con.close()

    # Decision doc at HEAD citing r_unmerged, off-av, off_f; and a superseded doc (must be skipped)
    (ws / ".praxia" / "docs" / "decisions").mkdir(parents=True)
    (ws / ".praxia" / "docs" / "decisions" / "active.md").write_text(
        f"""---
status: active
avenues:
  - avenue:off-av
---
Cites run:{r_unmerged.id[:8]} and finding:off_f.
""",
        encoding="utf-8",
    )
    (ws / ".praxia" / "docs" / "decisions" / "old.md").write_text(
        f"---\nstatus: superseded\n---\nOld doc citing run:{r_unmerged.id[:8]}\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".praxia/docs/decisions")
    _git(ws, "commit", "-m", "head docs")

    # Local finding on HEAD citing r_unmerged
    create_finding(
        question_slug="local-f",
        question="Q?",
        answer="A",
        supporting_runs=[r_unmerged.id],
        status="tentative",
        catalog_dir=cat,
        workspace_root=ws,
    )

    rep = scan_branch_records(ws, cat)
    non_anc_ids = {r.run_id for r in rep.non_ancestor_runs}
    assert r_unmerged.id in non_anc_ids
    assert r_merged.id not in non_anc_ids
    assert r_foreign.id not in non_anc_ids
    assert r_void.id not in non_anc_ids  # hidden excluded by default

    assert any(c.campaign_id == camp.id for c in rep.non_ancestor_campaigns)
    cite_targets = {(c.source_kind, c.cited_kind, c.cited_id) for c in rep.off_head_citations}
    assert ("doc", "run", r_unmerged.id[:8]) in cite_targets
    assert ("doc", "avenue", "off-av") in cite_targets
    assert ("doc", "finding", "off_f") in cite_targets
    assert ("finding", "run", r_unmerged.id) in cite_targets
    assert not any(c.source_ref.endswith("old.md") for c in rep.off_head_citations)

    # include_hidden_runs=True includes r_void
    rep_hidden = scan_branch_records(ws, cat, exclude_hidden=False)
    assert r_void.id in {r.run_id for r in rep_hidden.non_ancestor_runs}

    # CLI default exit code: Note r_merged & r_unmerged have git_hash != current_hash (head_sha),
    # so stale_count > 0 triggers exit 1; verify branch_warnings STILL appear on stderr!
    res_stale = runner.invoke(app, ["check"])
    assert res_stale.exit_code == 1
    assert "non_ancestor_run" in res_stale.stderr

    # With only HEAD run + unmerged branch artifact: default exit 0, --strict-branches exit 1, stderr has warnings
    cat2 = tmp_path / "catalog2"
    init_catalog(cat2)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat2))
    r_head_only = Run(
        id="66666666-1111-1111-1111-111111111111",
        project_slug="proj-a",
        command="python h.py",
        argv=["python", "h.py"],
        git_hash=_git(ws, "rev-parse", "HEAD"),
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    write_run(r_head_only, cat2)

    res_ok = runner.invoke(app, ["check"])
    assert res_ok.exit_code == 0, res_ok.output
    parsed_stdout = json.loads(res_ok.stdout)
    assert parsed_stdout["branch_warning_count"] > 0
    assert "branch-aware record diagnostics" in res_ok.stderr

    res_strict = runner.invoke(app, ["check", "--strict-branches"])
    assert res_strict.exit_code == 1
    assert "branch-aware record diagnostics" in res_strict.stderr

    # --no-check-branches suppresses branch warnings
    res_nocheck = runner.invoke(app, ["check", "--no-check-branches"])
    assert res_nocheck.exit_code == 0
    assert json.loads(res_nocheck.stdout)["branch_warning_count"] == 0


def test_offline_shallow_unborn_detached_timeout_and_missing_git_resilience(
    tmp_path: Path, monkeypatch
):
    cat = tmp_path / "catalog"
    init_catalog(cat)

    # 1. Non-git directory
    nongit = tmp_path / "nongit"
    nongit.mkdir()
    (nongit / ".bth.toml").write_text(
        f'[project]\nslug = "ng"\nroot = "{nongit}"\n', encoding="utf-8"
    )
    rep_ng = scan_branch_records(nongit, cat)
    assert rep_ng.git_available is False
    assert rep_ng.branch_warning_count == 0
    chk_ng = check_tool(catalog_dir=str(cat), project_root=str(nongit))
    assert "error" not in chk_ng
    ss_ng = session_start_tool(catalog_dir=str(cat), project_root=str(nongit))
    assert ss_ng["ok"] is True

    # 2. Unborn HEAD (git init with 0 commits)
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init")
    (unborn / ".bth.toml").write_text(
        f'[project]\nslug = "ub"\nroot = "{unborn}"\n', encoding="utf-8"
    )
    rep_ub = scan_branch_records(unborn, cat)
    assert rep_ub.git_available is False
    assert "unborn_head" in rep_ub.notices

    # 3. Detached HEAD & no origin remote
    det = _init_repo(tmp_path / "det", slug="det")
    _git(det, "checkout", "--detach")
    rep_det = scan_branch_records(det, cat)
    assert rep_det.git_available is True
    assert rep_det.head_branch == "(detached)"
    assert rep_det.branch_warning_count == 0

    # 4. Shallow clone (--depth=1): ancestor beyond shallow boundary returns rc=1, must NOT false-positive non_ancestor_run!
    upstream = _init_repo(tmp_path / "upstream", slug="shproj")
    c1 = _git(upstream, "rev-parse", "HEAD")
    (upstream / "f2.txt").write_text("two\n", encoding="utf-8")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "c2")

    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{upstream}", str(shallow)],
        check=True,
        capture_output=True,
    )
    sh_cat = tmp_path / "sh_cat"
    init_catalog(sh_cat)
    write_run(
        Run(
            id="77777777-1111-1111-1111-111111111111",
            project_slug="shproj",
            command="python s.py",
            argv=["python", "s.py"],
            git_hash=c1,
            git_branch="main",
            git_dirty=False,
        ),
        sh_cat,
    )
    anc_sh = scan_catalog_branch_ancestry(shallow, sh_cat, project="shproj")
    assert anc_sh.is_shallow is True
    assert anc_sh.non_ancestor_runs == []
    assert len(anc_sh.unresolvable_commits) == 1

    # 5. subprocess.TimeoutExpired handled gracefully
    def _timeout_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=0.01)

    monkeypatch.setattr("bathos.branch_records.subprocess.run", _timeout_run)
    rep_to = scan_branch_records(det, cat)
    assert "scan_timed_out" in rep_to.notices
    chk_to = check_tool(catalog_dir=str(cat), project_root=str(det))
    assert "error" not in chk_to

    # 6. Missing git binary (FileNotFoundError) handled gracefully
    def _missing_git(*_args, **_kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr("bathos.branch_records.subprocess.run", _missing_git)
    rep_mg = scan_branch_records(det, cat)
    assert rep_mg.git_available is False
    assert rep_mg.non_ancestor_runs == []


def test_session_start_tail_packing_never_starves_findings_or_collides_with_alert(tmp_path: Path):
    ws = _init_repo(tmp_path / "repo")
    head_sha = _git(ws, "rev-parse", "HEAD")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    # Defect alert
    inst_dir = ws / ".bth" / "instruments"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (inst_dir / "pkg.toml").write_text(
        'schema_version = "1.0.0"\npackage = "pkg"\necosystem = "PyPI"\n\n'
        '[[entries]]\nid = "PKG-1"\nrevision = 1\nkind = "defect"\nseverity = "void"\n'
        'description = "bad"\nranges = [{ type = "ECOSYSTEM", events = [{ fixed = "1.0" }] }]\n',
        encoding="utf-8",
    )

    r_conf = Run(
        id="88888888-1111-1111-1111-111111111111",
        project_slug="proj",
        command="python c.py",
        argv=["python", "c.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        stage_name="validation",
        epistemic_class="confirmatory",
        dependency_provenance=json.dumps({"pkg_version": "2.0"}),
    )
    r_void = Run(
        id="99999999-1111-1111-1111-111111111111",
        project_slug="proj",
        command="python v.py",
        argv=["python", "v.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        stage_name="validation",
        epistemic_class="confirmatory",
        dependency_provenance=json.dumps({"pkg_version": "2.0"}),
    )
    r_repl = Run(
        id="aaaaaaaa-2222-2222-2222-222222222222",
        project_slug="proj",
        command="python r.py",
        argv=["python", "r.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
    )
    for r in (r_conf, r_void, r_repl):
        write_run(r, cat)

    create_finding(
        "q-settled", "Q1?", "A1", [r_conf.id], status="settled", catalog_dir=cat, workspace_root=ws
    )
    create_finding(
        "q-recheck", "Q2?", "A2", [r_void.id], status="settled", catalog_dir=cat, workspace_root=ws
    )
    add_supersession_edge(
        "run", r_void.id, "run", r_repl.id, "voided", catalog_dir=cat, workspace_root=ws
    )
    create_finding("q-open", "Q3?", "", status="open", catalog_dir=cat, workspace_root=ws)

    # Many avenues + off-HEAD branch files
    for i in range(6):
        record_avenue(
            id=f"closed-av-{i}",
            title=f"Closed {i}",
            status="CLOSED-MECHANISM",
            limiting_mechanism="Long limiting mechanism explanation " + ("x" * 40),
            evidence_strength="confirmatory",
            reopen_condition="Reopen condition",
            run_ids=[r_conf.id],
            workspace_root=ws,
            catalog_dir=cat,
        )

    _git(ws, "checkout", "-b", "feat/extra")
    (ws / ".bth" / "findings" / "extra.toml").write_text('id = "finding-1"\n', encoding="utf-8")
    _git(ws, "add", ".bth/findings/extra.toml")
    _git(ws, "commit", "-m", "extra")
    _git(ws, "checkout", "main")

    res = generate_session_start_cache(catalog_dir=cat, workspace_root=ws, byte_cap=2048)
    text = res["hookSpecificOutput"]["additionalContext"]
    assert res["byte_count"] <= 2048

    alert_pos = text.find("! ALERT:")
    recheck_pos = text.find("? NEEDS RECHECK:")
    settled_pos = text.find("* SETTLED:")
    open_pos = text.find("o OPEN:")
    assert -1 not in (alert_pos, recheck_pos, settled_pos, open_pos)
    assert alert_pos < recheck_pos < settled_pos < open_pos

    # Tail-packed avenue/branch lines never appear before o OPEN: and never use "! " prefix
    tail = text[open_pos:]
    assert "CLOSED-MECHANISM:" in tail
    assert "~ BRANCH FILES:" in tail
    assert [ln for ln in text.splitlines() if ln.startswith("! ")] == [
        ln for ln in text.splitlines() if ln.startswith("! ALERT:")
    ]

    # MCP wrappers accept all new parameters identically
    mcp_ss = asyncio.run(
        mcp_session_start_tool(
            catalog_dir=str(cat),
            project_root=str(ws),
            include_branches=True,
            include_avenues=True,
        )
    )
    assert mcp_ss["ok"] is True
    mcp_chk = asyncio.run(
        mcp_check_tool(
            catalog_dir=str(cat),
            project_root=str(ws),
            check_branches=True,
            strict_branches=False,
            all_branch_history=False,
            include_hidden_runs=False,
        )
    )
    assert mcp_chk["ok"] is True


def test_scan_catalog_branch_ancestry_surfaces_query_and_toml_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ws = _init_repo(tmp_path / "repo", slug="proj-a")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj-a")

    _git(ws, "checkout", "-b", "feat/unmerged")
    (ws / "u.txt").write_text("unmerged\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "unmerged work")
    unmerged_sha = _git(ws, "rev-parse", "HEAD")
    _git(ws, "checkout", "main")

    write_run(
        Run(
            id="22222222-bbbb-2222-2222-222222222222",
            project_slug="proj-a",
            command="python u.py",
            argv=["python", "u.py"],
            git_hash=unmerged_sha,
            git_branch="feat/unmerged",
            git_dirty=False,
            status="completed",
            exit_code=0,
        ),
        cat,
    )
    compact(cat)

    findings = ws / ".bth" / "findings"
    findings.mkdir(parents=True)
    (findings / "broken.toml").write_text("this is not toml {{{\n", encoding="utf-8")
    (ws / ".bth" / "closures.toml").write_text("also not toml [[[\n", encoding="utf-8")

    caplog.set_level(logging.WARNING, logger="bathos.branch_records")
    scan = scan_catalog_branch_ancestry(ws, cat, project="proj-a")
    joined = " ".join(scan.notices)
    assert "broken.toml" in joined or "findings" in joined
    assert "closures.toml" in joined or "closures" in joined
    assert any(
        "toml" in rec.message.lower() or "finding" in rec.message.lower() for rec in caplog.records
    )
    assert any(
        "closure" in rec.message.lower() or "toml" in rec.message.lower() for rec in caplog.records
    )

    def _boom_runs(*_a, **_k):
        raise RuntimeError("duckdb lock on list_runs")

    monkeypatch.setattr("bathos.branch_records.list_runs", _boom_runs)
    caplog.clear()
    scan_runs = scan_catalog_branch_ancestry(ws, cat, project="proj-a")
    assert any("list_runs" in n or "catalog" in n.lower() for n in scan_runs.notices)
    assert any(
        "list_runs" in rec.message or "catalog" in rec.message.lower() for rec in caplog.records
    )

    monkeypatch.undo()
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj-a")

    def _boom_campaigns(*_a, **_k):
        raise RuntimeError("duckdb lock on list_campaigns")

    monkeypatch.setattr("bathos.campaigns.list_campaigns", _boom_campaigns)
    caplog.clear()
    scan_camps = scan_catalog_branch_ancestry(ws, cat, project="proj-a")
    assert any("list_campaigns" in n or "campaign" in n.lower() for n in scan_camps.notices)
    assert any(
        "list_campaigns" in rec.message or "campaign" in rec.message.lower()
        for rec in caplog.records
    )

    clean = _init_repo(tmp_path / "clean", slug="proj-clean")
    clean_scan = scan_catalog_branch_ancestry(clean, cat, project="proj-clean")
    assert not any("toml" in n.lower() or "closures" in n.lower() for n in clean_scan.notices)


def test_scan_catalog_branch_ancestry_malformed_supporting_runs_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ws = _init_repo(tmp_path / "repo", slug="proj-a")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.chdir(ws)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "proj-a")

    findings = ws / ".bth" / "findings"
    findings.mkdir(parents=True)
    (findings / "shape.toml").write_text(
        'id = "finding-shape"\nquestion_slug = "shape"\nstatus = "tentative"\n'
        "supporting_runs = 1\n",
        encoding="utf-8",
    )
    (ws / ".bth" / "closures.toml").write_text("avenues = 1\n", encoding="utf-8")

    caplog.set_level(logging.WARNING, logger="bathos.branch_records")
    scan = scan_catalog_branch_ancestry(ws, cat, project="proj-a")
    joined = " ".join(scan.notices)
    assert "supporting_runs" in joined
    assert "avenues" in joined
    assert any("supporting_runs" in rec.message for rec in caplog.records)
    assert any("avenues" in rec.message for rec in caplog.records)

    missing_closures = _init_repo(tmp_path / "no-closures", slug="proj-b")
    missing_scan = scan_catalog_branch_ancestry(missing_closures, cat, project="proj-b")
    assert not any("closures" in n.lower() for n in missing_scan.notices)
