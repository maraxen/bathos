"""End-to-end tests for addendum `supersedes_claim` banners across ALL read/cite/review/viz surfaces (#3352)."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from bathos.campaign_report import CampaignReport
from bathos.campaigns import (
    add_run_to_campaign,
    connect_catalog_db,
    create_campaign,
    emit_campaign_report,
    get_campaign,
    review_campaign,
)
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.cli_render import render_or_exit
from bathos.compact import compact
from bathos.findings import create_finding
from bathos.linter import IssueSeverity, check_negative_verdicts
from bathos.mcp import (
    campaign_review_tool,
    campaign_show_tool,
    cite_run_tool,
    doc_inspect_tool,
    finding_get_tool,
    finding_list_tool,
    get_run_tool,
    postmortem_get_tool,
    verdict_get_tool,
    verdict_list_tool,
)
from bathos.rich_fmt import render_campaign_review, render_run_detail
from bathos.schema import Run
from bathos.verdicts import VerdictAddendumInvalidError, parse_addendum_file
from tests._cyclopts_runner import CyclopticRunner

cli_runner = CyclopticRunner()


def _setup_superseded_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "asr"\nroot = "{repo}"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    git_hash = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    cat = repo / ".bth" / "catalog"
    init_catalog(cat)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "asr")

    run_id = "823263b5-4746-4b66-a94a-390b3e57bcf2"
    run = Run(
        id=run_id,
        project_slug="asr",
        command="python screen_n8.py",
        argv=["python", "screen_n8.py"],
        git_hash=git_hash,
        git_branch="main",
        git_dirty=False,
        status="completed",
        outcome="information_floor",
        stage_name="validation",
        epistemic_class="confirmatory",
    )
    write_run(run, cat)
    compact(cat)

    db = connect_catalog_db(cat, read_only=False)
    assert db is not None
    try:
        camp = create_campaign(
            db,
            name="B-03 true-tree screen",
            project_slug="asr",
            mode="exploration",
            catalog_dir=cat,
        )
        add_run_to_campaign(db, camp.id, run_id, catalog_dir=cat)
        campaign = get_campaign(db, camp.id, catalog_dir=cat)
    finally:
        db.close()

    finding = create_finding(
        question_slug="b03-lba-floor",
        question="Is L300_mu5.0_lba an information floor?",
        answer="JC likelihood prefers true tree on 23% of NJ-wrong units",
        supporting_runs=[run_id],
        status="tentative",
        catalog_dir=cat,
        workspace_root=repo,
    )

    pm_dir = repo / ".bth" / "postmortems"
    pm_dir.mkdir(parents=True, exist_ok=True)
    pm_path = pm_dir / "run_823263b5.bth.postmortem.toml"
    pm_path.write_text(
        f"""run_id = "{run_id}"
format = 2

[postmortem]
hypothesis_status = "refuted"
verdict_override = "none"
failure_class = "instrument_or_fitter"
establishing_control = "run:1482744e-e2db-4740-8381-0ec2220f31d7"
summary = "3-restart fitter left true topology suboptimal."
status = "submitted"
""",
        encoding="utf-8",
    )

    praxia_vdir = repo / ".praxia" / "verdicts"
    praxia_vdir.mkdir(parents=True, exist_ok=True)
    parent_verdict = praxia_vdir / "program_b_true_tree_screen_n8_verdict.toml"
    parent_verdict.write_text(
        f"""schema_version = "1.0"
id = "program_b_true_tree_screen_n8_verdict"
locked = true
outcome = "information_floor"
verdict_kind = "negative"
closure_strength = "instrument-caveated"
reopen_condition = "Re-score likelihood preference with a stronger symmetric fitter"
variables_never_varied = ["branch_length_fitter_restarts=3"]
failure_class = "instrument_or_fitter"
establishing_control = "run:1482744e-e2db-4740-8381-0ec2220f31d7"
run_ids = ["{run_id}"]
campaign_ids = ["{camp.id}"]
finding_ids = ["{finding.id}", "{finding.question_slug}"]
postmortem_paths = [".bth/postmortems/run_823263b5.bth.postmortem.toml"]

[scope]
n = 8
L = 300
model = "JC"
regime = "LBA"
synthetic_or_real = "synthetic"
""",
        encoding="utf-8",
    )

    addendum = praxia_vdir / "program_b_true_tree_screen_n8_verdict_addendum_261105.toml"
    addendum.write_text(
        """[addendum]
id = "b03-addendum-261105"
sprint_id = "B-03"
addendum_date = "2026-11-05"
supersedes = false
amends = ".praxia/verdicts/program_b_true_tree_screen_n8_verdict.toml"
supersedes_claim = "information floor"
reason = "3-restart least-squares fitter left true topology below generating LL on 25% of units; information floor claim retracted."

