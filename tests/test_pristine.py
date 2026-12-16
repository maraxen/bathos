"""Tests for exclude ordering (#4146) and cleanliness / `--bth-pristine` (#4134)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.cli_cyclopts import app
from bathos.cluster import build_submit_command
from bathos.errors import (
    BathosErrorCode,
    DirtyWorkingTreeError,
    PristineRequiresCommittedCodeError,
    PristineUnsupportedError,
)
from bathos.init import init_project
from bathos.mcp import run_tool
from bathos.pristine import assess_tree_cleanliness, validate_submit_pristine
from bathos.runner import run_script

_SIDECAR = (
    "[experiment]\nhypothesis = 'h'\n"
    "[outcomes.pass]\ncondition = 'x == 1'\ndecision = 'good'\nreasoning = 'r'\n"
    "[outcomes.fallback]\ncondition = '1 == 1'\ndecision = 'other'\nreasoning = 'r'\nis_residual = true\n"
    "[result_schema]\nx = 'float'\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_repo(tmp_path: Path, *, with_pkg: bool = False) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    catalog = tmp_path / "cat"
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t.com")
    _git(repo, "config", "user.name", "T")
    init_project(repo, slug="pristineproj", catalog_dir=catalog)

    if with_pkg:
        pkg = repo / "src" / "mypkg"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("VALUE = 'committed_head'\n", encoding="utf-8")

    exp_dir = repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    script = exp_dir / "run_probe.py"
    if with_pkg:
        script.write_text(
            "import json, os, pathlib, mypkg\n"
            "out_p = pathlib.Path('outputs/probe_out.json')\n"
            "out_p.parent.mkdir(parents=True, exist_ok=True)\n"
            "out_p.write_text(json.dumps({'pkg_file': mypkg.__file__, 'val': mypkg.VALUE, 'cwd': os.getcwd()}))\n"
            "pathlib.Path(os.environ['BTH_RESULTS_PATH']).write_text(json.dumps({'x': 1.0, 'pkg_file': mypkg.__file__, 'val': mypkg.VALUE}))\n",
            encoding="utf-8",
        )
    else:
        script.write_text(
            "import json, os, pathlib\n"
            "pathlib.Path(os.environ['BTH_RESULTS_PATH']).write_text(json.dumps({'x': 1.0}))\n",
            encoding="utf-8",
        )
    (exp_dir / "run_probe.bth.toml").write_text(_SIDECAR, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo, script, catalog


def test_preexisting_bookkeeping_files_ignored_before_git_state_capture(tmp_path: Path):
    """#4146: pre-existing `.bth/*` bookkeeping files without prior excludes must yield `git_dirty == False` on run #1."""
    repo, script, catalog = _make_repo(tmp_path)
    init_catalog(catalog)

    # Simulate legacy repo without info/exclude lines, containing pre-existing bookkeeping files.
    for rel in (
        ".bth/obligations/ob1.json",
        ".bth/cache/session_start.json",
        ".bth/catalog/part.parquet",
        ".bth/dispatches.jsonl",
        ".bth/remote_launch",
    ):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}", encoding="utf-8")

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="pristineproj",
        catalog_dir=catalog,
        output_paths=[],
        tags=[],
        cwd=repo,
        allow_unbound_outputs=True,
    )
    assert rc == 0
    runs = read_runs(catalog)
    assert len(runs) == 1
    assert runs[0].git_dirty is False


