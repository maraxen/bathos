"""Validity verdicts must be repeatable, and must notice what they were computed from."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import duckdb

from bathos import validity
from bathos.mcp import list_runs_tool
from bathos.query import list_runs
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.runner import run_script
from bathos.validity import (
    compute_validity_inputs_hash,
    resolve_validity,
    validity_cache_db_path,
)
from tests.test_runner_slurm_ingest import _setup_project


def _all_ids(cat_dir: Path) -> set[str]:
    return {r.id for r in list_runs(cat_dir, include_superseded=True)}


def _run(repo: Path, cat_dir: Path, script: Path) -> str:
    before = _all_ids(cat_dir)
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
    (new_id,) = _all_ids(cat_dir) - before
    return new_id


_VOID_REGISTRY = """\
package = "testproj"

[[entries]]
id = "D-1"
severity = "void"
ranges = [{type = "ECOSYSTEM", events = [{introduced = "0"}, {fixed = "2.0"}]}]
"""


def _write_registry(repo: Path, package: str = "testproj") -> None:
    instruments = repo / ".bth" / "instruments"
    instruments.mkdir(parents=True, exist_ok=True)
    (instruments / f"{package}.toml").write_text(_VOID_REGISTRY.replace("testproj", package))


def _bth(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        [str(Path(sys.executable).parent / "bth"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr[-2000:]
    return res


def test_two_checkouts_give_one_verdict_and_name_the_ignored_registry(tmp_path, monkeypatch):
    """W8: the same run must not get another verdict when it is resolved in a larger batch."""
    repo_a, cat_dir, script, _ = _setup_project(tmp_path, monkeypatch, log_mode=True)
    run_a = _run(repo_a, cat_dir, script)

    repo_b = tmp_path / "second-clone"
    shutil.copytree(repo_a, repo_b, ignore=shutil.ignore_patterns("log"))
    toml = repo_b / ".bth.toml"
    toml.write_text(toml.read_text().replace(str(repo_a), str(repo_b)))
    assign_project_id(repo_b)
    register_main_root(repo_b)
    _write_registry(repo_b)
    monkeypatch.chdir(repo_b)
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo_b))
    monkeypatch.setenv("BTH_PROJECT_ROOT", str(repo_b))
    run_b = _run(repo_b, cat_dir, repo_b / script.relative_to(repo_a))
    monkeypatch.delenv("BTH_WORKSPACE_ROOT")

    padding = [str(uuid.uuid4()) for _ in range(300)]
    for rid in (run_a, run_b):
        alone = resolve_validity([rid], cat_dir)[rid].state
        in_batch = resolve_validity([rid, *padding], cat_dir)[rid].state
        assert alone == in_batch, rid
    # Each run is checked against the registry of the checkout it ran in.
    assert resolve_validity([run_a], cat_dir)[run_a].state == "current"
    assert resolve_validity([run_b], cat_dir)[run_b].state == "unverifiable"

    # The first read builds the cache, the second is served from it: both must say so.
    for _ in range(2):
        err = _bth(repo_a, "ls").stderr
        assert "defect registry" in err and str(repo_b) in err and str(repo_a) in err, err
    res = list_runs_tool(catalog_dir=str(cat_dir))
    assert "defect registry" in res["notice"] and str(repo_b) in res["notice"]


def test_legacy_mode_notices_an_in_place_run_update(tmp_path, monkeypatch):
    """W9: compact, reap and epistemic rewrite run columns without changing the row count."""
    repo, cat_dir, script, _ = _setup_project(tmp_path, monkeypatch, log_mode=False)
    run_id = _run(repo, cat_dir, script)
    from bathos.compact import compact

    compact(cat_dir)
    # A dependency, not the project itself: its version comes from the run row alone.
    _write_registry(repo, "somelib")
    register_main_root(repo)
    assert run_id[:8] in _bth(repo, "ls").stdout
    # The cache was really written: a read that cannot hash the catalog resolves in memory
    # instead, and would pass the last assertion without any cache at all.
    cache = validity_cache_db_path(cat_dir)
    before = compute_validity_inputs_hash(cat_dir)
    with duckdb.connect(str(cache), read_only=True) as con:
        assert con.execute("SELECT inputs_hash FROM validity_cache_meta").fetchone() == (before,)
    stamp = (cache.stat().st_ino, cache.stat().st_mtime_ns)
    _bth(repo, "ls")
    assert (cache.stat().st_ino, cache.stat().st_mtime_ns) == stamp

    with duckdb.connect(str(cat_dir / "bathos.db")) as con:
        con.execute(
            "UPDATE runs SET dependency_provenance = ? WHERE id = ?",
            [json.dumps({"somelib_version": "1.0"}), run_id],
        )
    assert compute_validity_inputs_hash(cat_dir) != before
    assert run_id[:8] not in _bth(repo, "ls").stdout


def test_the_latest_declared_supersession_wins(tmp_path, monkeypatch):
    """S4: the answer must come from `declared_at`, not from the order rows are stored in."""
    repo, cat_dir, script, _ = _setup_project(tmp_path, monkeypatch, log_mode=False)
    old, new_b, new_c = (_run(repo, cat_dir, script) for _ in range(3))
    from bathos.compact import compact
    from bathos.index import init_index_schema

    compact(cat_dir)
    with duckdb.connect(str(cat_dir / "bathos.db")) as con:
        init_index_schema(con)
        for successor, declared_at in ((new_c, "2026-02-01"), (new_b, "2026-01-01")):
            con.execute(
                "INSERT INTO supersession_edges VALUES (?, 'run', ?, 'run', ?, 'r', 'h', ?)",
                [str(uuid.uuid4()), old, successor, declared_at],
            )
    assert resolve_validity([old], cat_dir)[old].replacement_id == new_c


def test_a_new_resolver_version_does_not_accept_an_older_cache(tmp_path, monkeypatch):
    """S6."""
    repo, cat_dir, script, _ = _setup_project(tmp_path, monkeypatch, log_mode=True)
    _run(repo, cat_dir, script)
    before = compute_validity_inputs_hash(cat_dir)
    monkeypatch.setattr(validity, "RESOLVER_VERSION", validity.RESOLVER_VERSION + 1)
    assert compute_validity_inputs_hash(cat_dir) != before
