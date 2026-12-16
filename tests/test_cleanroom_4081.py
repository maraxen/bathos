"""Regression tests for Debt #4081 clean-room first-slice open items."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from bathos.campaigns import add_run_to_campaign, conclude_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.mcp import campaign_attest_parity_tool
from bathos.parity import cleanroom_evidence as ce
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_policy import write_cleanroom_marker
from bathos.parity.cleanroom_session import CleanroomSessionError, open_session
from bathos.parity.declare import declare_parity_record
from bathos.parity.judgement import JudgementActor
from bathos.parity.store import ParityStore
from bathos.schema import Run
from bathos.sprint_audit import sprint_audit
from tests._parity_judgements import render_test_declaration

FIX = Path(__file__).parent / "fixtures" / "cleanroom"
PERSON = JudgementActor(kind="person", name="Test Owner")
S_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
S_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
D1 = "dsp_aaaaaaaaaaaaaaaa"
S_FIX = "11111111-1111-4111-8111-111111111111"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(root: Path, files: dict[str, str] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "author@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    for rel, text in (files or {"src/impl/a.py": "x = 1\n"}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


# ---------------------------------------------------------------- (1) nested worktree refusal


def test_4081_1_open_session_refuses_worktree_subdirectory_of_enclosing_repo(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "enclosing")
    subdir = repo / "src" / "impl"
    assert subdir.is_dir()

    store = ParityStore(tmp_path / "store")
    decl_text = render_test_declaration("rec-4081-1").replace(
        "third_party = false", 'third_party = false\npaths = ["src/impl"]'
    )
    decl_path = tmp_path / "rec-4081-1.parity.bth.toml"
    decl_path.write_text(decl_text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store.root, repo_root=repo)

    with pytest.raises(CleanroomSessionError) as exc:
        open_session(
            store,
            record_id="rec-4081-1",
            role="implementer",
            surface="claude-code",
            pair=SessionPair(S_A, ""),
            opened_by=PERSON,
            prompt_author=PERSON,
            worktree=subdir,
        )
    assert exc.value.code == "worktree_nested"

    # Isolated git worktree (even placed under a nested path) has its own root and succeeds.
    isolated_wt = tmp_path / "isolated_wt"
    _git(repo, "worktree", "add", "-q", str(isolated_wt))
    entry = open_session(
        store,
        record_id="rec-4081-1",
        role="implementer",
        surface="claude-code",
        pair=SessionPair(S_A, ""),
        opened_by=PERSON,
        prompt_author=PERSON,
        worktree=isolated_wt,
    )
    assert json.loads(entry.payload)["worktree"] == str(isolated_wt.resolve())


# ---------------------------------------------------------------- (2) truncated dispatch JSONL


def test_4081_2_truncated_last_dispatch_line_emits_finding(tmp_path: Path) -> None:
    fx = tmp_path / "fx"
    shutil.copytree(FIX, fx)
    records = fx / "dispatches.jsonl"
    orig = records.read_text(encoding="utf-8")
    records.write_text(orig + '{"kind":"join","dispatch_id":"dsp_trunc', encoding="utf-8")

    ev = ce.read_collector_evidence(
        SessionPair(S_FIX, D1),
        transcript=fx / "transcript_subagent.jsonl",
        dispatch_records=records,
    )
    assert ev["dispatch_last_line_truncated"] is True
    assert ce.dispatch_findings(ev) == ("dispatch_records_truncated",)
    assert "dispatch_records_truncated" in ce.evidence_findings(ev)
    # Valid lines before the truncated tail still bind normally
    assert (ev["mint_count"], ev["join_count"]) == (1, 1)

    # Clean file produces no truncation finding
    records.write_text(orig, encoding="utf-8")
    ev_clean = ce.read_collector_evidence(
        SessionPair(S_FIX, D1),
        transcript=fx / "transcript_subagent.jsonl",
        dispatch_records=records,
    )
    assert "dispatch_last_line_truncated" not in ev_clean
    assert ce.dispatch_findings(ev_clean) == ()


# ---------------------------------------------------------------- (6) F-10 _read_meta containment


def test_4081_6_read_meta_containment_rejects_escape_paths(tmp_path: Path) -> None:
    fx = tmp_path / "fx"
    shutil.copytree(FIX, fx)
    outside = tmp_path / "outside.meta.json"
    outside.write_text(json.dumps({"spawnDepth": 1, "parentAgentId": None}), encoding="utf-8")

    for bad_meta in ("../outside.meta.json", str(outside)):
        recs = [
            json.loads(line) for line in (fx / "dispatches.jsonl").read_text().splitlines() if line
        ]
        for r in recs:
            if r["kind"] == "join":
                r["meta_path"] = bad_meta
        (fx / "dispatches.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8"
        )
        ev = ce.read_collector_evidence(
            SessionPair(S_FIX, D1),
            transcript=fx / "transcript_subagent.jsonl",
            dispatch_records=fx / "dispatches.jsonl",
        )
        assert ev["spawn_depth"] is None
        assert ev["parent_agent_id_present"] is None
        assert ev["meta_sha256"] is None

    # Symlink inside fx pointing outside fx is also rejected
    sym = fx / "escape_link.meta.json"
    sym.symlink_to(outside)
    recs = [json.loads(line) for line in (fx / "dispatches.jsonl").read_text().splitlines() if line]
    for r in recs:
        if r["kind"] == "join":
            r["meta_path"] = "escape_link.meta.json"
    (fx / "dispatches.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8"
    )
    ev_sym = ce.read_collector_evidence(
        SessionPair(S_FIX, D1),
        transcript=fx / "transcript_subagent.jsonl",
        dispatch_records=fx / "dispatches.jsonl",
    )
    assert ev_sym["spawn_depth"] is None
    assert ev_sym["meta_sha256"] is None


# ---------------------------------------------------------------- (3) attest-parity non-mapping


def test_4081_3_attest_parity_handles_non_mapping_reference_parity_safely(
    tmp_path: Path,
) -> None:
    cat = tmp_path / "catalog"
    cat.mkdir()
    init_catalog(cat)
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    claim_path = tmp_path / "bad.claim.toml"
    claim_path.write_text(
        '[claim]\nheadline = "h"\nkill_condition = "k"\n'
        "kill_condition_satisfiable_by_null = false\n"
        '[[hypotheses]]\nid = "H_primary"\nlabel = "p"\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n'
        '[[confounds]]\nid = "C1"\nlabel = "c"\nreference_parity = "not_a_table"\n'
        "[[claim.discriminability]]\n"
        'hypothesis_a = "H_primary"\nhypothesis_b = "H_null"\n'
        'planned_run_label = "main"\npredicted_outcome = "discriminates"\n'
        "[claim.union_gate]\n",
        encoding="utf-8",
    )
    camp = create_campaign(con, name="c-bad", project_slug="p", mode="confirmation")
    con.execute(
        "UPDATE campaigns SET claim_path = ?, claim_sha256 = ? WHERE id = ?",
        [claim_path.name, "a" * 64, camp.id],
    )
    con.commit()
    con.close()

    res = campaign_attest_parity_tool(
        campaign_id=camp.id,
        parity_run_id="run_any",
        catalog_dir=str(cat),
        workspace_root=str(tmp_path),
    )
    assert "error" in res
    assert "must be a table" in res["error"]


# ---------------------------------------------------------------- (4) conclude mode None policy


def test_4081_4_conclude_mode_none_prints_refusal_without_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import bathos.claim as claim_mod
    from bathos.parity import cleanroom_claim as cc

    cat = tmp_path / "catalog"
    cat.mkdir()
    init_catalog(cat)
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    claim_path = tmp_path / "claim.bth.toml"
    claim_path.write_text(
        '[claim]\nheadline = "h"\nkill_condition = "k"\n'
        "kill_condition_satisfiable_by_null = false\n"
        '[[hypotheses]]\nid = "H_primary"\nlabel = "p"\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n'
        '[[confounds]]\nid = "C1"\nlabel = "plain"\n'
        "[[claim.discriminability]]\n"
        'hypothesis_a = "H_primary"\nhypothesis_b = "H_null"\n'
        'planned_run_label = "main"\npredicted_outcome = "discriminates"\n'
        "[claim.union_gate]\n",
        encoding="utf-8",
    )
    camp = create_campaign(con, name="c-none", project_slug="p", mode="exploration")
    claim_mod.register_claim(Path("claim.bth.toml"), camp.id, con, tmp_path)
    # Force DB mode=NULL to test legacy/None mode behavior
    con.execute("UPDATE campaigns SET mode = '', claim_mode = NULL WHERE id = ?", [camp.id])
    con.commit()
    run = Run(
        project_slug="p",
        command="python t.py",
        argv=["python", "t.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.fromisoformat(camp.started_at).replace(microsecond=0),
        status="completed",
        exit_code=0,
    )
    write_run(run, cat)
    con.close()
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    add_run_to_campaign(con, camp.id, run.id)

    refusal = cc.refusal_error(cc.check_claim_without_parity_run(registered=True), None)
    monkeypatch.setattr(
        claim_mod,
        "parity_confound_check",
        lambda *_a, **_k: {
            "confounds": [
                {
                    "id": "C1",
                    "label": "plain",
                    "status": "uncontrolled",
                    "regime_status": "not_declared",
                    "regime_mismatches": [],
                    "port_provenance_errors": [refusal],
                }
            ]
        },
    )
    conclude_campaign(con, camp.id, "pass", "done", workspace_root=tmp_path)
    out = capsys.readouterr().out
    assert cc.LINE_NOT_EVIDENCED in out
    row = con.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [camp.id]).fetchone()
    assert row is not None and row[0] == "pass"
    con.close()


# ---------------------------------------------------------------- (5) Signal 13 without reference_parity


def test_4081_5_sprint_audit_signal_13_checks_independence_without_reference_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.config import register_project

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    claim_rel = "claims/indep.claim.toml"
    (proj / "claims").mkdir()
    (proj / claim_rel).write_text(
        '[claim]\nheadline = "h"\nkill_condition = "k"\n'
        "kill_condition_satisfiable_by_null = false\n"
        '[[hypotheses]]\nid = "H_primary"\nlabel = "p"\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n'
        '[[confounds]]\nid = "C1"\nlabel = "baseline"\nclean_room = true\n'
        "[[claim.discriminability]]\n"
        'hypothesis_a = "H_primary"\nhypothesis_b = "H_null"\n'
        'planned_run_label = "main"\npredicted_outcome = "discriminates"\n'
        "[claim.union_gate]\n",
        encoding="utf-8",
    )

    cat = tmp_path / "catalog"
    cat.mkdir()
    init_catalog(cat)
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    con.execute(
        "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at, claim_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            "camp_s13",
            "demo",
            "S13 Campaign",
            "confirmation",
            "concluded",
            datetime.now(UTC).isoformat(),
            claim_rel,
        ],
    )
    con.commit()
    con.close()

    monkeypatch.setattr("bathos.config.PROJECTS_REGISTRY", tmp_path / "projects.toml")
    monkeypatch.chdir(proj)
    register_project(slug="demo", catalog_dir=cat)
    report = sprint_audit(hours=24)
    anomalies = report["audit_results"]["demo"]["anomalies"]
    assert any("uncontrolled reference_parity confound" in a for a in anomalies), anomalies


# ---------------------------------------------------------------- (7) AC-1.9 WP24 wired verification


def test_4081_7_ac19_wp24_marked_worktree_refuses_open_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "wt")
    store = ParityStore(tmp_path / "store")
    decl_text = render_test_declaration("rec-4081-7").replace(
        "third_party = false", 'third_party = false\npaths = ["src/impl"]'
    )
    decl_path = tmp_path / "rec-4081-7.parity.bth.toml"
    decl_path.write_text(decl_text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store.root, repo_root=repo)

    write_cleanroom_marker(
        repo,
        record_id="rec-4081-7",
        deny_policy_sha256="a" * 64,
        mode="enforce",
        parity_store=store.root,
    )
    monkeypatch.chdir(repo)
    with pytest.raises(CleanroomSessionError) as exc:
        open_session(
            store,
            record_id="rec-4081-7",
            role="implementer",
            surface="claude-code",
            pair=SessionPair(S_B, ""),
            opened_by=PERSON,
            prompt_author=PERSON,
            worktree=repo,
        )
    assert exc.value.code == "CLEANROOM_SELF_REGISTRATION"