def test_assess_tree_cleanliness_attribution_and_require_clean_refusal(tmp_path: Path, monkeypatch):
    repo, script, catalog = _make_repo(tmp_path)
    init_catalog(catalog)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))

    (repo / ".praxia").mkdir()
    (repo / ".praxia" / "checkpoint.json").write_text("{}", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (repo / ".gemini").mkdir()
    (repo / ".gemini" / "state.json").write_text("{}", encoding="utf-8")
    (repo / "scratch.txt").write_text("x", encoding="utf-8")

    report = assess_tree_cleanliness(repo)
    assert report.clean is False
    owners = {u.path: u.tool_owner for u in report.untracked}
    assert owners[".praxia/checkpoint.json"] == "praxia"
    assert owners[".claude/settings.json"] == "claude-code"
    assert owners[".gemini/state.json"] == "gemini/antigravity"
    assert owners["scratch.txt"] == "unknown"

    # MCP run_tool with require_clean=True refuses before spawning subprocess.
    res = run_tool(
        script_path=str(script),
        project_slug="pristineproj",
        catalog_dir=str(catalog),
        project_root=str(repo),
        require_clean=True,
    )
    assert res["ok"] is False
    assert res["error_code"] == BathosErrorCode.DIRTY_WORKING_TREE.value
    assert ".praxia/checkpoint.json" in res["error"]
    assert read_runs(catalog) == []

    # CLI `bth run --bth-require-clean` also exits 1 with dirty_working_tree.
    with pytest.raises(SystemExit) as exc:
        app(
            [
                "run",
                "--bth-require-clean",
                "--bth-project-root",
                str(repo),
                "--catalog-dir",
                str(catalog),
                "--script-path",
                str(script),
            ]
        )
    assert exc.value.code == 1

    # Explicit allow_dirty_reason allows execution.
    res_ok = run_tool(
        script_path=str(script),
        project_slug="pristineproj",
        catalog_dir=str(catalog),
        project_root=str(repo),
        require_clean=True,
        allow_dirty_reason="approved host scratch",
    )
    assert res_ok["exit_code"] == 0


def test_pristine_worktree_isolates_imports_harvests_outputs_and_cleans_up(
    tmp_path: Path, monkeypatch
):
    repo, script, catalog = _make_repo(tmp_path, with_pkg=True)
    init_catalog(catalog)
    pristine_base = tmp_path / "pristine-base"

    # Simulate editable .pth pollution pointing at src_repo/src via existing PYTHONPATH.
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))
    # Host tool droppings in src_repo are allowed under --bth-pristine.
    (repo / ".praxia").mkdir()
    (repo / ".praxia" / "session.json").write_text("{}", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "notes.md").write_text("notes", encoding="utf-8")

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="pristineproj",
        catalog_dir=catalog,
        output_paths=["outputs/probe_out.json"],
        tags=[],
        cwd=repo,
        pristine=True,
        pristine_root=str(pristine_base),
    )
    assert rc == 0

    runs = read_runs(catalog)
    assert len(runs) == 1
    run = runs[0]
    assert run.git_dirty is False
    meta = json.loads(run.metadata)
    assert meta["pristine_worktree"] is True
    exec_root = Path(meta["pristine_exec_root"])
    assert Path(meta["pkg_file"]).resolve().is_relative_to(exec_root.resolve())
    assert not Path(meta["pkg_file"]).resolve().is_relative_to(repo.resolve())

    # Outputs were harvested into durable_root (repo) before exec_root cleanup.
    harvested = repo / "outputs" / "probe_out.json"
    assert harvested.is_file()
    assert json.loads(harvested.read_text(encoding="utf-8"))["val"] == "committed_head"
    assert not exec_root.exists()


def test_pristine_refuses_dirty_tracked_code_and_on_remote_and_bad_shares(tmp_path: Path):
    repo, script, catalog = _make_repo(tmp_path, with_pkg=True)
    init_catalog(catalog)

    # 1. --bth-pristine + --bth-on-remote -> PristineUnsupportedError
    with pytest.raises(PristineUnsupportedError):
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="pristineproj",
            catalog_dir=catalog,
            output_paths=[],
            tags=[],
            cwd=repo,
            on_remote="engaging",
            pristine=True,
        )

    # 2. Uncommitted edit in tracked src/mypkg/__init__.py -> PristineRequiresCommittedCodeError
    pkg_init = repo / "src" / "mypkg" / "__init__.py"
    orig_pkg = pkg_init.read_text(encoding="utf-8")
    pkg_init.write_text("VALUE = 'dirty_edit'\n", encoding="utf-8")
    with pytest.raises(PristineRequiresCommittedCodeError):
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="pristineproj",
            catalog_dir=catalog,
            output_paths=[],
            tags=[],
            cwd=repo,
            pristine=True,
        )
    pkg_init.write_text(orig_pkg, encoding="utf-8")

    # 3. Unignored or forbidden share_untracked refuses upfront.
    (repo / "unignored_data").mkdir()
    (repo / "unignored_data" / "x.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(DirtyWorkingTreeError):
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="pristineproj",
            catalog_dir=catalog,
            output_paths=[],
            tags=[],
            cwd=repo,
            pristine=True,
            pristine_share=["unignored_data"],
        )
    with pytest.raises(DirtyWorkingTreeError):
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="pristineproj",
            catalog_dir=catalog,
            output_paths=[],
            tags=[],
            cwd=repo,
            pristine=True,
            pristine_share=["outputs"],
        )