[addendum.evidence]
runs = ["1482744e-e2db-4740-8381-0ec2220f31d7"]
""",
        encoding="utf-8",
    )

    docs_dir = repo / ".bth" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    doc_path = docs_dir / "b03_decision.md"
    doc_path.write_text(
        f"---\nstatus: active\nrun_id: {run_id}\ncampaign_id: {camp.id}\n---\n\n# Decision\n\nRelies on Run {run_id[:8]}.\n",
        encoding="utf-8",
    )

    return {
        "repo": repo,
        "cat": cat,
        "run": run,
        "run_id": run_id,
        "campaign": campaign,
        "campaign_id": camp.id,
        "finding": finding,
        "pm_path": pm_path,
        "parent_verdict": parent_verdict,
        "addendum": addendum,
        "doc_path": doc_path,
    }


def _assert_banner_present(banners: list[dict]) -> None:
    assert len(banners) >= 1
    joined = "\n".join(str(b.get("banner_text", "")) for b in banners)
    assert "b03-addendum-261105" in joined
    assert "information floor" in joined
    assert "SUPERSEDED CLAIM BANNER" in joined


def test_addendum_supersedes_claim_banners_across_all_read_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fx = _setup_superseded_fixture(tmp_path, monkeypatch)
    repo: Path = fx["repo"]
    cat: Path = fx["cat"]
    run: Run = fx["run"]
    run_id: str = fx["run_id"]
    camp_id: str = fx["campaign_id"]
    campaign = fx["campaign"]

    # 1. verdict_get + verdict_list (CLI & MCP)
    vg = verdict_get_tool("program_b_true_tree_screen_n8_verdict", workspace_root=str(repo))
    assert vg["ok"] is True
    assert vg["is_superseded"] is True
    assert "information floor" in vg["superseded_claims"]
    _assert_banner_present(vg["supersession_banners"])
    assert "information floor" in vg["message"]

    vl = verdict_list_tool(workspace_root=str(repo))
    assert vl["ok"] is True
    assert vl["is_superseded"] is True
    _assert_banner_present(vl["supersession_banners"])
    assert "information floor" in vl["message"]
    assert "b03-addendum-261105" in vl["message"]

    # 2. doc_inspect
    di = doc_inspect_tool(".bth/docs/b03_decision.md", workspace_root=str(repo))
    assert di["ok"] is True
    assert di["is_superseded"] is True
    _assert_banner_present(di["supersession_banners"])
    assert "information floor" in di["message"]

    # 3. finding_get + finding_list (with workspace_root="" fallback!)
    fg = finding_get_tool("b03-lba-floor", catalog_dir=str(cat), workspace_root="")
    assert fg["is_superseded"] is True
    _assert_banner_present(fg["supersession_banners"])
    assert "information floor" in fg["message"]

    fl = finding_list_tool(catalog_dir=str(cat), workspace_root="")
    assert fl["is_superseded"] is True
    _assert_banner_present(fl["supersession_banners"])
    assert "information floor" in fl["message"]

    # 4. postmortem_get
    pm_res = postmortem_get_tool(run_id=run_id, workspace_root=str(repo))
    assert pm_res["is_superseded"] is True
    _assert_banner_present(pm_res["supersession_banners"])

    # 5. get_run (with project_root="" fallback!) + render_run_detail
    gr = get_run_tool(run_id=run_id, catalog_dir=str(cat), project_root="")
    assert gr["is_superseded"] is True
    _assert_banner_present(gr["supersession_banners"])

    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120)
    render_run_detail(run, console=con, catalog_dir=cat, workspace_root=repo)
    assert "SUPERSEDED CLAIM BANNER" in buf.getvalue()
    assert "information floor" in buf.getvalue()
    assert "b03-addendum-261105" in buf.getvalue()

    # 6. cite_run (markdown AND json, even when workspace_root == "")
    cite_md = cite_run_tool(run_id=run_id, catalog_dir=str(cat), format="markdown", workspace_root="")
    assert "SUPERSEDED CLAIM" in cite_md["citation"]
    assert "information floor" in cite_md["citation"]
    assert "b03-addendum-261105" in cite_md["citation"]
    _assert_banner_present(cite_md["supersession_banners"])

    cite_json = cite_run_tool(run_id=run_id, catalog_dir=str(cat), format="json", workspace_root="")
    parsed_json = json.loads(cite_json["citation"])
    assert "information floor" in parsed_json["superseded_claims"]
    assert "b03-addendum-261105" in parsed_json["supersession_banner"]
    _assert_banner_present(parsed_json["supersession_banners"])
    _assert_banner_present(cite_json["supersession_banners"])

    # 7. campaign_show + review_campaign + render_campaign_review + emit_campaign_report
    cs = campaign_show_tool(campaign_id=camp_id, catalog_dir=str(cat), workspace_root="")
    assert cs["is_superseded"] is True
    _assert_banner_present(cs["supersession_banners"])
    assert cs["verdict_summary"]["verdict_count"] >= 1
    assert "program_b_true_tree_screen_n8_verdict" in {
        v["id"] for v in cs["verdict_summary"]["verdicts"]
    }

    cr = campaign_review_tool(campaign_id=camp_id, catalog_dir=str(cat), workspace_root="")
    assert cr["is_superseded"] is True
    _assert_banner_present(cr["supersession_banners"])

    rev_buf = io.StringIO()
    rev_con = Console(file=rev_buf, force_terminal=False, width=120)
    render_campaign_review(campaign, cr, console=rev_con)
    assert "SUPERSEDED CLAIM BANNER" in rev_buf.getvalue()
    assert "information floor" in rev_buf.getvalue()

    db = connect_catalog_db(cat, read_only=True)
    assert db is not None
    try:
        emit_campaign_report(db, str(cat), camp_id)
        review_direct = review_campaign(db, camp_id, catalog_dir=cat)
        assert review_direct["is_superseded"] is True
    finally:
        db.close()

    report_path = cat / "sidecars" / camp_id / "campaign_report.json"
    report = CampaignReport.read_report(report_path)
    _assert_banner_present(report.supersession_banners)
    assert len(report.verdict_metadata) >= 1
    assert "program_b_true_tree_screen_n8_verdict" in {
        v["id"] for v in report.verdict_metadata
    }

    # 8. Viz HTML report + FastAPI server
    from bathos.viz.html import render_html_report
    from bathos.viz.server import create_app

    html = render_html_report([run], campaigns=[campaign], catalog_dir=cat)
    assert "SUPERSEDED CLAIM BANNER" in html
    assert "information floor" in html
    assert "b03-addendum-261105" in html

    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    web_app = create_app([run], campaigns=[campaign], workspace_root=repo)
    client = fastapi_testclient.TestClient(web_app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "information floor" in resp.text
    assert "b03-addendum-261105" in resp.text

    # 9. CLI stderr rendering + CLI commands
    capsys.readouterr()
    render_or_exit(vg)
    captured = capsys.readouterr()
    assert "SUPERSEDED CLAIM BANNER" in captured.err
    assert "information floor" in captured.err

    cli_ls = cli_runner.invoke(app, ["verdict", "ls", "--workspace-root", str(repo)])
    assert cli_ls.exit_code == 0
    assert "information floor" in cli_ls.output

    cli_doc = cli_runner.invoke(app, ["doc", "inspect", ".bth/docs/b03_decision.md", "--workspace-root", str(repo)])
    assert cli_doc.exit_code == 0
    assert "information floor" in cli_doc.output

    # 10. Rule N6 unacknowledged superseded claim warning in linter
    lint_issues = check_negative_verdicts(repo)
    assert any(
        i.issue == "superseded_claim_unacknowledged" and i.severity == IssueSeverity.WARNING
        for i in lint_issues
    )


def test_negative_control_non_retracting_or_absent_addendum_emits_no_banners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _setup_superseded_fixture(tmp_path, monkeypatch)
    repo: Path = fx["repo"]
    cat: Path = fx["cat"]
    run_id: str = fx["run_id"]
    camp_id: str = fx["campaign_id"]
    addendum: Path = fx["addendum"]

    # Case A: addendum with supersedes=false and empty supersedes_claim=[]
    addendum.write_text(
        """[addendum]
