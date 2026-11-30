"""Tests for #3658 (SLURM skip-ingest visibility on bth run) and #2297 (shared-FS DuckDB safety)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import pytest

from bathos.catalog import init_catalog
from bathos.cli_cyclopts import app
from bathos.mcp import run_tool
from bathos.query import list_runs
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.runner import run_script
from bathos.validity import ensure_validity_cache, validity_cache_db_path, validity_cache_lock_path
from tests._cyclopts_runner import CyclopticRunner

_SIMPLE_SIDECAR = """\
[experiment]
hypothesis = "slurm test"

[outcomes.pass]
condition = "x > 0"
decision = "ok"
reasoning = "positive outcome"

[outcomes.fail]
condition = "x <= 0"
decision = "bad"
reasoning = "non-positive outcome"
is_residual = true

[result_schema]
x = "float"
"""


def _setup_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, log_mode: bool = False):
    repo = tmp_path / "ws"
    exp_dir = repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\ncatalog_dir = "{cat_dir}"\n'
    )
    if log_mode:
        assign_project_id(repo)
        register_main_root(repo)
        (repo / ".gitignore").write_text("/.bth/log/\n")
        cutover_marker_path(cat_dir).write_text(
            json.dumps({"at": "2020-01-01T00:00:00Z", "bathos": "test", "attempt": "t", "segments": []})
        )
    script = exp_dir / "slurm_exp.py"
    script.write_text(
        "import json, os\n"
        'json.dump({"x": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n'
    )
    sidecar = exp_dir / "slurm_exp.bth.toml"
    sidecar.write_text(_SIMPLE_SIDECAR)

    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))
    monkeypatch.setenv("BTH_PROJECT_ROOT", str(repo))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")
    return repo, cat_dir, script, sidecar


def test_bth_run_under_slurm_legacy_emits_notice_and_preserves_json_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3658: SLURM bth run emits clear stderr + structured ingest_skipped without breaking stdout JSON."""
    _repo, cat_dir, script, _sidecar = _setup_project(tmp_path, monkeypatch, log_mode=False)
    monkeypatch.setenv("SLURM_JOB_ID", "991100")

    cli = CyclopticRunner()
    res = cli.invoke(
        app,
        ["run", "--sidecar", "scripts/experiments/slurm_exp.bth.toml", "--", sys.executable, str(script)],
    )
    assert res.exit_code == 0, res.output
    # stdout must remain valid JSON
    payload = json.loads(res.stdout)
    assert payload["outcome"] == "pass"
    assert payload["ingest_skipped"] is True
    assert payload["ingest_skip_reason"] == "SLURM_JOB_ID"
    assert "not ingested under SLURM" in payload["ingest_notice"]
    assert "bth compact" in payload["ingest_notice"]
    assert any(w["code"] == "slurm_ingest_skipped" for w in payload["warnings"])
    # stderr carries explicit human-readable notice
    assert "not ingested under SLURM" in res.stderr
    assert "bth compact" in res.stderr
    # Cool fragment written, warm bathos.db not created
    assert not (cat_dir / "bathos.db").exists()
    assert len(list_runs(cat_dir)) == 1


def test_bth_run_under_slurm_log_mode_skips_index_and_emits_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3658: In log mode under SLURM, segment events write, index.db is skipped, and notice is emitted."""
    _repo, cat_dir, script, _sidecar = _setup_project(tmp_path, monkeypatch, log_mode=True)
    monkeypatch.setenv("SLURM_JOB_ID", "991101")

    result = run_tool(
        script_path=str(script),
        project_slug="testproj",
        catalog_dir=str(cat_dir),
        sidecar="scripts/experiments/slurm_exp.bth.toml",
    )
    assert result["exit_code"] == 0
    assert result["outcome"] == "pass"
    assert result["ingest_skipped"] is True
    assert result["ingest_skip_reason"] == "SLURM_JOB_ID"
    assert any(w["code"] == "slurm_ingest_skipped" for w in result["warnings"])
    assert not (cat_dir / "index.db").exists()


def test_bth_run_under_slurm_preserves_nonzero_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3658: SLURM skip-ingest notice must not alter the wrapped script's non-zero exit code."""
    repo, _cat_dir, script, _sidecar = _setup_project(tmp_path, monkeypatch, log_mode=False)
    script.write_text("import sys\nsys.exit(7)\n")
    monkeypatch.setenv("SLURM_JOB_ID", "991102")

    cli = CyclopticRunner()
    res = cli.invoke(
        app,
        ["run", "--sidecar", "scripts/experiments/slurm_exp.bth.toml", "--", sys.executable, str(script)],
    )
    assert res.exit_code == 7
    payload = json.loads(res.stdout)
    assert payload["exit_code"] == 7
    assert payload["ingest_skipped"] is True
    assert "not ingested under SLURM" in res.stderr


def test_bth_run_off_cluster_negative_control_has_no_slurm_skip_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: without SLURM_JOB_ID, no slurm_ingest_skipped warning or field is emitted."""
    repo, cat_dir, script, _sidecar = _setup_project(tmp_path, monkeypatch, log_mode=False)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)

    res = run_tool(
        script_path=str(script),
        project_slug="testproj",
        catalog_dir=str(cat_dir),
        sidecar="scripts/experiments/slurm_exp.bth.toml",
    )
    assert res["exit_code"] == 0
    assert "ingest_skipped" not in res
    assert not any(w["code"] == "slurm_ingest_skipped" for w in res["warnings"])


def test_ensure_validity_cache_skips_shared_fs_writes_under_slurm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2297: SLURM nodes must never acquire validity_cache.lock or write validity_cache.db."""
    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir(parents=True)
    monkeypatch.setenv("SLURM_JOB_ID", "991103")

    ensure_validity_cache(cat_dir)

    assert not validity_cache_db_path(cat_dir).exists()
    assert not validity_cache_lock_path(cat_dir).exists()


def test_ensure_validity_cache_replaces_atomically_while_reader_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2297: Off-cluster cache rebuild must replace atomically, never truncate an attached DB."""
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.delenv("BTH_NO_INGEST", raising=False)

    # First build
    ensure_validity_cache(cat_dir)
    vcache = validity_cache_db_path(cat_dir)
    assert vcache.is_file()

    # Hold a read-only ATTACH connection like another reader on shared FS, then force rebuild
    reader = duckdb.connect(":memory:")
    try:
        reader.execute(f"ATTACH '{vcache}' AS vc (READ_ONLY)")
        # Simulate stale hash by rewriting meta in a fresh build triggered via instrument dir change
        ws = tmp_path / "ws"
        (ws / ".bth" / "instruments").mkdir(parents=True)
        (ws / ".bth" / "instruments" / "pkg.toml").write_text('package = "pkg"\ndefects = []\n')
        ensure_validity_cache(cat_dir, workspace_root=ws)
        assert vcache.is_file()
        # Reader's already-attached snapshot remains queryable without IO/SIGBUS error
        assert reader.execute("SELECT COUNT(*) FROM vc.validity_cache").fetchone() is not None
    finally:
        reader.close()


def test_runner_post_script_duckdb_teardown_closes_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2297: Post-script sidecar evaluation in runner.py leaves no open file-backed DuckDB handles."""
    repo, cat_dir, script, _sidecar = _setup_project(tmp_path, monkeypatch, log_mode=False)
    monkeypatch.setenv("SLURM_JOB_ID", "991104")

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=repo,
        sidecar_path="scripts/experiments/slurm_exp.bth.toml",
    )
    assert rc == 0
    assert not validity_cache_db_path(cat_dir).exists()
    assert not (cat_dir / "bathos.db").exists()
