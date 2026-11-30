"""Regression tests for #3372 (index.db rebuild safety) and #3371 (output_copy.recorded fold + bth repair)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import duckdb
import pytest

from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.index import connect_read, index_db_path
from bathos.mcp import compact_tool, repair_tool
from bathos.repair import repair, scan
from bathos.runlog.envelope import build_envelope
from bathos.runlog.fold_output_copies import copy_id_for
from bathos.runlog.ingest import (
    IndexRebuildDataLossError,
    IndexRebuildScopeError,
    discover_roots,
    rebuild_index,
    run_ingest,
)
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, read_project_id, register_main_root
from bathos.runlog.writer import reset_writers_for_test
from bathos.verify import verify_runlog
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _isolated_runlog_env(bathos_test_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("BTH_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("BTH_LOG_MODE", raising=False)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.delenv("BTH_PROJECT_ID", raising=False)
    monkeypatch.delenv("BTH_NO_INGEST", raising=False)
    yield bathos_test_home
    reset_writers_for_test()


def _make_project(tmp_path: Path, slug: str, *, register: bool = True) -> tuple[Path, str]:
    repo = tmp_path / slug
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\nroot = "{repo}"\n')
    assign_project_id(repo)
    pid = read_project_id(repo / ".bth.toml")
    assert pid is not None
    if register:
        register_main_root(repo)
    return repo, pid


def _enable_log_mode(catalog_dir: Path, attempt: str = "1") -> None:
    catalog_dir.mkdir(parents=True, exist_ok=True)
    cutover_marker_path(catalog_dir).write_text(
        json.dumps({"at": "2026-01-01T00:00:00Z", "bathos": "test", "attempt": attempt, "segments": []})
    )


def _run_events(
    run_id: str,
    *,
    slug: str,
    main_root: Path,
    project_id: str | None,
    ts: str = "2026-01-01T00:00:00.000000Z",
    origin: str = "live",
) -> list[dict]:
    started = build_envelope(
        kind="run.started",
        entity=[run_id],
        data={
            "project_slug": slug,
            "command": f"python {slug}.py",
            "argv": ["python", f"{slug}.py"],
            "git_hash": "a" * 40,
            "git_branch": "main",
            "git_dirty": False,
            "campaign_id": None,
            "agent_mode": "manual",
        },
        main_root=main_root,
        worktree_root=main_root,
        project=slug,
        project_id=project_id,
        writer="w1",
        seq=1,
        ts=ts,
        eid=f"e-start-{run_id}",
        origin=origin,
    )
    finished = build_envelope(
        kind="run.finished",
        entity=[run_id],
        data={
            "id": run_id,
            "status": "completed",
            "exit_code": 0,
            "duration_s": 1.0,
            "output_paths": [],
            "outcome": "pass",
            "outcome_error_reason": "",
            "outcome_is_residual": False,
            "adversarial_check_status": "",
            "timestamp": ts,
        },
        main_root=main_root,
        worktree_root=main_root,
        project=slug,
        project_id=project_id,
        writer="w1",
        seq=2,
        ts=ts,
        eid=f"e-finish-{run_id}",
        origin=origin,
    )
    return [started, finished]


def _write_jsonl(seg_path: Path, envelopes: list[dict]) -> None:
    seg_path.parent.mkdir(parents=True, exist_ok=True)
    seg_path.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in envelopes))


# ---------------------------------------------------------------------------
# #3372: index.db rebuild discovers all segments and fails closed on loss
# ---------------------------------------------------------------------------


def test_rebuild_index_preserves_cross_project_imported_and_import_staging_segments(
    tmp_path: Path, bathos_test_home: Path
) -> None:
    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog, attempt="attempt-current")

    repo_a, pid_a = _make_project(tmp_path, "proj-a")
    repo_b, pid_b = _make_project(tmp_path, "proj-b")

    # 1. Local project logs for proj-a and proj-b
    _write_jsonl(
        repo_a / ".bth" / "log" / "seg-a.jsonl",
        _run_events("run-a", slug="proj-a", main_root=repo_a, project_id=pid_a),
    )
    _write_jsonl(
        repo_b / ".bth" / "log" / "seg-b.jsonl",
        _run_events("run-b", slug="proj-b", main_root=repo_b, project_id=pid_b),
    )

    # 2. Cross-project imported segment under proj-b/.bth/log/imported/<host>/
    _write_jsonl(
        repo_b / ".bth" / "log" / "imported" / "cluster1" / "run-b-imp.jsonl",
        _run_events("run-b-imp", slug="proj-b", main_root=Path("/remote/proj-b"), project_id=pid_b),
    )

    # 3. Global unaffiliated cross-project imported segment under ~/.bth/log/imported/<slug>/<host>/
    _write_jsonl(
        bathos_test_home / ".bth" / "log" / "imported" / "proj-c" / "cluster2" / "run-c-imp.jsonl",
        _run_events("run-c-imp", slug="proj-c", main_root=Path("/remote/proj-c"), project_id=None),
    )

    # 4. import-staging segment from a DIFFERENT attempt than cutover.json ("attempt-older")
    _write_jsonl(
        bathos_test_home
        / ".bth"
        / "log"
        / "import-staging"
        / "attempt-older"
        / "project"
        / "deadbeef"
        / "staged.jsonl",
        _run_events("run-staged", slug="proj-d", main_root=tmp_path / "proj-d", project_id="pid-d"),
    )

    roots = discover_roots(catalog)
    assert any(rk == "staging" and "attempt-older/" in rid for rk, rid, _ in roots)

    report = run_ingest(catalog)
    assert report.new_events == 10

    rebuilt = rebuild_index(catalog)
    assert rebuilt.new_events == 10

    con = connect_read(catalog)
    try:
        run_ids = {r[0] for r in con.execute("SELECT id FROM runs").fetchall()}
        ev_count = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        con.close()

    assert run_ids == {"run-a", "run-b", "run-b-imp", "run-c-imp", "run-staged"}
    assert ev_count == 10
    assert list(catalog.glob("index.db.bak-*"))

    # Also test via `bth compact --rebuild-index` CLI
    cli_res = runner.invoke(app, ["compact", "--catalog-dir", str(catalog), "--rebuild-index"])
    assert cli_res.exit_code == 0, cli_res.output
    payload = json.loads(cli_res.output)
    assert payload["log_mode"] is True
    assert payload["ingested"] == 10


def test_rebuild_index_negative_control_refuses_when_runs_or_projects_would_drop(
    tmp_path: Path, bathos_test_home: Path
) -> None:
    import shutil

    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog)
    repo_a, pid_a = _make_project(tmp_path, "proj-a")
    repo_b, pid_b = _make_project(tmp_path, "proj-b")

    _write_jsonl(
        repo_a / ".bth" / "log" / "seg-a.jsonl",
        _run_events("run-a", slug="proj-a", main_root=repo_a, project_id=pid_a),
    )
    _write_jsonl(
        repo_b / ".bth" / "log" / "seg-b.jsonl",
        _run_events("run-b", slug="proj-b", main_root=repo_b, project_id=pid_b),
    )
    run_ingest(catalog)

    # Simulate partial scope: remove proj-b's segments on disk and unregister it from projects.toml
    shutil.rmtree(repo_b / ".bth" / "log")
    projects_toml = bathos_test_home / ".bth" / "projects.toml"
    text = projects_toml.read_text()
    # Keep only proj-a in registry
    assert "proj-b" in text
    shutil.rmtree(repo_b)
    from bathos.runlog.project_id import prune_vanished_roots

    prune_vanished_roots()

    # Fail closed: rebuild must refuse and leave existing index.db untouched
    with pytest.raises(IndexRebuildDataLossError, match="would drop data"):
        rebuild_index(catalog)

    assert EXCEPTION_TO_CODE["IndexRebuildDataLossError"] == BathosErrorCode.INDEX_REBUILD_DATA_LOSS

    # Also via compact(rebuild_index=True)
    with pytest.raises(IndexRebuildDataLossError, match="would drop data"):
        compact(catalog, rebuild_index=True)

    # Existing index.db still retains both runs and all 4 events; no .tmp leaked
    assert not list(catalog.glob("index.db.*.tmp"))
    con = connect_read(catalog)
    try:
        run_ids = {r[0] for r in con.execute("SELECT id FROM runs").fetchall()}
        ev_count = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        con.close()
    assert run_ids == {"run-a", "run-b"}
    assert ev_count == 4

    # Explicit override succeeds when requested
    override_res = compact_tool(catalog_dir=str(catalog), rebuild_index=True, allow_data_loss=True)
    assert override_res["ingested"] == 2
    con = connect_read(catalog)
    try:
        assert {r[0] for r in con.execute("SELECT id FROM runs").fetchall()} == {"run-a"}
    finally:
        con.close()


def test_rebuild_index_refuses_outside_full_catalog_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog)
    _make_project(tmp_path, "proj-a")

    monkeypatch.setenv("SLURM_JOB_ID", "99999")
    with pytest.raises(IndexRebuildScopeError, match="full-catalog rebuild scope"):
        rebuild_index(catalog)
    monkeypatch.delenv("SLURM_JOB_ID")

    monkeypatch.setenv("BTH_NO_INGEST", "1")
    with pytest.raises(IndexRebuildScopeError, match="full-catalog rebuild scope"):
        rebuild_index(catalog)

    assert EXCEPTION_TO_CODE["IndexRebuildScopeError"] == BathosErrorCode.INDEX_REBUILD_SCOPE_REFUSED


def test_compact_force_rebuild_error_and_skill_docs_warn_against_deleting_index_db(
    tmp_path: Path,
) -> None:
    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog)
    _make_project(tmp_path, "proj-a")

    with pytest.raises(ValueError, match="log mode") as exc_info:
        compact(catalog, force_rebuild=True)
    msg = str(exc_info.value)
    assert "Do NOT delete index.db" in msg
    assert "--rebuild-index" in msg

    skill = (Path(__file__).resolve().parents[1] / "agent_assets" / "skills" / "using-bathos" / "SKILL.md").read_text()
    assert "Never delete `index.db` directly" in skill
    assert "--rebuild-index" in skill


# ---------------------------------------------------------------------------
# #3371: output_copy.recorded fold + bth repair fold-parity check & refold
# ---------------------------------------------------------------------------


def _output_copy_recorded_envelope(
    *,
    run_id: str,
    copy_id: str,
    repo: Path,
    pid: str,
    host: str = "h1",
    profile: str = "cold-s3",
    path: str = "/cold/proj/run.tar.zst",
    ts: str = "2026-01-01T00:05:00.000000Z",
    eid: str = "e-oc-rec-1",
    entity: list[str] | None = None,
) -> dict:
    return build_envelope(
        kind="output_copy.recorded",
        entity=entity if entity is not None else [run_id, copy_id],
        data={
            "run_id": run_id,
            "copy_id": copy_id,
            "tier": "cold",
            "profile": profile,
            "host": host,
            "path": path,
            "config_layer": "project",
            "archive_sha256": "a" * 64,
            "manifest_sha256": "b" * 64,
            "archive_size_bytes": 123,
            "state": "verified",
            "verified_at": ts,
            "recorded_at": ts,
        },
        main_root=repo,
        worktree_root=repo,
        project="proj",
        project_id=pid,
        writer="w1",
        seq=3,
        ts=ts,
        eid=eid,
    )


def test_output_copy_recorded_self_heals_if_already_stored_and_handles_single_entity(
    tmp_path: Path,
) -> None:
    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog)
    repo, pid = _make_project(tmp_path, "proj")

    cid1 = copy_id_for("run-1", "h1", "cold-s3", "/cold/proj/run-1.tar.zst")
    cid2 = copy_id_for("run-2", "h1", "cold-s3", "/cold/proj/run-2.tar.zst")
    ev1 = _output_copy_recorded_envelope(
        run_id="run-1", copy_id=cid1, repo=repo, pid=pid, path="/cold/proj/run-1.tar.zst", eid="e-oc-1"
    )
    # Single-element entity fallback (copy_id carried in data)
    ev2 = _output_copy_recorded_envelope(
        run_id="run-2",
        copy_id=cid2,
        repo=repo,
        pid=pid,
        path="/cold/proj/run-2.tar.zst",
        eid="e-oc-2",
        entity=["run-2"],
    )
    _write_jsonl(
        repo / ".bth" / "log" / "seg.jsonl",
        [
            *_run_events("run-1", slug="proj", main_root=repo, project_id=pid),
            *_run_events("run-2", slug="proj", main_root=repo, project_id=pid),
            ev1,
            ev2,
        ],
    )
    run_ingest(catalog)

    con = connect_read(catalog)
    try:
        rows = {
            r[0]: r[1]
            for r in con.execute("SELECT copy_id, state FROM output_copies").fetchall()
        }
    finally:
        con.close()
    assert rows == {cid1: "verified", cid2: "verified"}

    # Simulate an unfolded stored output_copy.recorded event in events with watermark already past it
    con_rw = duckdb.connect(str(index_db_path(catalog)))
    con_rw.execute("DELETE FROM output_copies WHERE copy_id = ?", [cid1])
    con_rw.execute("CHECKPOINT")
    con_rw.close()

    # Next ingest detects the stored output_copy.recorded missing from output_copies and refolds it
    run_ingest(catalog)
    con = connect_read(catalog)
    try:
        rows = {
            r[0]: r[1]
            for r in con.execute("SELECT copy_id, state FROM output_copies").fetchall()
        }
    finally:
        con.close()
    assert rows == {cid1: "verified", cid2: "verified"}


def test_repair_detects_and_refolds_unfolded_output_copy_recorded_dry_run_vs_apply(
    tmp_path: Path,
) -> None:
    catalog = tmp_path / "catalog"
    _enable_log_mode(catalog)
    repo, pid = _make_project(tmp_path, "proj")

    cid = copy_id_for("run-oc", "h1", "cold-s3", "/cold/proj/run-oc.tar.zst")
    oc_ev = _output_copy_recorded_envelope(
        run_id="run-oc", copy_id=cid, repo=repo, pid=pid, path="/cold/proj/run-oc.tar.zst"
    )
    _write_jsonl(
        repo / ".bth" / "log" / "seg.jsonl",
        [*_run_events("run-oc", slug="proj", main_root=repo, project_id=pid), oc_ev],
    )
    run_ingest(catalog)
    assert verify_runlog(catalog).ok is True

    # Break fold parity: remove row from output_copies while event remains in events
    con_rw = duckdb.connect(str(index_db_path(catalog)))
    con_rw.execute("DELETE FROM output_copies")
    con_rw.execute("CHECKPOINT")
    con_rw.close()

    broken = verify_runlog(catalog)
    assert broken.ok is False
    assert any(f["type"] == "output_copies_fold_mismatch" for f in broken.stats["findings"])

    # Dry-run scan & CLI --dry-run must detect without mutating
    actions, _warnings = scan(catalog, tier="warm")
    assert any(a.action == "refold_output_copies" and a.dry_run for a in actions)

    cli_dry = runner.invoke(app, ["repair", "--catalog-dir", str(catalog), "--tier", "warm", "--dry-run"])
    assert cli_dry.exit_code == 0, cli_dry.output
    dry_payload = json.loads(cli_dry.output)
    assert dry_payload["dry_run"] is True
    assert any(a["action"] == "refold_output_copies" for a in dry_payload["actions"])

    # Negative control: row is still missing after dry-run
    con = connect_read(catalog)
    try:
        assert con.execute("SELECT COUNT(*) FROM output_copies").fetchone()[0] == 0
    finally:
        con.close()
    assert verify_runlog(catalog).ok is False

    # Apply via CLI --apply (wired through repair_tool -> repair)
    cli_apply = runner.invoke(app, ["repair", "--catalog-dir", str(catalog), "--tier", "warm", "--apply"])
    assert cli_apply.exit_code == 0, cli_apply.output
    apply_payload = json.loads(cli_apply.output)
    assert apply_payload["dry_run"] is False
    assert any(
        a["action"] == "refold_output_copies" and a["dry_run"] is False
        for a in apply_payload["actions"]
    )

    # Row is now restored and verify_runlog passes
    con = connect_read(catalog)
    try:
        row = con.execute(
            "SELECT copy_id, run_id, tier, profile, host, path, state FROM output_copies"
        ).fetchone()
    finally:
        con.close()
    assert row == (cid, "run-oc", "cold", "cold-s3", "h1", "/cold/proj/run-oc.tar.zst", "verified")
    assert verify_runlog(catalog).ok is True

    # Idempotent re-run: no remaining refold actions
    second = repair_tool(catalog_dir=str(catalog), tier="warm", apply=True)
    assert not [a for a in second["actions"] if a["action"] == "refold_output_copies"]
    # Also exercise repair(..., apply=True) directly
    manifest = repair(catalog, tier="warm", apply=True)
    assert not [a for a in manifest.actions if a.action == "refold_output_copies"]