id = "b03-note-only"
amends = ".praxia/verdicts/program_b_true_tree_screen_n8_verdict.toml"
supersedes = false
supersedes_claim = []
reason = "Clarifying metadata note without retracting any claim."
""",
        encoding="utf-8",
    )

    vg = verdict_get_tool("program_b_true_tree_screen_n8_verdict", workspace_root=str(repo))
    assert vg["is_superseded"] is False
    assert vg["supersession_banners"] == []

    fg = finding_get_tool("b03-lba-floor", catalog_dir=str(cat), workspace_root=str(repo))
    assert fg["is_superseded"] is False
    assert fg["supersession_banners"] == []

    cite_md = cite_run_tool(run_id=run_id, catalog_dir=str(cat), format="markdown", workspace_root=str(repo))
    assert cite_md["is_superseded"] is False
    assert cite_md["supersession_banners"] == []
    assert "SUPERSEDED CLAIM" not in cite_md["citation"]

    cr = campaign_review_tool(campaign_id=camp_id, catalog_dir=str(cat), workspace_root=str(repo))
    assert cr["is_superseded"] is False
    assert cr["supersession_banners"] == []

    # Case B: addendum removed completely
    addendum.unlink()
    vg2 = verdict_get_tool("program_b_true_tree_screen_n8_verdict", workspace_root=str(repo))
    assert vg2["is_superseded"] is False
    assert vg2["supersession_banners"] == []


def test_malformed_addendum_rejected(tmp_path: Path) -> None:
    p1 = tmp_path / "empty_reason.toml"
    p1.write_text(
        """[addendum]
amends = "parent-v"
supersedes_claim = "information floor"
reason = ""
""",
        encoding="utf-8",
    )
    with pytest.raises(VerdictAddendumInvalidError, match="reason"):
        parse_addendum_file(p1, workspace_root=tmp_path)

    p2 = tmp_path / "bad_claim_type.toml"
    p2.write_text(
        """[addendum]
amends = "parent-v"
supersedes_claim = ["valid claim", ""]
reason = "Valid reason"
""",
        encoding="utf-8",
    )
    with pytest.raises(VerdictAddendumInvalidError, match="supersedes_claim"):
        parse_addendum_file(p2, workspace_root=tmp_path)
