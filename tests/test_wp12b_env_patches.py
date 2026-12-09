"""WP12b tests: editable-sibling patches & secret scan, bth submit env snapshot & compare,
and cross-interpreter reference env-blob capture (spec 261123 D10).

No mocks for secret scanning, git diff, or schema validation. Uses real temp git repos and
isolated venvs in ``tmp_path``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tomllib
import venv
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pyarrow.parquet as pq
import pytest

from bathos.catalog import (
    compact_submit_provenance,
    init_catalog,
    write_run,
    write_submit_provenance,
)
from bathos.env_capture import COMPLETE, PARTIAL, EnvCaptureSettings, capture_env
from bathos.git import capture_run_git_state
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.store import ParityStore, ParityStoreUnavailableError
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import without_declared_frameworks
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import _anchored, _cell, _cell_id, _workspace

SETTINGS = EnvCaptureSettings(enabled=True, timeout_s=30.0, source="test")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_git_repo(root: Path, files: dict[str, str] | None = None) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "wp12b@example.invalid")
    _git(root, "config", "user.name", "WP12b Test")
    for rel, content in (files or {"README.md": "init\n"}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "--no-verify", "-m", "initial")
    return _git(root, "rev-parse", "HEAD").stdout.strip().lower()


def _install_editable_dist(site: Path, dist_name: str, repo_root: Path, pkg_name: str | None = None) -> None:
    """Create a PEP 610 editable .dist-info + .pth in *site* pointing at *repo_root*."""
    site.mkdir(parents=True, exist_ok=True)
    mod = pkg_name or dist_name.replace("-", "_")
    norm = dist_name.replace("-", "_")
    dist = site / f"{norm}-0.1.0.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist / "direct_url.json").write_text(
        json.dumps({"url": repo_root.resolve().as_uri(), "dir_info": {"editable": True}}),
        encoding="utf-8",
    )
    (dist / "RECORD").write_text(f"{norm}-0.1.0.dist-info/METADATA,,\n", encoding="utf-8")
    (site / f"{norm}.pth").write_text(str(repo_root.resolve()) + "\n", encoding="utf-8")
    if (repo_root / "src").is_dir():
        (site / f"{norm}_src.pth").write_text(str((repo_root / "src").resolve()) + "\n", encoding="utf-8")
    elif not (repo_root / mod).is_dir() and not (repo_root / f"{mod}.py").is_file():
        (repo_root / mod).mkdir(parents=True, exist_ok=True)
        (repo_root / mod / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")


def _clean_venv(venv_dir: Path) -> Path:
    """Create a fast isolated venv with no editable bathos pollution."""
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    py = venv_dir / "bin" / "python"
    assert py.is_file()
    return py


def _isolated_env(tmp_path: Path, *, store: Path | None = None, pythonpath: Path | None = None) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "BTH_PARITY_STORE": str(store) if store is not None else "none",
    }
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return env


# ---------------------------------------------------------------------------
# Deliverable 1: Dirty editable-sibling patch storage & secret scan
# ---------------------------------------------------------------------------


def test_wp12b_clean_editable_sibling_recorded_and_complete(tmp_path: Path) -> None:
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_repo = tmp_path / "sib_pkg"
    main_commit = _init_git_repo(main_repo, {"main_proj/__init__.py": "X = 1\n", "run.py": "print(1)\n"})
    sib_commit = _init_git_repo(sib_repo, {"sib_pkg/__init__.py": "S = 1\n"})

    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "main-proj", main_repo, "main_proj")
    _install_editable_dist(site, "sib-pkg", sib_repo, "sib_pkg")

    store = tmp_path / "store"
    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == COMPLETE
    assert cap.blob["git"]["commit"]["value"] == main_commit
    siblings_grp = cap.blob["editable_siblings"]
    assert siblings_grp["status"] == "captured"
    sibs = {s["package"]: s for s in siblings_grp["siblings"]}
    assert "main-proj" not in sibs, "main project root must be excluded from editable_siblings"
    assert "sib-pkg" in sibs
    entry = sibs["sib-pkg"]
    assert entry["commit"] == sib_commit
    assert entry["dirty"] is False
    assert entry["patch_status"] == "not_applicable"
    assert entry["patch_sha256"] is None


def test_wp12b_dirty_editable_sibling_stores_patch_and_reproduces_clean_checkout(tmp_path: Path) -> None:
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_repo = tmp_path / "sib_pkg"
    _init_git_repo(main_repo, {"main_proj/__init__.py": "X = 1\n", "run.py": "print(1)\n"})
    sib_commit = _init_git_repo(sib_repo, {"sib_pkg/__init__.py": "S = 1\n", "sib_pkg/core.py": "def f(x):\n    return x\n"})

    # Dirty main repo as well — must be excluded from editable_siblings
    (main_repo / "main_proj" / "__init__.py").write_text("X = 999\n", encoding="utf-8")

    # Dirty sibling repo with a tracked modification
    (sib_repo / "sib_pkg" / "core.py").write_text("def f(x):\n    return x + 42\n", encoding="utf-8")
    expected_diff = _git(sib_repo, "diff", "HEAD").stdout.encode("utf-8")
    assert expected_diff

    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "main-proj", main_repo, "main_proj")
    _install_editable_dist(site, "sib-pkg", sib_repo, "sib_pkg")

    store = tmp_path / "store"
    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == COMPLETE
    sibs = {s["package"]: s for s in cap.blob["editable_siblings"]["siblings"]}
    assert "main-proj" not in sibs
    entry = sibs["sib-pkg"]
    assert entry["commit"] == sib_commit
    assert entry["dirty"] is True
    assert entry["patch_status"] == "stored"
    patch_sha = entry["patch_sha256"]
    assert isinstance(patch_sha, str) and len(patch_sha) == 64

    stored_patch = ParityStore(store).get_bytes(patch_sha)
    assert stored_patch == expected_diff

    # Exact reproduction check: apply stored patch to a fresh clean checkout at recorded commit
    clean_clone = tmp_path / "clean_clone"
    _git(tmp_path, "clone", "-q", str(sib_repo), str(clean_clone))
    _git(clean_clone, "checkout", "-q", sib_commit)
    assert _git(clean_clone, "status", "--porcelain").stdout == ""
    patch_file = tmp_path / "sib.patch"
    patch_file.write_bytes(stored_patch)
    _git(clean_clone, "apply", str(patch_file))
    reproduced_diff = _git(clean_clone, "diff", "HEAD").stdout.encode("utf-8")
    assert reproduced_diff == expected_diff
    assert (
        sib_repo / "sib_pkg" / "core.py"
    ).read_text(encoding="utf-8") == (clean_clone / "sib_pkg" / "core.py").read_text(encoding="utf-8")


def test_wp12b_dirty_editable_sibling_untracked_file_secret_and_patch(tmp_path: Path) -> None:
    """Untracked files in a dirty editable sibling are scanned for secrets and included in stored patches."""
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_repo = tmp_path / "sib_pkg"
    _init_git_repo(main_repo, {"run.py": "print(1)\n"})
    sib_commit = _init_git_repo(sib_repo, {"sib_pkg/__init__.py": "S = 1\n"})

    # 1. Untracked benign file -> stored in parity store and complete
    (sib_repo / "sib_pkg" / "extra.py").write_text("EXTRA = 123\n", encoding="utf-8")
    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "sib-pkg", sib_repo, "sib_pkg")

    store = tmp_path / "store"
    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == COMPLETE
    entry = {s["package"]: s for s in cap.blob["editable_siblings"]["siblings"]}["sib-pkg"]
    assert entry["patch_status"] == "stored"
    stored_patch = ParityStore(store).get_bytes(entry["patch_sha256"])
    assert b"EXTRA = 123" in stored_patch

    clean_clone = tmp_path / "clean_untracked"
    _git(tmp_path, "clone", "-q", str(sib_repo), str(clean_clone))
    _git(clean_clone, "checkout", "-q", sib_commit)
    patch_file = tmp_path / "untracked.patch"
    patch_file.write_bytes(stored_patch)
    _git(clean_clone, "apply", str(patch_file))
    assert (clean_clone / "sib_pkg" / "extra.py").read_text(encoding="utf-8") == "EXTRA = 123\n"

    # 2. Untracked file containing a secret -> omitted from store, partial
    secret = "gh" + "p_UntrackedSecretToken999"
    (sib_repo / "sib_pkg" / "extra.py").write_text(f"TOK = '{secret}'\n", encoding="utf-8")
    store2 = tmp_path / "store2"
    cap2 = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store2),
        settings=SETTINGS,
    )
    assert cap2 is not None
    assert cap2.completeness == PARTIAL
    entry2 = {s["package"]: s for s in cap2.blob["editable_siblings"]["siblings"]}["sib-pkg"]
    assert entry2["patch_status"] == "failed:secret_in_patch"
    assert entry2["patch_sha256"] is None
    for f in store2.rglob("*"):
        if f.is_file():
            assert secret.encode("utf-8") not in f.read_bytes()


# Runtime-assembled synthetic secret samples (never literal credentials in source).
_PATCH_SECRETS = {
    "github_token": "gh" + "p_AbCdEfGhIjKlMnOp0123",
    "openai_sk": "sk" + "-proj-TestSecretKey987654",
    "env_token": "MY_API_TO" + "KEN=super_secret_value_123",
    "aws_key": "AK" + "IAIOSFODNN7EXAMPLE99",
    "private_key": "-----BEGIN RSA PRIVATE " + "KEY-----\nMIIBOgIBAAJBALe\n-----END RSA PRIVATE " + "KEY-----",
}


@pytest.mark.parametrize("secret_name", sorted(_PATCH_SECRETS))
def test_wp12b_dirty_editable_sibling_secret_in_patch_omitted_and_partial(
    tmp_path: Path, secret_name: str
) -> None:
    secret = _PATCH_SECRETS[secret_name]
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_repo = tmp_path / "sib_pkg"
    _init_git_repo(main_repo, {"run.py": "print(1)\n"})
    sib_commit = _init_git_repo(sib_repo, {"sib_pkg/__init__.py": "CFG = ''\n"})
    (sib_repo / "sib_pkg" / "__init__.py").write_text(f"CFG = '''{secret}'''\n", encoding="utf-8")

    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "sib-pkg", sib_repo, "sib_pkg")

    store = tmp_path / "store"
    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == PARTIAL
    sibs = {s["package"]: s for s in cap.blob["editable_siblings"]["siblings"]}
    entry = sibs["sib-pkg"]
    assert entry["commit"] == sib_commit
    assert entry["dirty"] is True
    assert entry["patch_status"] == "failed:secret_in_patch"
    assert entry["patch_sha256"] is None

    # Secret must NOT appear in the parity store or the env blob
    assert secret.encode("utf-8") not in cap.blob_bytes
    for f in store.rglob("*"):
        if f.is_file():
            assert secret.encode("utf-8") not in f.read_bytes(), f"secret leaked into {f}"


def test_wp12b_dirty_editable_sibling_with_store_off_marks_partial(tmp_path: Path) -> None:
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_repo = tmp_path / "sib_pkg"
    _init_git_repo(main_repo, {"run.py": "print(1)\n"})
    _init_git_repo(sib_repo, {"sib_pkg/__init__.py": "S = 1\n"})
    (sib_repo / "sib_pkg" / "__init__.py").write_text("S = 2\n", encoding="utf-8")

    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "sib-pkg", sib_repo, "sib_pkg")

    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    # 1. BTH_PARITY_STORE = "none"
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=None),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == PARTIAL
    sibs = {s["package"]: s for s in cap.blob["editable_siblings"]["siblings"]}
    assert sibs["sib-pkg"]["dirty"] is True
    assert sibs["sib-pkg"]["patch_status"] == "store_off"
    assert sibs["sib-pkg"]["patch_sha256"] is None

    # 2. Explicit store=None keyword argument
    cap2 = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=tmp_path / "unused_store"),
        settings=SETTINGS,
        store=None,
    )
    assert cap2 is not None
    assert cap2.completeness == PARTIAL
    sibs2 = {s["package"]: s for s in cap2.blob["editable_siblings"]["siblings"]}
    assert sibs2["sib-pkg"]["patch_status"] == "store_off"


# ---------------------------------------------------------------------------
# Deliverable 2: bth submit submit-time snapshot & comparison (cluster.py)
# ---------------------------------------------------------------------------


def test_wp12b_submit_snapshot_captured_stored_and_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.cli_cyclopts import app
    from bathos.cluster import (
        capture_submit_env_snapshot,
        compare_submit_run_env,
        compare_submitted_job_env,
    )

    repo = tmp_path / "proj"
    _init_git_repo(repo, {"exp.py": "print('ok')\n"})
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)

    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "myproj"\nroot = "{repo}"\n\n'
        '[slurm]\nremote = "engaging"\npreset = "gpu"\n',
        encoding="utf-8",
    )
    sc = repo / "exp.bth.toml"
    sc.write_text(
        '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )

    # Direct helper check
    snap = capture_submit_env_snapshot(
        ["bth", "run", "--sidecar", str(sc), "--", sys.executable, "exp.py"],
        cwd=repo,
        sidecar_path=sc,
        environ={**os.environ, "BTH_PARITY_STORE": str(store)},
    )
    assert len(snap.blob_sha256) == 64
    assert ParityStore(store).has(snap.blob_sha256)

    # CLI bth submit persists submit_env_blob_sha256 in submit provenance
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))

    submit_ret = {"slurm_job_id": "slurm-4242", "script_path": "/tmp/j.sh", "preset_used": {}, "job_name": "j"}
    with (
        patch("bathos.cluster.push_project"),
        patch("bathos.cluster.submit_job", return_value=submit_ret),
    ):
        res = CyclopticRunner().invoke(
            app,
            ["submit", "--no-wait", "--sidecar", str(sc), "--", "bth", "run", "--", sys.executable, "exp.py"],
        )
    assert res.exit_code == 0, res.output

    submits_parquets = list((cat / "submits" / "myproj").glob("*_submit.parquet"))
    assert len(submits_parquets) == 1
    tbl = pq.read_table(submits_parquets[0])
    assert "submit_env_blob_sha256" in tbl.column_names
    recorded_sha = tbl.column("submit_env_blob_sha256").to_pylist()[0]
    assert isinstance(recorded_sha, str) and len(recorded_sha) == 64
    assert ParityStore(store).has(recorded_sha)

    # Matching run -> no mismatches
    run_match = Run(
        project_slug="myproj",
        command="exp.py",
        argv=[sys.executable, "exp.py"],
        git_hash=snap.blob["git"]["commit"]["value"],
        git_branch="main",
        git_dirty=False,
        slurm_job_id="slurm-4242",
        env_blob_sha256=recorded_sha,
        env_completeness=snap.completeness,
        id="run-match-4242",
    )
    write_run(run_match, cat)
    comps = compare_submitted_job_env(cat, "slurm-4242", store_root=store)
    assert len(comps) == 1
    assert comps[0].matched is True
    assert comps[0].mismatches == []

    # Mismatched remote run -> flags pool-critical mismatches cleanly
    submit_blob = json.loads(ParityStore(store).get_bytes(recorded_sha))
    drifted_blob = json.loads(json.dumps(submit_blob))
    drifted_blob["python"]["version"] = {"status": "captured", "value": "3.11.99"}
    drifted_blob["accelerators"]["torch"] = {"status": "captured", "value": "2.9.9+cu124"}
    drifted_bytes = json.dumps(drifted_blob, sort_keys=True, separators=(",", ":")).encode("ascii")
    drifted_sha = ParityStore(store).put_bytes(drifted_bytes)

    comp = compare_submit_run_env(submit_blob, drifted_blob)
    assert comp.matched is False
    mismatch_fields = {m["field"] for m in comp.mismatches}
    assert {"python.version", "accelerators.torch"} <= mismatch_fields

    run_drift = Run(
        project_slug="myproj",
        command="exp.py",
        argv=[sys.executable, "exp.py"],
        git_hash=snap.blob["git"]["commit"]["value"],
        git_branch="main",
        git_dirty=False,
        slurm_job_id="slurm-4242",
        env_blob_sha256=drifted_sha,
        env_completeness="complete",
        id="run-drift-4242",
    )
    write_run(run_drift, cat)
    comps_after = compare_submitted_job_env(cat, "slurm-4242", store_root=store)
    drifted_comps = [c for c in comps_after if c.run_id == "run-drift-4242"]
    assert len(drifted_comps) == 1
    assert not drifted_comps[0].matched
    assert {m["field"] for m in drifted_comps[0].mismatches} >= {"python.version", "accelerators.torch"}

    # Compaction with legacy 7-column fragment + new fragment succeeds cleanly
    write_submit_provenance(
        project_slug="myproj",
        command="legacy.py",
        sidecar_sha256="",
        myxcel_job_id="slurm-0001",
        stage_name="exploration",
        catalog_dir=cat,
    )
    comp_res = compact_submit_provenance(cat, project_slug="myproj")
    assert comp_res.rows_kept == 2


def test_wp12b_submit_wait_then_sync_warns_on_env_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.cli_cyclopts import app
    from bathos.cluster_catalog import write_bth_env_sh

    repo = tmp_path / "proj"
    _init_git_repo(repo, {"exp.py": "print('ok')\n"})
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)

    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "myproj"\nroot = "{repo}"\n\n'
        '[slurm]\nremote = "engaging"\npreset = "gpu"\n\n'
        '[remotes.engaging]\nhost = "engaging"\nremote_root = "~/projects/myproj"\n',
        encoding="utf-8",
    )
    write_bth_env_sh(repo, slug="myproj", remote_root="~/projects/myproj")
    sc = repo / "exp.bth.toml"
    sc.write_text(
        '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))

    def fake_sync(_remote_name, _cfg, catalog_dir, pull=False):
        del pull
        # Simulate pulling back a remote run whose python.version drifted
        drifted_blob = {
            "schema": "bathos.env_blob/1",
            "env_completeness": "complete",
            "python": {"status": "captured", "version": {"status": "captured", "value": "3.10.0"}},
            "accelerators": {
                "jax": {"status": "not_applicable", "value": None},
                "jaxlib": {"status": "not_applicable", "value": None},
                "torch": {"status": "not_applicable", "value": None},
                "cuda": {"status": "not_applicable", "value": None},
                "cudnn": {"status": "not_applicable", "value": None},
                "driver": {"status": "not_applicable", "value": None},
            },
            "git": {"status": "captured", "commit": {"status": "captured", "value": "a" * 40}},
        }
        drifted_bytes = json.dumps(drifted_blob, sort_keys=True).encode("ascii")
        drifted_sha = ParityStore(store).put_bytes(drifted_bytes)
        write_run(
            Run(
                project_slug="myproj",
                command="exp.py",
                argv=[sys.executable, "exp.py"],
                git_hash="a" * 40,
                git_branch="main",
                git_dirty=False,
                slurm_job_id="slurm-777",
                env_blob_sha256=drifted_sha,
                env_blob_inline=drifted_bytes.decode("ascii"),
                env_completeness="complete",
                id="run-remote-777",
            ),
            catalog_dir,
        )

    submit_ret = {"slurm_job_id": "slurm-777", "script_path": "/tmp/j.sh", "preset_used": {}, "job_name": "j"}
    wait_ret = {"wait_result": "completed", "failure_class": "SUCCESS"}
    with (
        patch("bathos.cluster_catalog.ensure_remote_catalog_dir"),
        patch("bathos.cluster.push_project"),
        patch("bathos.cluster.submit_job", return_value=submit_ret),
        patch("bathos.cluster.job_wait", return_value=wait_ret),
        patch("bathos.cluster.pull_project"),
        patch("bathos.sync.sync_catalog", side_effect=fake_sync),
    ):
        res = CyclopticRunner().invoke(
            app,
            [
                "submit",
                "--wait",
                "--then-pull",
                "--then-sync",
                "--sidecar",
                str(sc),
                "--",
                sys.executable,
                "exp.py",
            ],
        )
    assert res.exit_code == 0, res.output
    assert "python.version" in res.output
    assert "mismatch" in res.output.lower()


def test_wp12b_sync_pull_warns_on_submit_run_env_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bathos.config import load_project_config
    from bathos.sync import sync_catalog

    repo = tmp_path / "proj"
    _init_git_repo(repo, {"exp.py": "print('ok')\n"})
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "myproj"\nroot = "{repo}"\n\n'
        '[remotes.engaging]\nhost = "engaging"\nremote_root = "~/projects/myproj"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))

    submit_blob = {
        "schema": "bathos.env_blob/1",
        "env_completeness": "complete",
        "python": {"status": "captured", "version": {"status": "captured", "value": "3.13.0"}},
        "accelerators": {"driver": {"status": "not_applicable", "value": None}},
        "git": {"status": "captured", "commit": {"status": "captured", "value": "a" * 40}},
    }
    submit_bytes = json.dumps(submit_blob, sort_keys=True).encode("ascii")
    submit_sha = ParityStore(store).put_bytes(submit_bytes)
    write_submit_provenance(
        project_slug="myproj",
        command="exp.py",
        sidecar_sha256="",
        myxcel_job_id="slurm-888",
        stage_name="validation",
        catalog_dir=cat,
        submit_env_blob_sha256=submit_sha,
    )

    drifted_blob = json.loads(json.dumps(submit_blob))
    drifted_blob["accelerators"]["driver"] = {"status": "captured", "value": "550.54.15"}
    drifted_bytes = json.dumps(drifted_blob, sort_keys=True).encode("ascii")
    drifted_sha = ParityStore(store).put_bytes(drifted_bytes)
    write_run(
        Run(
            project_slug="myproj",
            command="exp.py",
            argv=[sys.executable, "exp.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            slurm_job_id="slurm-888",
            env_blob_sha256=drifted_sha,
            env_completeness="complete",
            id="run-pull-888",
        ),
        cat,
    )

    class _FakeProc:
        returncode = 0
        stdout = io.StringIO("")
        stderr = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            del timeout
            return 0

    cfg = load_project_config(repo / ".bth.toml")
    with (
        patch("bathos.sync.ensure_remote_catalog_dir"),
        patch(
            "bathos.sync._popen_rsync_watchdog",
            return_value=(_FakeProc(), type("E", (), {"is_set": lambda _self: False})()),
        ),
        patch("bathos.sync._sync_shadow_dir"),
    ):
        sync_catalog("engaging", cfg, cat, pull=True)

    err = capsys.readouterr().err
    assert "accelerators.driver" in err
    assert "slurm-888" in err


# ---------------------------------------------------------------------------
# Deliverable 3: Cross-interpreter reference env-blob capture helper + G07
# ---------------------------------------------------------------------------


def test_wp12b_capture_reference_env_blob_distinct_from_host(tmp_path: Path) -> None:
    from bathos.parity.env_capture_ref import ReferenceEnvCaptureError, capture_reference_env_blob

    ours_py = _clean_venv(tmp_path / "venv_ours")
    ref_py = _clean_venv(tmp_path / "venv_ref")

    # Install a distinct package only in venv_ref
    ref_site = next((tmp_path / "venv_ref" / "lib").glob("python*/site-packages"))
    ref_dist = ref_site / "ref_only_pkg-1.2.3.dist-info"
    ref_dist.mkdir(parents=True)
    (ref_dist / "METADATA").write_text("Metadata-Version: 2.1\nName: ref-only-pkg\nVersion: 1.2.3\n", encoding="utf-8")

    repo = tmp_path / "repo"
    _init_git_repo(repo, {"script.py": "print(1)\n"})
    store = tmp_path / "store"

    git_state = capture_run_git_state(repo / "script.py", repo)
    ours_cap = capture_env(
        argv=[str(ours_py), str(repo / "script.py")],
        cwd=repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert ours_cap is not None
    assert ours_cap.completeness == COMPLETE

    ref_sha = capture_reference_env_blob(
        python_executable=ref_py,
        store=store,
        cwd=repo,
        environ=_isolated_env(tmp_path, store=store),
    )
    assert isinstance(ref_sha, str) and len(ref_sha) == 64
    assert ref_sha != ours_cap.blob_sha256

    ref_blob = json.loads(ParityStore(store).get_bytes(ref_sha).decode("utf-8"))
    assert ref_blob["env_completeness"] == COMPLETE
    assert ref_blob["python"]["facts"]["venv"] == str((tmp_path / "venv_ref").resolve())
    assert "ref-only-pkg" in ref_blob["packages"]["packages"]
    assert "ref-only-pkg" not in ours_cap.blob["packages"]["packages"]

    # Negative controls: missing interpreter and disabled store
    with pytest.raises(ReferenceEnvCaptureError):
        capture_reference_env_blob(
            python_executable=tmp_path / "nonexistent-python",
            store=store,
            cwd=repo,
        )
    with pytest.raises(ParityStoreUnavailableError):
        capture_reference_env_blob(
            python_executable=ref_py,
            store=None,
            cwd=repo,
            environ=_isolated_env(tmp_path, store=None),
        )


def _run_compared_call_in_venv(
    py_exe: Path,
    *,
    side: str,
    src_root: Path,
    cwd: Path,
) -> dict[str, Any]:
    """Execute a real subprocess script in *py_exe* (separate PID) recording one compared_call."""
    import tempfile

    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(src_root)!r})\n"
        "from bathos.parity.compared_call import compared_call\n"
        "def _probe(x):\n"
        "    return x + 1\n"
        f"with compared_call(side={side!r}, frameworks=['none']) as cc:\n"
        "    cc.call(_probe, 1)\n"
        "print(json.dumps(cc.records[0]))\n"
    )
    with tempfile.TemporaryDirectory() as td:
        script_path = Path(td) / f"call_{side}.py"
        script_path.write_text(code, encoding="utf-8")
        proc = subprocess.run(
            [str(py_exe), str(script_path)],
            cwd=cwd,
            env={"PATH": "/usr/bin:/bin", "HOME": str(cwd)},
            capture_output=True,
            text=True,
            check=True,
        )
    return json.loads(proc.stdout.strip())


def test_wp12b_live_comparator_cross_venv_g07_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) Live comparator in another venv capturing via capture_reference_env_blob passes G07;
    (b) Live comparator in another venv WITHOUT ref_env_blob_sha256 grades G07 inconclusive (reference_env_incomplete).
    """
    from bathos.parity.env_capture_ref import capture_reference_env_blob

    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)

    repo, store, cat, decl_path, _decl = _workspace(tmp_path)
    text = without_declared_frameworks(decl_path.read_text(encoding="utf-8"))
    text = text.replace('pairing = "fixture"', 'pairing = "live"')
    decl_path.write_text(text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    decl = tomllib.loads(text)

    ours_py = _clean_venv(tmp_path / "venv_ours")
    ref_py = _clean_venv(tmp_path / "venv_ref")
    ref_repo = tmp_path / "ref_repo"
    ref_commit = _init_git_repo(ref_repo, {"ref_impl.py": "def fn(x):\n    return x + 1\n"})
    # Align declared upstream commit with ref_repo HEAD
    decl_text_aligned = text.replace(
        "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f", ref_commit
    )
    decl_path.write_text(decl_text_aligned, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    decl = tomllib.loads(decl_text_aligned)

    src_root = Path(__file__).resolve().parent.parent / "src"

    # Real subprocesses in separate venvs -> distinct PIDs
    ours_rec = _run_compared_call_in_venv(ours_py, side="ours", src_root=src_root, cwd=repo)
    ref_rec = _run_compared_call_in_venv(ref_py, side="reference", src_root=src_root, cwd=ref_repo)
    assert ours_rec["pid"] != ref_rec["pid"]
    ours_rec["code_key"] = {
        "status": "deferred",
        "provider": "file_hash",
        "source": "loaded_files",
        "package": "aminx",
    }

    # Capture ours env blob and ref env blob via helper
    git_state = capture_run_git_state(repo / "f.txt", repo)
    ours_cap = capture_env(
        argv=[str(ours_py), str(repo / "f.txt")],
        cwd=repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert ours_cap is not None and ours_cap.completeness == COMPLETE

    ref_sha = capture_reference_env_blob(
        python_executable=ref_py,
        store=store,
        cwd=ref_repo,
        environ=_isolated_env(tmp_path, store=store),
    )
    assert ref_sha != ours_cap.blob_sha256

    witnesses = {"reference_checkout": {"commit": ref_commit, "dirty": False, "status": "ok"}}

    # (a) With ref_env_blob_sha256 from helper -> G07 PASS
    assert git_state.sha is not None
    run_ok = _anchored(decl_path, "run-cross-ok", env_completeness=ours_cap.completeness)
    run_ok.env_blob_sha256 = ours_cap.blob_sha256
    run_ok.git_hash = git_state.sha
    run_ok.git_provenance_source = git_state.provenance_source
    write_run(run_ok, cat)
    rows = [{"module": "aminx", "sha256": "a" * 64}]
    assert (
        store_loaded_files(
            run_id=run_ok.id,
            merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        == "stored"
    )
    _scores_arr = np.array([1.0, 2.0], dtype=np.float32)
    _m_digs = {str(r["side"]): r["output_sha256"] for r in matching_both_sides({"scores": _scores_arr}, {"scores": _scores_arr})}
    ours_rec["output_sha256"] = _m_digs["ours"]
    ref_rec["output_sha256"] = _m_digs["reference"]
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run_ok.id,
        ours_arrays={"scores": _scores_arr},
        reference_arrays={"scores": _scores_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=[ours_rec, ref_rec],
        witnesses=witnesses,
        ref_env_blob_sha256=ref_sha,
    )
    seed_passing_nc(store, cat, "demo-record-v1", str(decl["use"][0]["id"]))
    cell_ok = _cell(
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result,
        decl,
    )
    assert cell_ok["verdict"] == "pass", cell_ok
    assert "env_partial" not in cell_ok["flags"]
    assert "reference_env_incomplete" not in cell_ok["flags"]
    assert cell_ok["env_evidence"][0]["reference_env"] == "separate_process"
    assert cell_ok["env_evidence"][0]["ref_env_blob_sha256"] == [ref_sha]

    # (b) Separate workspace WITHOUT ref_env_blob_sha256 -> G07 inconclusive (reference_env_incomplete)
    ws_b = tmp_path / "case_b"
    ws_b.mkdir()
    repo_b, store_b, cat_b, decl_path_b, _ = _workspace(ws_b)
    decl_path_b.write_text(decl_text_aligned, encoding="utf-8")
    declare_parity_record(decl_path_b, parity_store=store_b)
    git_b = capture_run_git_state(repo_b / "f.txt", repo_b)
    ours_cap_b = capture_env(
        argv=[str(ours_py), str(repo_b / "f.txt")],
        cwd=repo_b,
        git=git_b,
        lock_sha256=None,
        environ=_isolated_env(ws_b, store=store_b),
        settings=SETTINGS,
    )
    assert ours_cap_b is not None and ours_cap_b.completeness == COMPLETE

    assert git_b.sha is not None
    run_no_ref = _anchored(decl_path_b, "run-cross-noref", env_completeness=ours_cap_b.completeness)
    run_no_ref.env_blob_sha256 = ours_cap_b.blob_sha256
    run_no_ref.git_hash = git_b.sha
    run_no_ref.git_provenance_source = git_b.provenance_source
    write_run(run_no_ref, cat_b)
    assert (
        store_loaded_files(
            run_id=run_no_ref.id,
            merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
            cwd=store_b,
            environ={"BTH_PARITY_STORE": str(store_b)},
        )
        == "stored"
    )
    write_cell_evidence(
        store=store_b,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run_no_ref.id,
        ours_arrays={"scores": _scores_arr},
        reference_arrays={"scores": _scores_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=[ours_rec, ref_rec],
        witnesses=witnesses,
        ref_env_blob_sha256=None,
    )
    seed_passing_nc(store_b, cat_b, "demo-record-v1", str(decl["use"][0]["id"]))
    cell_no_ref = _cell(
        grade_parity_record(decl_path_b, parity_store=store_b, catalog_dir=cat_b, track_run=False).result,
        decl,
    )
    assert cell_no_ref["verdict"] == "inconclusive"
    assert "env_partial" in cell_no_ref["flags"]
    assert "reference_env_incomplete" in cell_no_ref["flags"]


def test_wp12b_cli_capture_ref_env_outputs_json(tmp_path: Path) -> None:
    from bathos.cli_cyclopts import app

    ref_py = _clean_venv(tmp_path / "venv_ref")
    ref_repo = tmp_path / "ref_repo"
    _init_git_repo(ref_repo, {"mod.py": "X = 1\n"})
    store = tmp_path / "store"

    res = CyclopticRunner().invoke(
        app,
        [
            "parity",
            "capture-ref-env",
            "--python",
            str(ref_py),
            "--parity-store",
            str(store),
            "--cwd",
            str(ref_repo),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    sha = payload["ref_env_blob_sha256"]
    assert isinstance(sha, str) and len(sha) == 64
    assert ParityStore(store).has(sha)


def test_wp12b_nc_editable_sibling_without_git_root_marked_git_unverified_and_partial(tmp_path: Path) -> None:
    """P1 #8: Editable sibling missing git_root is recorded as failed:git_unverified and keeps completeness partial."""
    venv_py = _clean_venv(tmp_path / "venv")
    main_repo = tmp_path / "main_proj"
    sib_dir = tmp_path / "sib_no_git"
    _init_git_repo(main_repo, {"run.py": "print(1)\n"})
    (sib_dir / "sib_no_git").mkdir(parents=True)
    (sib_dir / "sib_no_git" / "__init__.py").write_text("X = 1\n", encoding="utf-8")

    site = next((tmp_path / "venv" / "lib").glob("python*/site-packages"))
    _install_editable_dist(site, "sib-no-git", sib_dir, "sib_no_git")

    store = tmp_path / "store"
    git_state = capture_run_git_state(main_repo / "run.py", main_repo)
    cap = capture_env(
        argv=[str(venv_py), str(main_repo / "run.py")],
        cwd=main_repo,
        git=git_state,
        lock_sha256=None,
        environ=_isolated_env(tmp_path, store=store),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.completeness == PARTIAL
    es = cap.blob["editable_siblings"]
    assert es["status"] == "failed:git_unverified"
    sibs = {s["package"]: s for s in es["siblings"]}
    assert "sib-no-git" in sibs
    assert sibs["sib-no-git"]["status"] == "failed:git_unverified"
    assert sibs["sib-no-git"]["patch_status"] == "failed:git_unverified"
    assert sibs["sib-no-git"]["git_root"] is None
