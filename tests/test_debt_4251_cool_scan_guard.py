"""Debt #4251: epistemic/direction skip global cool-tier read_runs in log mode."""

from __future__ import annotations

import inspect
from pathlib import Path

from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.direction import _load_non_hidden_project_runs
from bathos.epistemic import _iter_catalog_runs
from bathos.schema import Run


def _run(slug: str, command: str) -> Run:
    return Run(
        project_slug=slug,
        command=command,
        argv=command.split(),
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
    )


def _spy_read_runs(monkeypatch, module_suffix: str) -> list[int]:
    from bathos.catalog import read_runs as _real_read_runs

    calls: list[int] = []

    def _spy(*args, **kwargs):
        caller = inspect.currentframe().f_back
        if caller is not None and caller.f_code.co_filename.endswith(module_suffix):
            calls.append(caller.f_lineno)
        return _real_read_runs(*args, **kwargs)

    monkeypatch.setattr("bathos.catalog.read_runs", _spy)
    return calls


def _mixed_catalog(tmp_path: Path) -> tuple[Path, Run, Run]:
    catalog = tmp_path / "catalog"
    init_catalog(catalog)
    warm = _run("mixproj", "python warm.py")
    write_run(warm, catalog)
    compact(catalog)
    for frag in (catalog / "runs").rglob("run_*.parquet"):
        if warm.id in frag.name:
            frag.unlink()
    cool = _run("mixproj", "python cool.py")
    write_run(cool, catalog)
    return catalog, warm, cool


def test_epistemic_log_mode_skips_cool_read_runs(tmp_path: Path, monkeypatch):
    catalog, _warm, cool = _mixed_catalog(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    calls = _spy_read_runs(monkeypatch, "epistemic.py")

    rows = _iter_catalog_runs(catalog)
    ids = {r["id"] for r in rows}

    assert calls == []
    assert cool.id not in ids


def test_epistemic_explicit_empty_cool_runs_skips_read_runs(tmp_path: Path, monkeypatch):
    catalog, warm, cool = _mixed_catalog(tmp_path)
    calls = _spy_read_runs(monkeypatch, "epistemic.py")

    rows = _iter_catalog_runs(catalog, cool_runs=[])
    ids = {r["id"] for r in rows}

    assert calls == []
    assert warm.id in ids
    assert cool.id not in ids


def test_epistemic_mixed_warm_cool_catalog_still_merges_fragments(tmp_path: Path, monkeypatch):
    catalog, warm, cool = _mixed_catalog(tmp_path)
    calls = _spy_read_runs(monkeypatch, "epistemic.py")

    rows = _iter_catalog_runs(catalog)
    ids = {r["id"] for r in rows}

    assert calls, "legacy mixed catalogs must still scan cool fragments"
    assert warm.id in ids
    assert cool.id in ids


def test_direction_log_mode_skips_cool_read_runs(tmp_path: Path, monkeypatch):
    catalog, _warm, cool = _mixed_catalog(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    calls = _spy_read_runs(monkeypatch, "direction.py")

    runs = _load_non_hidden_project_runs("mixproj", catalog)
    ids = {r.id for r in runs}

    assert calls == []
    assert cool.id not in ids


def test_direction_explicit_empty_cool_runs_skips_read_runs(tmp_path: Path, monkeypatch):
    catalog, warm, cool = _mixed_catalog(tmp_path)
    calls = _spy_read_runs(monkeypatch, "direction.py")

    runs = _load_non_hidden_project_runs("mixproj", catalog, cool_runs=[])
    ids = {r.id for r in runs}

    assert calls == []
    assert warm.id in ids
    assert cool.id not in ids


def test_direction_mixed_warm_cool_catalog_still_merges_fragments(tmp_path: Path, monkeypatch):
    catalog, warm, cool = _mixed_catalog(tmp_path)
    calls = _spy_read_runs(monkeypatch, "direction.py")

    runs = _load_non_hidden_project_runs("mixproj", catalog)
    ids = {r.id for r in runs}

    assert calls, "legacy mixed catalogs must still scan cool fragments"
    assert warm.id in ids
    assert cool.id in ids
