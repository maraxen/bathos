"""Tests for WP21a: §7.5 declaration anchors + #2683 package & import-closure anchors."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from bathos.blast_radius import assess_blast_radius
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.mcp import blast_radius_assess_tool, mcp_blast_radius_assess_tool
from bathos.parity.exit_shim import store_loaded_files
from bathos.parity.store import ParityStore
from bathos.schema import Run


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    return path


def _make_decl_toml(
    *,
    ref_id: str,
    registry_id: str,
    tolerance_basis: str,
    tolerance_basis_run_id: str = "",
) -> bytes:
    be_line = (
        f'basis_evidence = {{ run_id = "{tolerance_basis_run_id}", data_tier = "toy", shapes = ["1"], dtypes = ["float32"] }}\n'
        if tolerance_basis_run_id
        else ""
    )
    text = f"""
[parity]
schema_version = 1
record_id = "rec-1"
kind = "numerical"
scope = "unit"
component = "model"

[[reference]]
id = "{ref_id}"
role = "comparator"
kind = "sealed_dump"
licence = "MIT"

[registry]
registry_id = "{registry_id}"
drift_status_max_age_days = 30

[[tolerance]]
id = "tol-main"
dtype = "float32"
applies_to = ["model"]
atol = 1e-4
rtol = 1e-4
basis = "{tolerance_basis}"
{be_line}"""
    return text.encode("utf-8")


@pytest.fixture
def wp21a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = _init_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    store_root = tmp_path / "parity_store"
    store = ParityStore(store_root)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store_root))
    return {"repo": repo, "cat": cat, "store": store, "store_root": store_root}


def test_declaration_anchors_reference_registry_tolerance_basis(wp21a_env):
    """§7.5 anchors: --reference, --registry, and --tolerance-basis flag runs citing declarations."""
    repo, cat, store = wp21a_env["repo"], wp21a_env["cat"], wp21a_env["store"]

    reg_a = "a" * 64
    reg_b = "b" * 64
    decl_a = _make_decl_toml(
        ref_id="paper-ref-2024",
        registry_id=reg_a,
        tolerance_basis="owner_stated",
        tolerance_basis_run_id="run-tol-owner-1",
    )
    decl_b = _make_decl_toml(
        ref_id="upstream-v2",
        registry_id=reg_b,
        tolerance_basis="decomposition_floor",
        tolerance_basis_run_id="run-tol-floor-1",
    )
    sha_a = store.put_bytes(decl_a)
    sha_b = store.put_bytes(decl_b)

    r_a = Run(
        id="run-decl-a",
        project_slug="proj",
        command="python run_a.py",
        argv=["python", "run_a.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        declaration_blob_sha256=sha_a,
    )
    r_b = Run(
        id="run-decl-b",
        project_slug="proj",
        command="python run_b.py",
        argv=["python", "run_b.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        declaration_blob_sha256=sha_b,
    )
    r_plain = Run(
        id="run-plain",
        project_slug="proj",
        command="python plain.py",
        argv=["python", "plain.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    r_missing = Run(
        id="run-missing-decl",
        project_slug="proj",
        command="python missing.py",
        argv=["python", "missing.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        declaration_blob_sha256="f" * 64,
    )
    for r in (r_a, r_b, r_plain, r_missing):
        write_run(r, cat)
    compact(cat)

    # 1. reference:<id>
    rep_ref = assess_blast_radius(cat, repo, reference="reference:paper-ref-2024")
    assert rep_ref.anchor_kind == "reference"
    assert [m.run_id for m in rep_ref.affected] == [r_a.id]
    assert r_b.id in rep_ref.unaffected_run_ids
    assert r_plain.id in rep_ref.unaffected_run_ids
    assert rep_ref.unverifiable_run_ids == [r_missing.id]

    # 2. registry:<id>
    rep_reg = assess_blast_radius(cat, repo, registry=f"registry:{reg_b}")
    assert rep_reg.anchor_kind == "registry"
    assert [m.run_id for m in rep_reg.affected] == [r_b.id]
    assert r_a.id in rep_reg.unaffected_run_ids
    assert rep_reg.unverifiable_run_ids == [r_missing.id]

    # 3. tolerance_basis:<run_id> (Spec §3.7, §7.5)
    rep_tol = assess_blast_radius(cat, repo, tolerance_basis="tolerance_basis:run-tol-floor-1")
    assert rep_tol.anchor_kind == "tolerance_basis"
    assert [m.run_id for m in rep_tol.affected] == [r_b.id]
    assert r_a.id in rep_tol.unaffected_run_ids
    assert rep_tol.unverifiable_run_ids == [r_missing.id]

    # NC: categorical basis ("decomposition_floor") must NOT match --tolerance-basis
    rep_tol_cat = assess_blast_radius(cat, repo, tolerance_basis="decomposition_floor")
    assert rep_tol_cat.affected == []
    assert r_b.id in rep_tol_cat.unaffected_run_ids


def test_package_anchor_vs_dependency_lock_comparison_denxity(wp21a_env):
    """Documented comparison: package:denxity@<range> flags affected runs that --dependency misses."""
    repo, cat, store = wp21a_env["repo"], wp21a_env["cat"], wp21a_env["store"]

    lockfile = repo / "uv.lock"
    lockfile.write_text('version = 1\n[[package]]\nname = "demistify"\nversion = "0.1.0"\n', encoding="utf-8")
    lock_sha = hashlib.sha256(lockfile.read_bytes()).hexdigest()

    def _put_env(packages: dict[str, str], *, commit: str | None = None) -> str:
        blob = {
            "schema": "bathos.env_blob/1",
            "packages": {"status": "captured", "packages": packages},
        }
        if commit:
            blob["package_commits"] = {"denxity": commit}
        raw = json.dumps(blob, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return store.put_bytes(raw)

    # Both runs share the exact same uv.lock hash (e.g. editable/local denxity reinstall without lockfile change)
    sha_bad = _put_env({"denxity": "0.4.2", "demistify": "0.1.0"}, commit="deadbeef1234")
    sha_good = _put_env({"denxity": "0.5.1", "demistify": "0.1.0"}, commit="cafebabe5678")

    r_bad = Run(
        id="run-denxity-bad",
        project_slug="demistify",
        command="python run_demistify.py",
        argv=["python", "run_demistify.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        dependency_lock_sha256=lock_sha,
        env_blob_sha256=sha_bad,
    )
    r_good = Run(
        id="run-denxity-good",
        project_slug="demistify",
        command="python run_demistify.py",
        argv=["python", "run_demistify.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        dependency_lock_sha256=lock_sha,
        env_blob_sha256=sha_good,
    )
    write_run(r_bad, cat)
    write_run(r_good, cat)
    compact(cat)

    # Whole-lockfile --dependency anchor misses r_bad because dependency_lock_sha256 matches uv.lock
    dep_report = assess_blast_radius(cat, repo, dependency=True)
    assert dep_report.affected == []
    assert set(dep_report.unaffected_run_ids) == {r_bad.id, r_good.id}

    # --package denxity@>=0.4.0,<0.5.0 inspects env_blob_sha256 and catches r_bad!
    pkg_report = assess_blast_radius(cat, repo, package="package:denxity@>=0.4.0,<0.5.0")
    assert pkg_report.anchor_kind == "package"
    assert [m.run_id for m in pkg_report.affected] == [r_bad.id]
    assert pkg_report.unaffected_run_ids == [r_good.id]

    # Commit-based package anchor also matches
    pkg_commit_rep = assess_blast_radius(cat, repo, package="denxity@deadbeef")
    assert [m.run_id for m in pkg_commit_rep.affected] == [r_bad.id]


def test_import_closure_anchor_and_unverifiable_nc(wp21a_env, monkeypatch: pytest.MonkeyPatch):
    """NC: --import-closure classifies runs with no loaded-files list as unverifiable, NEVER unaffected."""
    repo, cat, store_root = wp21a_env["repo"], wp21a_env["cat"], wp21a_env["store_root"]

    r_hit = Run(
        id="run-imp-hit",
        project_slug="proj",
        command="python a.py",
        argv=["python", "a.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    r_miss = Run(
        id="run-imp-miss",
        project_slug="proj",
        command="python b.py",
        argv=["python", "b.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    r_nolist = Run(
        id="run-imp-nolist",
        project_slug="proj",
        command="python c.py",
        argv=["python", "c.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    r_none_cov = Run(
        id="run-imp-none-cov",
        project_slug="proj",
        command="python d.py",
        argv=["python", "d.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    for r in (r_hit, r_miss, r_nolist, r_none_cov):
        write_run(r, cat)
    compact(cat)

    env = {"BTH_PARITY_STORE": str(store_root)}
    store_loaded_files(
        run_id=r_hit.id,
        merged={
            "schema": "bathos.loaded_files/4",
            "coverage": "exit_hook_only",
            "processes": [{"pid": 1}],
            "unreadable_records": 0,
            "modules": [
                {"module": "denxity.kernel.grid", "path": "src/denxity/kernel/grid.py", "sha256": "a" * 64}
            ],
        },
        cwd=repo,
        environ=env,
    )
    store_loaded_files(
        run_id=r_miss.id,
        merged={
            "schema": "bathos.loaded_files/4",
            "coverage": "exit_hook_only",
            "processes": [{"pid": 2}],
            "unreadable_records": 0,
            "modules": [
                {"module": "numpy.core", "path": "numpy/core.py", "sha256": "b" * 64}
            ],
        },
        cwd=repo,
        environ=env,
    )
    store_loaded_files(
        run_id=r_none_cov.id,
        merged={
            "schema": "bathos.loaded_files/4",
            "coverage": "none",
            "processes": [],
            "unreadable_records": 0,
            "modules": [],
        },
        cwd=repo,
        environ=env,
    )

    rep = assess_blast_radius(cat, repo, import_closure="denxity.kernel")
    assert rep.anchor_kind == "import_closure"
    assert [m.run_id for m in rep.affected] == [r_hit.id]
    assert rep.unaffected_run_ids == [r_miss.id]
    assert set(rep.unverifiable_run_ids) == {r_nolist.id, r_none_cov.id}
    assert rep.unverifiable_count == 2
    assert r_nolist.id not in rep.unaffected_run_ids
    assert r_none_cov.id not in rep.unaffected_run_ids

    from bathos.mcp_auth import get_or_create_token

    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(repo.parent / "mcp_token"))
    token = get_or_create_token()

    tool_res = asyncio.run(
        mcp_blast_radius_assess_tool(
            catalog_dir=str(cat),
            project_root=str(repo),
            import_closure="denxity.kernel",
            flag=False,
            token=token,
        )
    )
    assert set(tool_res["unverifiable_run_ids"]) == {r_nolist.id, r_none_cov.id}
    assert tool_res["unverifiable_count"] == 2
    assert [m["run_id"] for m in tool_res["affected"]] == [r_hit.id]

    cli_res = blast_radius_assess_tool(
        catalog_dir=str(cat),
        project_root=str(repo),
        reference="paper-ref-2024",
        import_closure="denxity.kernel",
        flag=False,
    )
    assert "error" in cli_res

    from bathos.cli_cyclopts import app

    app(
        [
            "blast-radius",
            "assess",
            "--catalog-dir",
            str(cat),
            "--project-root",
            str(repo),
            "--import-closure",
            "denxity.kernel",
            "--no-flag",
        ]
    )


def test_package_anchor_matches_editable_siblings_in_env_blob(wp21a_env):
    """P1 #7: --package reads env_blob['editable_siblings']['siblings'] (normalized name + commit/version)."""
    repo, cat, store = wp21a_env["repo"], wp21a_env["cat"], wp21a_env["store"]
    sha_sib = store.put_bytes(
        json.dumps(
            {
                "schema": "bathos.env_blob/1",
                "packages": {"status": "captured", "packages": {"demistify": "0.1.0"}},
                "editable_siblings": {
                    "status": "captured",
                    "siblings": [
                        {
                            "package": "sib-pkg",
                            "version": "0.2.3",
                            "commit": "abcdef1234567890",
                            "dirty": False,
                        }
                    ],
                },
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    r_sib = Run(
        id="run-sib-hit",
        project_slug="demistify",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        env_blob_sha256=sha_sib,
    )
    write_run(r_sib, cat)
    compact(cat)

    rep_commit = assess_blast_radius(cat, repo, package="sib_pkg@abcdef12")
    assert [m.run_id for m in rep_commit.affected] == [r_sib.id]

    rep_ver = assess_blast_radius(cat, repo, package="sib_pkg<0.3")
    assert [m.run_id for m in rep_ver.affected] == [r_sib.id]

    rep_miss = assess_blast_radius(cat, repo, package="sib_pkg@99999999")
    assert rep_miss.affected == []
    assert r_sib.id in rep_miss.unaffected_run_ids