def test_pristine_run_env_passed_to_preflights_and_submit_pristine_guards(
    tmp_path: Path, monkeypatch
):
    repo, script, catalog = _make_repo(tmp_path, with_pkg=True)
    init_catalog(catalog)

    # Add [differential] to sidecar and verify base_env receives pristine PYTHONPATH (run_env).
    sidecar_path = script.with_suffix(".bth.toml")
    sidecar_path.write_text(
        _SIDECAR
        + "\n[differential]\nknob = 'differential'\nmetric = 'x'\noff = 0\non = 1\nmin_effect = 0.5\n",
        encoding="utf-8",
    )
    _git(repo, "add", str(sidecar_path.relative_to(repo)))
    _git(repo, "commit", "-qm", "add differential")

    seen_envs: list[dict[str, str]] = []
    import bathos.runner as runner_mod

    orig_diff = runner_mod._run_differential_preflight

    def _spy_diff(*, differential, argv, cwd, base_env, results_temp_dir, run_id):
        seen_envs.append(dict(base_env))
        return orig_diff(
            differential=differential,
            argv=argv,
            cwd=cwd,
            base_env=base_env,
            results_temp_dir=results_temp_dir,
            run_id=run_id,
        )

    monkeypatch.setattr(runner_mod, "_run_differential_preflight", _spy_diff)
    # Run with differential script that responds to BTH_DIFFERENTIAL_VALUE env var
    script.write_text(
        "import json, os, pathlib\n"
        "val = float(os.environ.get('BTH_DIFFERENTIAL_VALUE', '1'))\n"
        "pathlib.Path(os.environ['BTH_RESULTS_PATH']).write_text(json.dumps({'x': val}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", str(script.relative_to(repo)))
    _git(repo, "commit", "-qm", "differential script")

    # Ensure host os.environ doesn't contain BTH_SOURCE_WORKSPACE.
    monkeypatch.delenv("BTH_SOURCE_WORKSPACE", raising=False)
    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="pristineproj",
        catalog_dir=catalog,
        output_paths=[],
        tags=[],
        cwd=repo,
        pristine=True,
        pristine_root=str(tmp_path / "pbase"),
    )
    assert rc == 0
    assert len(seen_envs) == 1
    assert "BTH_SOURCE_WORKSPACE" in seen_envs[0]
    assert "BTH_SOURCE_WORKSPACE" not in os.environ

    # bth submit --bth-pristine validation & command forwarding
    validate_submit_pristine(
        project_root=repo,
        command=["bth", "run", str(script.relative_to(repo))],
        script_path=script,
        sidecar_path=sidecar_path,
        push_first=True,
    )
    cmd = build_submit_command(
        ["bth", "run", "scripts/experiments/run_probe.py"],
        pristine=True,
    )
    assert "--bth-pristine" in cmd

    (repo / ".praxia").mkdir()
    (repo / ".praxia" / "drop.json").write_text("{}", encoding="utf-8")
    with pytest.raises(DirtyWorkingTreeError):
        validate_submit_pristine(
            project_root=repo,
            command=["bth", "run", str(script.relative_to(repo))],
            script_path=script,
            sidecar_path=sidecar_path,
            push_first=True,
        )
