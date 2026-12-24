"""Tests for Ring 3 Wave 3 WP45: unified pin set, staleness engine, and G22 (Spec 261123 §3.15, §9.3.2, §12.2)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode, ParityStaleError
from bathos.mcp import parity_stale_tool
from bathos.parity.axes import (
    ACTIVE_G_CODES,
    RING3_WAVE2_ACTIVE_G_CODES,
    RING3_WP45_G_CODES,
    compute_axes_and_clauses,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.pins import (
    PIN_SET_SCHEMA_VERSION,
    _to_repo_rel,
    assess_record_staleness,
    compute_python_closure,
    evaluate_g22_record,
    extract_pool_critical_env,
    install_staleness_overlay,
    invoke_code_key_plugins_subprocess,
    loaded_outside_closure,
    make_staleness_overlay_hook,
    row_is_stale,
    strip_environment_backend_keys,
    uninstall_staleness_overlay,
)
from bathos.parity.report import build_parity_report
from bathos.parity.schema import compute_cell_id
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import install_declare_seed, render_test_declaration
from tests._parity_registry_seed import seed_default_test_registry

runner = CyclopticRunner()

_REF_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_REF_COMMIT_BUMPED = "9999999999999999999999999999999999999999"


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, files: dict[str, str] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init"], repo)
    _git(["config", "user.email", "t@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    to_add = [".bth.toml"]
    for rel, content in (files or {"src/pkg/__init__.py": "", "src/pkg/model.py": "def forward(x):\n    return x + 1\n"}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        to_add.append(rel)
    _git(["add", *to_add], repo)
    _git(["commit", "--no-verify", "-m", "init"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        str(c["component_id"]),
        str(c["use_id"]),
        c["knob_setting"],
        c["axis_value"],
        str(c["data_tier"]),
        str(c["pairing"]),
    )


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _store_env_blob(
    store: ParityStore,
    *,
    hostname: str = "node-a",
    git_sha: str = "a" * 40,
    jax_ver: str = "0.11.1",
    python_ver: str = "3.13.1",
) -> str:
    blob = {
        "schema": "env_blob/1",
        "hostname": hostname,
        "git": {"status": "ok", "commit": git_sha, "dirty": False},
        "groups": {
            "python": {"version": python_ver},
            "accelerators": {"jax": jax_ver, "jaxlib": jax_ver, "cuda": "12.4"},
            "env": {"status": "captured", "values": {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"}, "redacted": []},
        },
    }
    return store.put_bytes(json.dumps(blob, sort_keys=True).encode("utf-8"))


def _write_run_and_evidence(
    *,
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    git_hash: str,
    env_blob_sha: str,
    ref_env_sha: str,
    code_key_override: dict[str, Any] | None = None,
    ours_arr: np.ndarray | None = None,
    ref_arr: np.ndarray | None = None,
    ref_commit: str = _REF_COMMIT,
    input_shas: list[str] | None = None,
    timestamp: datetime | None = None,
) -> None:
    oa = np.array([1.0, 2.0, 3.0], dtype=np.float32) if ours_arr is None else ours_arr
    ra = oa.copy() if ref_arr is None else ref_arr
    inps = input_shas or ["1" * 64]
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=git_hash,
            git_branch="main",
            git_dirty=False,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_blob_sha,
            declaration_blob_sha256=_sha_of(decl_path),
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=timestamp or datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        ),
        cat,
    )
    rows = [{"module": "pkg", "sha256": "a" * 64}, {"module": "pkg.model", "sha256": "b" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["pkg"])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    calls = matching_both_sides({"scores": oa}, {"scores": ra})
    for c in calls:
        if c.get("side") == "ours":
            if code_key_override is not None:
                c["code_key"] = dict(code_key_override)
            else:
                c["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "pkg"}
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": oa},
        reference_arrays={"scores": ra},
        input_sha256={"ours": inps, "reference": inps},
        compared_calls=calls,
        witnesses={"reference_checkout": {"commit": ref_commit, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=ref_env_sha,
    )


def _make_live_record(
    tmp_path: Path,
    *,
    record_id: str = "wp45-live-v1",
    files: dict[str, str] | None = None,
    code_key_override: dict[str, Any] | None = None,
    hostname: str = "node-a",
) -> tuple[Path, Path, Path, Path, dict[str, Any], str]:
    repo = tmp_path / f"repo_{record_id}"
    commit = _init_repo(repo, files=files)
    store = tmp_path / f"store_{record_id}"
    cat = tmp_path / f"cat_{record_id}"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration(record_id, impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    )
    raw = raw.replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, hostname=hostname, git_sha=commit)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=record_id,
        cell_id=cid,
        run_id=f"run-{record_id}",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override=code_key_override,
    )
    seed_passing_nc(store, cat, record_id, "score-main")
    return repo, store, cat, decl_path, decl, commit


# ---------------------------------------------------------------------------
# Gate Activation, Errors, Pin-Set Schema & Environment Exclusions
# ---------------------------------------------------------------------------


def test_g22_active_and_error_code_registered() -> None:
    assert "G22" in RING3_WP45_G_CODES
    assert "G22" in ACTIVE_G_CODES
    assert RING3_WAVE2_ACTIVE_G_CODES < ACTIVE_G_CODES
    assert len(ACTIVE_G_CODES) == 26
    assert BathosErrorCode.PARITY_STALE_ERROR in RESOLUTION_HINTS
    assert EXCEPTION_TO_CODE["ParityStaleError"] == BathosErrorCode.PARITY_STALE_ERROR
    err = ParityStaleError("stale pin")
    assert err.code == BathosErrorCode.PARITY_STALE_ERROR


def test_pin_set_populated_on_grade_excludes_git_sha_hostname_and_numpy_version(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, commit = _make_live_record(
        tmp_path,
        record_id="wp45-pins-v1",
        code_key_override={
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
        },
        hostname="host-alpha",
    )
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    cell = graded.result["cells"][0]
    pin_set = cell["pin_set"]
    assert pin_set["schema_version"] == PIN_SET_SCHEMA_VERSION
    assert pin_set["standard_version"] == graded.result["standard_version"]
    assert pin_set["grader_version"] == graded.result["grader_version"]
    assert pin_set["registry_id"]
    assert pin_set["reference"]["kind"] == "upstream_live"
    assert pin_set["reference"]["commit"] == _REF_COMMIT
    assert pin_set["inputs"]["ours"] == ["1" * 64]
    assert pin_set["inputs"]["reference"] == ["1" * 64]
    assert "numpy_version" not in pin_set["comparison_backend"]
    assert pin_set["comparison_backend"]["name"]
    assert pin_set["comparison_backend"]["distribution"]
    assert pin_set["comparison_backend"]["file_sha256"]
    assert pin_set["adapters_and_extractors"]["adapters"]
    assert pin_set["declaration_entries"]["use_id"] == "score-main"
    assert pin_set["code_key"]["constants_digests"] == ["2" * 64]
    # Hostname and git_sha must NEVER be in pool_critical_env pins
    env_dump = json.dumps(pin_set["pool_critical_env"], sort_keys=True)
    assert "host-alpha" not in env_dump
    assert commit not in env_dump
    # Freshness axis basis pending cleared now that G22 is active
    fresh_ax = graded.result["clauses"][0]["axes"]["freshness"]
    assert fresh_ax["value"] == "current"
    assert fresh_ax["axis_basis_pending"] == []
    assert graded.result["clauses"][0]["axes"]["assurance"]["pending_count"] == 0

    # Verify remains deterministic
    assert grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True).verified is True

    # Report staleness section populated (not "not computed")
    _, report = build_parity_report(graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
    assert isinstance(report["staleness"], dict)
    assert report["staleness"]["freshness"] == "current"
    assert report["staleness"]["stale_count"] == 0


def test_strip_backend_and_pool_critical_env_helpers() -> None:
    stripped = strip_environment_backend_keys(
        {"name": "numpy", "distribution": "cisternal-core", "file_sha256": "a" * 64, "numpy_version": "2.1.0"}
    )
    assert stripped == {"name": "numpy", "distribution": "cisternal-core", "file_sha256": "a" * 64}
    b1 = {"hostname": "h1", "git": {"commit": "a" * 40}, "groups": {"python": {"version": "3.13.1"}, "accelerators": {"jax": "0.11.1"}}}
    b2 = {"hostname": "h2", "git": {"commit": "b" * 40}, "groups": {"python": {"version": "3.13.1"}, "accelerators": {"jax": "0.11.1"}}}
    assert extract_pool_critical_env(b1) == extract_pool_critical_env(b2)


# ---------------------------------------------------------------------------
# All 16 Required WP45 NCs (Spec §12.2 lines 4838–4848)
# ---------------------------------------------------------------------------


def test_nc1_bumped_comparator_commit_marks_stale_preserves_verdict(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, _commit = _make_live_record(tmp_path, record_id="nc1-ref-v1")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert graded.result["cells"][0]["verdict"] == "pass"

    res = assess_record_staleness(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        reference_heads={"upstream": _REF_COMMIT_BUMPED},
    )
    assert res["freshness"] == "stale"
    assert res["stale_count"] == 1
    assert res["freshness_token"] == "stale (1)"
    cell = res["cells"][0]
    assert cell["verdict"] == "pass"
    assert any(ov.startswith("stale(reference") for ov in cell["overlays"])


def test_nc2_stale_declared_deviation_cell_freshness_stale_1(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl, _commit = _make_live_record(tmp_path, record_id="nc2-dev-v1")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    # Construct a declared_deviation cell in R U D with a stale overlay
    d_cell = dict(graded.result["cells"][0])
    d_cell["verdict"] = "declared_deviation"
    d_cell["overlays"] = ["stale(reference: old -> new)"]
    clauses, _gates, _counts = compute_axes_and_clauses(
        declaration=decl,
        cells=[d_cell],
        active_g_codes=ACTIVE_G_CODES,
        knobs_uncovered=0,
    )
    assert clauses[0]["axes"]["freshness"]["value"] == "stale"
    assert clauses[0]["axes"]["freshness"]["stale_count"] == 1
    assert clauses[0]["axes"]["freshness"]["axis_basis_pending"] == []

    # Also test via assess_record_staleness on a result containing a declared_deviation cell
    res_path = graded.result_path
    res_obj = json.loads(res_path.read_text(encoding="utf-8"))
    res_obj["cells"][0]["verdict"] = "declared_deviation"
    res_path.write_text(json.dumps(res_obj), encoding="utf-8")
    stale_out = assess_record_staleness(
        res_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        reference_heads={"upstream": _REF_COMMIT_BUMPED},
    )
    assert stale_out["freshness"] == "stale"
    assert stale_out["stale_count"] == 1
    assert stale_out["freshness_token"] == "stale (1)"
    assert stale_out["cells"][0]["verdict"] == "declared_deviation"


def test_nc3_nc4_nc5_nc6_nc7_nc10_code_key_and_closure_rules(tmp_path: Path) -> None:
    repo = tmp_path / "repo_code"
    model_src_v1 = (
        "def preprocess(x):\n"
        "    return x * 1.0\n\n"
        "def _inner_helper(z):\n"
        "    return z + 1.0\n\n"
        "def forward(x):\n"
        "    return _inner_helper(x)\n\n"
        "def host_callback(y):\n"
        "    return y + 2.0\n"
    )
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/model.py": model_src_v1,
            "src/pkg/unrelated.py": "VAL = 1\n",
        },
    )
    store = tmp_path / "store_code"
    cat = tmp_path / "cat_code"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("nc-code-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "nc-code-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)

    gkey_v1 = {
        "status": "ok",
        "provider": "xtrax",
        "coverage": "graph_key",
        "graph_key": "1" * 64,
        "code_digest": "1" * 64,
        "constants_digest": "2" * 64,
        "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
        "entry_file": "src/pkg/model.py",
        "entry_qualname": "forward",
        "external_bodies": [{"primitive": "pure_callback", "file": "src/pkg/model.py", "qualname": "host_callback"}],
    }
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="nc-code-v1",
        cell_id=cid,
        run_id="run-code-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override=gkey_v1,
    )
    seed_passing_nc(store, cat, "nc-code-v1", "score-main")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    # NC 4: Comment-only edit inside lowered function -> NOT stale
    (repo / "src/pkg/model.py").write_text(
        model_src_v1.replace("    return _inner_helper(x)", "    # comment inside lowered fn\n    return _inner_helper(x)"),
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "comment only"], repo)
    c_comment = _git(["rev-parse", "HEAD"], repo)
    r_nc4 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c_comment,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc4["freshness"] == "current", f"unexpected stale in NC4: {r_nc4['reasons']} / {r_nc4['stale_cells']}"

    # NC 6: Inner-helper rename with unchanged graph_key -> NOT stale
    (repo / "src/pkg/model.py").write_text(
        model_src_v1.replace("_inner_helper", "_inner_helper_renamed"),
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "rename inner helper"], repo)
    c_rename = _git(["rev-parse", "HEAD"], repo)
    r_nc6 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c_rename,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc6["freshness"] == "current"

    # NC 10: Changed commit id (unrelated file) with unchanged code key -> NOT stale
    (repo / "src/pkg/unrelated.py").write_text("VAL = 999\n", encoding="utf-8")
    _git(["add", "src/pkg/unrelated.py"], repo)
    _git(["commit", "--no-verify", "-m", "unrelated edit"], repo)
    c_unrel = _git(["rev-parse", "HEAD"], repo)
    r_nc10 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c_unrel,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc10["freshness"] == "current"

    # NC 3: Computation change -> graph_key changed -> STALE
    r_nc3 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c1,
        repo_root=repo,
        target_code_keys={"graph_key": "9" * 64, "code_digest": "9" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc3["freshness"] == "stale"
    assert r_nc3["stale_count"] == 1

    # Splat / constants_digest change -> STALE
    r_const = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c1,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "8" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_const["freshness"] == "stale"
    assert any("constants" in r for r in r_const["reasons"])

    # NC 5: Host-side preprocessing edit -> STALE via closure
    (repo / "src/pkg/model.py").write_text(
        model_src_v1.replace("return x * 1.0", "return x * 2.0"),
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "edit host preprocess"], repo)
    c_host = _git(["rev-parse", "HEAD"], repo)
    r_nc5 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c_host,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc5["freshness"] == "stale"
    assert any("closure" in r for r in r_nc5["reasons"])

    # NC 7: pure_callback body edit -> STALE via closure
    (repo / "src/pkg/model.py").write_text(
        model_src_v1.replace("return y + 2.0", "return y + 3.0"),
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "edit pure_callback body"], repo)
    c_cb = _git(["rev-parse", "HEAD"], repo)
    r_nc7 = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c_cb,
        repo_root=repo,
        target_code_keys={"graph_key": "1" * 64, "code_digest": "1" * 64, "constants_digest": "2" * 64, "scope": gkey_v1["scope"]},
    )
    assert r_nc7["freshness"] == "stale"
    assert any("closure" in r or "external_body" in r for r in r_nc7["reasons"])


def test_nc8_dependency_bump_changing_graph_or_closure_is_stale(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, commit = _make_live_record(
        tmp_path,
        record_id="nc8-dep-v1",
        code_key_override={
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
        },
    )
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        target_env={"groups": {"python": {"version": "3.13.1"}, "accelerators": {"jax": "0.11.1", "jaxlib": "0.11.2"}}},
        target_code_keys={
            "graph_key": "5" * 64,
            "code_digest": "5" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.2", "backend": "cpu", "device_kind": "cpu"},
        },
    )
    assert res["freshness"] == "stale"
    assert res["stale_count"] == 1
    assert commit


def test_nc9_hostname_only_change_is_not_stale(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, _commit = _make_live_record(
        tmp_path,
        record_id="nc9-host-v1",
        hostname="compute-node-01",
    )
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        target_env={
            "hostname": "compute-node-99",
            "git": {"commit": "f" * 40},
            "groups": {
                "python": {"version": "3.13.1"},
                "accelerators": {"jax": "0.11.1", "jaxlib": "0.11.1", "cuda": "12.4"},
                "env": {"status": "captured", "values": {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"}, "redacted": []},
            },
        },
    )
    assert res["freshness"] == "current"
    assert res["stale_count"] == 0


def test_nc11_fixture_producer_script_changed_is_stale(tmp_path: Path) -> None:
    repo = tmp_path / "repo_fix"
    prod_script = repo / "scripts" / "produce_fixture.py"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/model.py": "def forward(x):\n    return x\n",
            "scripts/produce_fixture.py": "def run():\n    return [1.0, 2.0, 3.0]\n",
        },
    )
    store = tmp_path / "store_fix"
    cat = tmp_path / "cat_fix"
    init_catalog(cat)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    sd_res = write_sealed_dump(
        store=store,
        arrays={"scores": arr},
        upstream_repo="https://github.com/bathos-tests/ref",
        upstream_commit=_REF_COMMIT,
        producer_script=prod_script,
        producer_run_id="run-prod-fixture-1",
        runtime={"jax": {"version": "0.11.1"}},
        input_quantization="single_arm",
    )

    raw = without_declared_frameworks(render_test_declaration("nc11-fixture-v1", impl_name="pkg"))
    raw = raw.replace(
        "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180",
        sd_res.dump_sha256,
    ).replace(
        "run_prod_71c2",
        "run-prod-fixture-1",
    ).replace(
        "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f",
        _REF_COMMIT,
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "nc11-fixture-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="nc11-fixture-v1",
        cell_id=cid,
        run_id="run-fix-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        ours_arr=arr,
        ref_arr=arr,
    )
    seed_passing_nc(store, cat, "nc11-fixture-v1", "score-main", ref_arr=arr)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert graded.result["cells"][0]["pin_set"]["reference"]["producer_key"] == sd_res.manifest["producer"]["producer_digest"]

    # Mutate producer script -> stale!
    prod_script.write_text("def run():\n    return [1.0, 2.0, 4.0]\n", encoding="utf-8")
    stale_res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        producer_script_path=prod_script,
    )
    assert stale_res["freshness"] == "stale"
    assert stale_res["stale_count"] == 1
    assert any("fixture" in ov or "producer" in ov for ov in stale_res["cells"][0]["overlays"])


def test_nc12_dynamic_import_in_closure_is_stale_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo_dyn"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/model.py": (
                "import importlib\n"
                "def load_plugin(name):\n"
                "    return importlib.import_module(name)\n"
                "def forward(x):\n"
                "    return x\n"
            ),
        },
    )
    store = tmp_path / "store_dyn"
    cat = tmp_path / "cat_dyn"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("nc12-dyn-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "nc12-dyn-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="nc12-dyn-v1",
        cell_id=cid,
        run_id="run-dyn-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override={
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "pkg",
            "entry_file": "src/pkg/model.py",
        },
    )
    seed_passing_nc(store, cat, "nc12-dyn-v1", "score-main")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c1,
        repo_root=repo,
    )
    assert res["freshness"] == "stale"
    assert res["stale_count"] == 1
    assert any("dynamic" in r or "closure" in r for r in res["reasons"])


def test_nc13_jax_release_change_is_incomparable_and_stale(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, _commit = _make_live_record(
        tmp_path,
        record_id="nc13-jax-v1",
        code_key_override={
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.10.0", "jaxlib": "0.10.0", "backend": "cpu", "device_kind": "cpu"},
        },
    )
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    # Even with identical hex graph_key, different JAX release MUST be incomparable -> stale!
    res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        target_code_keys={
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
        },
    )
    assert res["freshness"] == "stale"
    assert res["incomparable"] is True
    assert res["stale_count"] == 1
    assert any("incomparable" in ov for ov in res["cells"][0]["overlays"])


def _setup_chained_chain(
    tmp_path: Path,
    *,
    base_stale_at_grade: bool = False,
) -> dict[str, Any]:
    """Create a 3-record chain A -> B -> C in one parity store and catalog."""
    repo = tmp_path / "repo_chain"
    commit = _init_repo(repo)
    store = tmp_path / "store_chain"
    cat = tmp_path / "cat_chain"
    init_catalog(cat)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=commit)
    ref_env_sha = complete_reference_env_blob(store)

    # Record A (upstream_live)
    raw_a = without_declared_frameworks(render_test_declaration("chain-a-v1", impl_name="pkg"))
    raw_a = raw_a.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_a_path = repo / "chain-a-v1.parity.bth.toml"
    decl_a_path.write_text(raw_a, encoding="utf-8")
    res_decl_a = declare_parity_record(decl_a_path, parity_store=store)
    seed_default_test_registry(store)
    decl_a = tomllib.loads(raw_a)
    cid_a = _cell_id(decl_a)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_a_path,
        record_id="chain-a-v1",
        cell_id=cid_a,
        run_id="run-chain-a",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
    )
    seed_passing_nc(store, cat, "chain-a-v1", "score-main")
    hooks_a = [lambda _cell, _decl: ["stale(code)"]] if base_stale_at_grade else []
    graded_a = grade_parity_record(
        decl_a_path,
        parity_store=store,
        catalog_dir=cat,
        track_run=False,
        overlay_hooks=hooks_a,
    )
    a_bytes = graded_a.result_path.read_bytes()
    a_sha = pstore.put_bytes(a_bytes)
    (pstore.root / "results").mkdir(parents=True, exist_ok=True)
    (pstore.root / "results" / "chain-a-v1.json").write_bytes(a_bytes)

    def _make_child(rec_id: str, parent_id: str, parent_decl_sha: str, parent_res_sha: str, run_id: str) -> tuple[Path, Any, str, str]:
        raw_x = without_declared_frameworks(render_test_declaration(rec_id, impl_name="pkg"))
        raw_x = raw_x.replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
            'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "chained_record"\n'
            f'identity = {{ base_record = "{parent_id}@{parent_decl_sha[:12]}", base_result_sha256 = "{parent_res_sha}", repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
        ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
            'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
        )
        dp = repo / f"{rec_id}.parity.bth.toml"
        dp.write_text(raw_x, encoding="utf-8")
        d_info = declare_parity_record(dp, parity_store=store)
        d_parsed = tomllib.loads(raw_x)
        cid_x = _cell_id(d_parsed)
        _write_run_and_evidence(
            store=store,
            cat=cat,
            decl_path=dp,
            record_id=rec_id,
            cell_id=cid_x,
            run_id=run_id,
            git_hash=commit,
            env_blob_sha=env_sha,
            ref_env_sha=ref_env_sha,
        )
        seed_passing_nc(store, cat, rec_id, "score-main")
        gx = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
        x_bytes = gx.result_path.read_bytes()
        x_sha = pstore.put_bytes(x_bytes)
        (pstore.root / "results" / f"{rec_id}.json").write_bytes(x_bytes)
        return dp, gx, d_info.declaration_sha256, x_sha

    decl_b_path, graded_b, b_decl_sha, b_sha = _make_child(
        "chain-b-v1", "chain-a-v1", res_decl_a.declaration_sha256, a_sha, "run-chain-b"
    )
    decl_c_path, graded_c, _c_decl_sha, _c_sha = _make_child(
        "chain-c-v1", "chain-b-v1", b_decl_sha, b_sha, "run-chain-c"
    )
    return {
        "repo": repo,
        "store": store,
        "cat": cat,
        "decl_a_path": decl_a_path,
        "decl_b_path": decl_b_path,
        "decl_c_path": decl_c_path,
        "graded_a": graded_a,
        "graded_b": graded_b,
        "graded_c": graded_c,
        "a_sha": a_sha,
    }


def test_nc14_chained_record_base_result_replaced_marks_every_cell_stale_reference(tmp_path: Path) -> None:
    ctx = _setup_chained_chain(tmp_path, base_stale_at_grade=False)
    store = ctx["store"]
    # Replace results/chain-a-v1.json with a new result (different sha256)
    new_a_obj = json.loads(ctx["graded_a"].result_path.read_text(encoding="utf-8"))
    new_a_obj["grade_inputs"]["as_of"] = "2026-12-09T00:00:00+00:00"
    (ParityStore(store).root / "results" / "chain-a-v1.json").write_text(
        json.dumps(new_a_obj, sort_keys=True), encoding="utf-8"
    )

    res_b = assess_record_staleness(
        ctx["graded_b"].result_path,
        decl_path=ctx["decl_b_path"],
        parity_store=store,
        catalog_dir=ctx["cat"],
    )
    assert res_b["freshness"] == "stale"
    assert res_b["stale_count"] == len(res_b["cells"])
    assert res_b["freshness_token"] == f"stale ({len(res_b['cells'])})"
    for cell in res_b["cells"]:
        assert any(ov.startswith("stale(reference") for ov in cell["overlays"])


def test_nc15_nc16_chained_base_stale_propagates_transitively_as_stale_base(tmp_path: Path) -> None:
    # Case 1: base A graded with a stale cell -> B and C read stale (base) while keeping verdicts!
    ctx = _setup_chained_chain(tmp_path / "grade_time", base_stale_at_grade=True)
    _, rep_b = build_parity_report(
        ctx["graded_b"].result_path,
        decl_path=ctx["decl_b_path"],
        parity_store=ctx["store"],
        catalog_dir=ctx["cat"],
    )
    assert "stale (base)" in rep_b["badge"]["t1"]
    assert rep_b["cells"][0]["verdict"] == "pass"

    _, rep_c = build_parity_report(
        ctx["graded_c"].result_path,
        decl_path=ctx["decl_c_path"],
        parity_store=ctx["store"],
        catalog_dir=ctx["cat"],
    )
    assert "stale (base)" in rep_c["badge"]["t1"]
    assert rep_c["cells"][0]["verdict"] == "pass"

    # Case 2: A, B, C graded fresh, then A goes stale via --reference-head -> B and C both read stale (base)!
    ctx2 = _setup_chained_chain(tmp_path / "post_grade", base_stale_at_grade=False)
    res_c = assess_record_staleness(
        ctx2["graded_c"].result_path,
        decl_path=ctx2["decl_c_path"],
        parity_store=ctx2["store"],
        catalog_dir=ctx2["cat"],
        reference_heads={"upstream": _REF_COMMIT_BUMPED},
    )
    assert res_c["freshness"] == "stale"
    assert res_c["base_stale"] is True
    assert res_c["freshness_token"] == "stale (base)"
    assert res_c["cells"][0]["verdict"] == "pass"


# ---------------------------------------------------------------------------
# aminx Closure Cases (README.md:24-49), Overlay Hook, CLI & MCP
# ---------------------------------------------------------------------------


def test_aminx_closure_and_loaded_files_cases(tmp_path: Path) -> None:
    repo = tmp_path / "aminx_repo"
    (repo / "src" / "aminx").mkdir(parents=True)
    (repo / "scripts" / "parity").mkdir(parents=True)
    (repo / "tests" / "port").mkdir(parents=True)
    (repo / "scripts" / "recapture").mkdir(parents=True)

    (repo / "src" / "aminx" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "aminx" / "shared.py").write_text("def core(x):\n    return x\n", encoding="utf-8")
    (repo / "src" / "aminx" / "cli.py").write_text('"""CLI"""\n', encoding="utf-8")
    (repo / "src" / "aminx" / "dyn.py").write_text(
        "import importlib\ndef load(n):\n    return importlib.import_module(n)\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "parity" / "row_a.py").write_text(
        "from aminx.shared import core\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "parity" / "row_dyn.py").write_text(
        "from aminx.dyn import load\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text('[project]\nname = "aminx"\n', encoding="utf-8")

    cl_a = compute_python_closure(repo, entry="scripts/parity/row_a.py", roots=("src", "scripts/parity"))
    assert cl_a.sound is True
    assert "src/aminx/shared.py" in cl_a.files
    assert "src/aminx/cli.py" not in cl_a.files

    # Unrelated cli.py or tests/port/ edit -> NOT stale
    assert not row_is_stale(["src/aminx/cli.py", "tests/port/test_x.py"], cl_a)
    # Shared core edit -> stale
    assert row_is_stale(["src/aminx/shared.py"], cl_a)
    # Global files -> stale
    assert row_is_stale(["pyproject.toml"], cl_a)
    assert row_is_stale(["scripts/recapture/cap.py"], cl_a)
    # Non-.py undeclared file under src/aminx -> stale
    assert row_is_stale(["src/aminx/weights.bin"], cl_a)

    # Dynamic import makes closure unsound -> falls back to global rule -> even cli.py makes it stale
    cl_dyn = compute_python_closure(repo, entry="scripts/parity/row_dyn.py", roots=("src", "scripts/parity"))
    assert cl_dyn.sound is False
    assert row_is_stale(["src/aminx/cli.py"], cl_dyn)

    # Runtime loaded-files validation catches files loaded outside static closure
    outside = loaded_outside_closure(["src/aminx/shared.py", "src/aminx/secret.py"], cl_a)
    assert outside == ["src/aminx/secret.py"]


def test_staleness_overlay_hook_and_cli_and_mcp(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, _decl, _commit = _make_live_record(tmp_path, record_id="cli-stale-v1")

    hook = install_staleness_overlay(reference_heads={"upstream": _REF_COMMIT_BUMPED})
    try:
        graded_hook = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        assert any(ov.startswith("stale(reference") for ov in graded_hook.result["cells"][0]["overlays"])
        assert graded_hook.result["clauses"][0]["axes"]["freshness"]["value"] == "stale"
    finally:
        assert uninstall_staleness_overlay(hook) is True

    # Re-grade cleanly without hook, then run CLI + MCP
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert graded.result["clauses"][0]["axes"]["freshness"]["value"] == "current"

    cli_res = runner.invoke(
        app,
        [
            "parity",
            "stale",
            str(decl_path),
            "--reference-head",
            f"upstream={_REF_COMMIT_BUMPED}",
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    payload = json.loads(cli_res.output)
    assert payload["freshness"] == "stale"
    assert payload["stale_count"] == 1

    mcp_res = parity_stale_tool(
        record=str(decl_path),
        reference_heads=[f"upstream={_REF_COMMIT_BUMPED}"],
        parity_store=str(store),
        catalog_dir=str(cat),
    )
    assert mcp_res["ok"] is True
    assert mcp_res["freshness"] == "stale"
    assert mcp_res["stale_count"] == 1


def test_registry_backend_and_uv_lock_staleness_pins(tmp_path: Path) -> None:
    repo, store, cat, decl_path, _decl, _commit = _make_live_record(tmp_path, record_id="reg-bk-v1")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    pstore = ParityStore(store)
    (pstore.root / "results").mkdir(parents=True, exist_ok=True)
    (pstore.root / "results" / "reg-bk-v1.json").write_bytes(graded.result_path.read_bytes())

    # 1. Lookup by record_id via CLI (no path needed)
    cli_by_id = runner.invoke(
        app,
        ["parity", "stale", "reg-bk-v1", "--parity-store", str(store), "--catalog-dir", str(cat), "--json"],
    )
    assert cli_by_id.exit_code == 0, cli_by_id.output
    assert json.loads(cli_by_id.output)["freshness"] == "current"

    # 2. numpy_version change alone is NOT stale; file_sha256 change IS stale
    cur_bk = dict(graded.result["grade_inputs"]["comparison_backend"])
    same_bk = {**cur_bk, "numpy_version": "9.9.9"}
    res_np = assess_record_staleness(
        "reg-bk-v1", parity_store=store, catalog_dir=cat, target_backend=same_bk
    )
    assert res_np["freshness"] == "current"

    diff_bk = {**cur_bk, "file_sha256": "f" * 64}
    res_bk = assess_record_staleness(
        "reg-bk-v1", parity_store=store, catalog_dir=cat, target_backend=diff_bk
    )
    assert res_bk["freshness"] == "stale"
    assert "comparison_backend_changed" in res_bk["reasons"]

    # 3. registry_id change -> stale(registry)
    res_reg = assess_record_staleness(
        "reg-bk-v1", parity_store=store, catalog_dir=cat, target_registry_id="d" * 64
    )
    assert res_reg["freshness"] == "stale"
    assert any(ov.startswith("stale(registry") for ov in res_reg["cells"][0]["overlays"])

    # 4. uv.lock package bump (related vs unrelated)
    (repo / "src" / "pkg" / "model.py").write_text("import numpy as np\ndef forward(x):\n    return x\n", encoding="utf-8")
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "numpy"\nversion = "2.0.0"\n\n[[package]]\nname = "other-pkg"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py", "uv.lock"], repo)
    _git(["commit", "--no-verify", "-m", "add lock"], repo)
    c_lock1 = _git(["rev-parse", "HEAD"], repo)
    cl = compute_python_closure(repo, entry="src/pkg/model.py", roots=("src",), rev=c_lock1)
    assert "numpy" in cl.packages
    assert not row_is_stale(["uv.lock"], cl, uv_changed_packages={"other-pkg"})
    assert row_is_stale(["uv.lock"], cl, uv_changed_packages={"numpy"})


def test_subprocess_code_key_invocation_runs_isolated(tmp_path: Path) -> None:
    target = tmp_path / "rev_checkout"
    (target / "src" / "pkg").mkdir(parents=True)
    (target / "src" / "pkg" / "m.py").write_text("def forward(x):\n    return x\n", encoding="utf-8")
    rows = invoke_code_key_plugins_subprocess(
        target_root=target,
        entry_file="src/pkg/m.py",
        entry_qualname="forward",
    )
    assert rows is not None
    assert isinstance(rows, list)


# ---------------------------------------------------------------------------
# WP45 Adversarial Remediation Regression & Negative-Control Tests
# ---------------------------------------------------------------------------


def _install_ep_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    plugin_code: str,
) -> Path:
    site = tmp_path / f"site_{name}"
    site.mkdir(parents=True, exist_ok=True)
    (site / "ep_ck_plugin.py").write_text(plugin_code, encoding="utf-8")
    dist = site / f"ep_ck_{name}-0.1.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: ep-ck-{name}\nVersion: 0.1\n", encoding="utf-8")
    (dist / "entry_points.txt").write_text("[bathos.code_key]\nep_ck = ep_ck_plugin:provide\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    prev_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", f"{site}{os.pathsep}{prev_pp}" if prev_pp else str(site))
    return site


def test_against_rev_lowered_body_edit_without_plugin_fails_closed_as_stale(tmp_path: Path) -> None:
    """P1 #2 NC: without target_code_keys or plugin, lowered-body edits at --against <rev> must NOT clear AST."""
    repo = tmp_path / "repo_fail_closed"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/helper.py": "def scale():\n    return 1.0\n",
            "src/pkg/model.py": (
                "from pkg.helper import scale\n\n"
                "def forward(x):\n"
                "    return x + scale()\n"
            ),
        },
    )
    store = tmp_path / "store_fail_closed"
    cat = tmp_path / "cat_fail_closed"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("fc-lowered-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "fc-lowered-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="fc-lowered-v1",
        cell_id=cid,
        run_id="run-fc-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override={
            "status": "ok",
            "provider": "xtrax",
            "coverage": "graph_key",
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
            "entry_file": "src/pkg/model.py",
            "entry_qualname": "forward",
        },
    )
    seed_passing_nc(store, cat, "fc-lowered-v1", "score-main")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    # Edit lowered function body in model.py (no plugin installed, no target_code_keys supplied)
    (repo / "src/pkg/model.py").write_text(
        "from pkg.helper import scale\n\n"
        "def forward(x):\n"
        "    return x + 2.0 * scale()\n",
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "edit lowered body"], repo)
    c2 = _git(["rev-parse", "HEAD"], repo)

    res = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c2,
        repo_root=repo,
    )
    assert res["freshness"] == "stale"
    assert res["stale_count"] == 1
    assert any("closure_changed:src/pkg/model.py" in r for r in res["reasons"])

    # Incompatible scope with matching graph_key hex must also fail closed & still check full AST
    res_incomp = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c2,
        repo_root=repo,
        target_code_keys={
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.12.0", "jaxlib": "0.12.0", "backend": "cpu", "device_kind": "cpu"},
        },
    )
    assert res_incomp["freshness"] == "stale"
    assert res_incomp["incomparable"] is True
    assert any("closure_changed:src/pkg/model.py" in r for r in res_incomp["reasons"])


def test_against_rev_materializes_full_closure_and_records_plugin_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2: materialize full closure (helper.py) at against_rev and fail closed when plugin fails."""
    repo = tmp_path / "repo_plugin"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/helper.py": "def factor():\n    return 3\n",
            "src/pkg/model.py": (
                "from pkg.helper import factor\n\n"
                "def forward(x):\n"
                "    return x + factor()\n"
            ),
        },
    )
    store = tmp_path / "store_plugin"
    cat = tmp_path / "cat_plugin"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("fc-plugin-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "fc-plugin-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="fc-plugin-v1",
        cell_id=cid,
        run_id="run-fc-plugin-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override={
            "status": "ok",
            "provider": "ep_ck",
            "coverage": "graph_key",
            "graph_key": "1" * 64,
            "code_digest": "1" * 64,
            "constants_digest": "2" * 64,
            "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
            "entry_file": "src/pkg/model.py",
            "entry_qualname": "forward",
        },
    )
    seed_passing_nc(store, cat, "fc-plugin-v1", "score-main")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    # 1. Plugin that exercises helper.py from materialized closure at c1 while working tree deletes helper.py
    _install_ep_site(
        tmp_path,
        monkeypatch,
        name="ok",
        plugin_code=(
            "def provide(fn, shapes):\n"
            "    val = fn(0)\n"
            "    assert val == 3, f'expected materialized helper factor=3, got {val}'\n"
            "    return {\n"
            "        'status': 'ok',\n"
            "        'coverage': 'graph_key',\n"
            "        'graph_key': '1' * 64,\n"
            "        'code_digest': '1' * 64,\n"
            "        'constants_digest': '2' * 64,\n"
            "        'scope': {'jax': '0.11.1', 'jaxlib': '0.11.1', 'backend': 'cpu', 'device_kind': 'cpu'},\n"
            "    }\n"
        ),
    )
    # Break working tree so only materialized c1 closure can succeed
    (repo / "src/pkg/helper.py").write_text("def factor():\n    return 999\n", encoding="utf-8")
    res_ok = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c1,
        repo_root=repo,
    )
    assert res_ok["freshness"] == "current", f"unexpected stale with materialized closure: {res_ok}"

    # 2. Failing plugin -> must record explicit plugin failure & fail closed (even at identical rev c1!)
    _install_ep_site(
        tmp_path,
        monkeypatch,
        name="fail",
        plugin_code=(
            "def provide(fn, shapes):\n"
            "    raise RuntimeError('plugin_exploded')\n"
        ),
    )
    res_fail = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        against_rev=c1,
        repo_root=repo,
    )
    assert res_fail["freshness"] == "stale"
    assert "code_key_plugin_failed" in res_fail["reasons"]
    assert any("code_key:plugin" in ov for ov in res_fail["cells"][0]["overlays"])


def test_transitive_chained_record_via_content_addressed_blob_without_results_file(tmp_path: Path) -> None:
    """P1 #4a: A -> B -> C where results/<B>.json is missing (only blob exists) still marks C stale (base)."""
    ctx = _setup_chained_chain(tmp_path, base_stale_at_grade=False)
    pstore = ParityStore(ctx["store"])
    b_res_file = pstore.root / "results" / "chain-b-v1.json"
    assert b_res_file.is_file()
    b_res_file.unlink()
    assert not b_res_file.exists()

    res_c = assess_record_staleness(
        ctx["graded_c"].result_path,
        decl_path=ctx["decl_c_path"],
        parity_store=ctx["store"],
        catalog_dir=ctx["cat"],
        reference_heads={"upstream": _REF_COMMIT_BUMPED},
    )
    assert res_c["freshness"] == "stale"
    assert res_c["base_stale"] is True
    assert res_c["freshness_token"] == "stale (base)"
    assert res_c["cells"][0]["verdict"] == "pass"


def test_evaluate_g22_record_checks_is_complete_and_replaced_chained_base(tmp_path: Path) -> None:
    """P1 #4b: G22 flags is_complete=False and replaced results/<base_id>.json at grade time."""
    ctx = _setup_chained_chain(tmp_path, base_stale_at_grade=False)
    pstore = ParityStore(ctx["store"])

    # 1. Direct unit check of evaluate_g22_record on incomplete pin_set
    inc_cell = {
        "cell_id": "cell-inc",
        "verdict": "pass",
        "overlays": [],
        "pin_set": {"is_complete": False, "incomparable_reasons": []},
    }
    evaluate_g22_record(evaluated_cells=[inc_cell], declaration={}, store=pstore)
    assert any(ov.startswith("stale(pin_set") for ov in inc_cell["overlays"])

    # 2. Replace results/chain-a-v1.json on disk, then re-grade chain-b-v1 -> G22 must flag stale(reference)
    new_a_obj = json.loads(ctx["graded_a"].result_path.read_text(encoding="utf-8"))
    new_a_obj["grade_inputs"]["as_of"] = "2026-12-09T01:00:00+00:00"
    (pstore.root / "results" / "chain-a-v1.json").write_text(
        json.dumps(new_a_obj, sort_keys=True), encoding="utf-8"
    )
    regraded_b = grade_parity_record(
        ctx["decl_b_path"],
        parity_store=ctx["store"],
        catalog_dir=ctx["cat"],
        track_run=False,
    )
    assert any(ov.startswith("stale(reference") for ov in regraded_b.result["cells"][0]["overlays"])
    assert regraded_b.result["clauses"][0]["axes"]["freshness"]["value"] == "stale"


def test_make_staleness_overlay_hook_resolves_runs_for_closure_and_uv_lock(tmp_path: Path) -> None:
    """P1 #4c: make_staleness_overlay_hook must resolve runs_by_id so AST closure & uv.lock checks fire."""
    repo = tmp_path / "repo_ov_hook"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/model.py": "import numpy as np\ndef forward(x):\n    return x + 1\n",
            "uv.lock": (
                'version = 1\n\n[[package]]\nname = "numpy"\nversion = "2.0.0"\n'
            ),
        },
    )
    store = tmp_path / "store_ov_hook"
    cat = tmp_path / "cat_ov_hook"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("ov-hook-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "ov-hook-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)
    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="ov-hook-v1",
        cell_id=cid,
        run_id="run-ov-hook-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override={
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "pkg",
            "entry_file": "src/pkg/model.py",
        },
    )
    seed_passing_nc(store, cat, "ov-hook-v1", "score-main")

    # Commit 2: bump numpy in uv.lock + edit model.py
    (repo / "src/pkg/model.py").write_text("import numpy as np\ndef forward(x):\n    return x + 99\n", encoding="utf-8")
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "numpy"\nversion = "2.1.0"\n',
        encoding="utf-8",
    )
    _git(["add", "src/pkg/model.py", "uv.lock"], repo)
    _git(["commit", "--no-verify", "-m", "bump code and lock"], repo)
    c2 = _git(["rev-parse", "HEAD"], repo)

    hook = make_staleness_overlay_hook(
        against_rev=c2,
        repo_root=repo,
        parity_store=store,
        catalog_dir=cat,
    )
    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        track_run=False,
        overlay_hooks=[hook],
    )
    ovs = graded.result["cells"][0]["overlays"]
    assert any(ov.startswith("stale(code_key:closure") for ov in ovs), f"expected closure overlay, got {ovs}"
    assert any(ov.startswith("stale(code_key:dependency") for ov in ovs), f"expected uv.lock overlay, got {ovs}"
    assert graded.result["clauses"][0]["axes"]["freshness"]["value"] == "stale"

    # Also verify resolution from GradeContext.catalog_dir without explicit catalog_dir argument
    from bathos.parity.grader_core import GradeContext

    ctx_obj = GradeContext(
        record_id="ov-hook-v1",
        store_root=pstore.root,
        ledger_high_water_mark=None,
        ledger_entries=(),
        catalog_dir=cat,
    )
    hook_ctx = make_staleness_overlay_hook(
        against_rev=c2,
        repo_root=repo,
        context=ctx_obj,
    )
    ctx_ovs = hook_ctx(dict(graded.result["cells"][0], overlays=[]), decl)
    assert any(ov.startswith("stale(code_key:closure") for ov in ctx_ovs)
    assert any(ov.startswith("stale(code_key:dependency") for ov in ctx_ovs)


def test_parity_stale_tool_empty_record_returns_error_envelope() -> None:
    """Lower-severity: direct Python call parity_stale_tool(record='') returns structured envelope."""
    res = parity_stale_tool(record="")
    assert res["ok"] is False
    assert "record is required" in res["error"]
    assert res["error_code"]
    assert "resolution_hint" in res


def test_tilde_display_path_in_entry_files_resolves_cleanly_and_flags_real_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#7133: '~/...' display_path entries in pin_set.code_key.entry_files expand ~ cleanly."""
    from bathos.parity.pathdisplay import display_path

    fake_home = tmp_path / "home_user"
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    repo = fake_home / "projects" / "demo_tilde"
    c1 = _init_repo(
        repo,
        files={
            "src/pkg/__init__.py": "",
            "src/pkg/model.py": "def forward(x):\n    return x + 1\n",
        },
    )
    store = tmp_path / "store_tilde"
    cat = tmp_path / "cat_tilde"
    init_catalog(cat)
    raw = without_declared_frameworks(render_test_declaration("wp45-tilde-v1", impl_name="pkg"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace(
        'badge_min_tier = "production_shape"', 'badge_min_tier = "toy"'
    )
    decl_path = repo / "wp45-tilde-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=c1)
    ref_env_sha = complete_reference_env_blob(store)

    model_display = display_path(str(repo / "src" / "pkg" / "model.py"))
    assert model_display.startswith("~/projects/demo_tilde/")

    _write_run_and_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp45-tilde-v1",
        cell_id=cid,
        run_id="run-tilde-1",
        git_hash=c1,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_key_override={
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "pkg",
            "entry_file": model_display,
        },
    )
    seed_passing_nc(store, cat, "wp45-tilde-v1", "score-main")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert model_display in graded.result["cells"][0]["pin_set"]["code_key"]["entry_files"]

    # 1. Existing file referenced via ~/... must NOT falsely report stale
    res_ok = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        repo_root=repo,
    )
    assert res_ok["freshness"] == "current", f"unexpected stale for ~/... path: {res_ok}"
    assert res_ok["stale_count"] == 0

    # 2. Direct compute_python_closure with ~/... also resolves cleanly
    cl_tilde = compute_python_closure(repo, entry=model_display, roots=("src",))
    assert "src/pkg/model.py" in cl_tilde.files
    assert cl_tilde.entry_files == ("src/pkg/model.py",)

    # 3. Genuine missing file under ~/... MUST flag stale
    (repo / "src" / "pkg" / "model.py").unlink()
    res_missing = assess_record_staleness(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        repo_root=repo,
    )
    assert res_missing["freshness"] == "stale"
    assert res_missing["stale_count"] == 1
    assert any("closure_unresolvable" in r for r in res_missing["reasons"])

    # 4. Deleted/archived worktree path under ~/... MUST flag stale both from main repo and sibling worktree
    (repo / "src" / "pkg" / "model.py").write_text("def forward(x):\n    return x + 1\n", encoding="utf-8")
    wt_active = repo / ".claude" / "worktrees" / "active-wt"
    (wt_active / "src" / "pkg").mkdir(parents=True)
    (wt_active / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (wt_active / "src" / "pkg" / "model.py").write_text("def forward(x):\n    return x + 1\n", encoding="utf-8")
    deleted_wt_display = display_path(
        str(repo / ".claude" / "worktrees" / "deleted-wt" / "src" / "pkg" / "model.py")
    )
    res_obj = json.loads(graded.result_path.read_text(encoding="utf-8"))
    res_obj["cells"][0]["pin_set"]["code_key"]["entry_files"] = [deleted_wt_display]
    res_wt_path = tmp_path / "wt_deleted.parity.result.json"
    res_wt_path.write_text(json.dumps(res_obj), encoding="utf-8")

    # From main repo root
    res_wt_main = assess_record_staleness(
        res_wt_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        repo_root=repo,
    )
    assert res_wt_main["freshness"] == "stale"
    assert any("closure_unresolvable" in r for r in res_wt_main["reasons"])

    # From sibling active worktree root (deleted-wt is outside active-wt; must still fail closed as stale!)
    res_wt_sib = assess_record_staleness(
        res_wt_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        repo_root=wt_active,
    )
    assert res_wt_sib["freshness"] == "stale"
    assert any("closure_unresolvable" in r for r in res_wt_sib["reasons"])


def test_to_repo_rel_and_closure_reject_outbound_symlinks_and_nested_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S172 audit P1: block outbound symlinks and nested '..' traversal while allowing internal symlinks."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    outside_file = outside_dir / "outside.py"
    outside_file.write_text("SECRET = 1\n", encoding="utf-8")

    real_repo = tmp_path / "real_repo"
    (real_repo / "src" / "pkg").mkdir(parents=True)
    (real_repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    internal_model = real_repo / "src" / "pkg" / "model.py"
    internal_model.write_text("def forward(x):\n    return x\n", encoding="utf-8")

    # 1. Outbound symlink inside repo pointing outside repo_root
    escape_link = real_repo / "src" / "pkg" / "escape.py"
    escape_link.symlink_to(outside_file)

    assert _to_repo_rel(str(escape_link), real_repo) is None
    assert _to_repo_rel("src/pkg/escape.py", real_repo) is None

    monkeypatch.setenv("HOME", str(tmp_path))
    assert _to_repo_rel("~/real_repo/src/pkg/escape.py", real_repo) is None

    with pytest.raises(FileNotFoundError):
        compute_python_closure(real_repo, entry=str(escape_link), roots=("src",))
    with pytest.raises(FileNotFoundError):
        compute_python_closure(real_repo, entry="src/pkg/escape.py", roots=("src",))

    # 2. Nested '..' traversal out of repo_root (must not read outside_file)
    assert _to_repo_rel("src/pkg/../../../outside/outside.py", real_repo) is None
    with pytest.raises(FileNotFoundError):
        compute_python_closure(real_repo, entry="src/pkg/../../../outside/outside.py", roots=("src",))

    # 3. Valid internal symlink inside repo_root and symlinked repo_root still work
    internal_link = real_repo / "src" / "pkg" / "alias.py"
    internal_link.symlink_to(internal_model)
    assert _to_repo_rel(str(internal_link), real_repo) == "src/pkg/alias.py"
    assert _to_repo_rel("src/pkg/alias.py", real_repo) == "src/pkg/alias.py"
    cl_internal = compute_python_closure(real_repo, entry="src/pkg/alias.py", roots=("src",))
    assert "src/pkg/alias.py" in cl_internal.files

    link_repo = tmp_path / "link_repo"
    link_repo.symlink_to(real_repo)
    assert _to_repo_rel(str(link_repo / "src" / "pkg" / "model.py"), real_repo) == "src/pkg/model.py"
    assert _to_repo_rel(str(real_repo / "src" / "pkg" / "model.py"), link_repo) == "src/pkg/model.py"
    assert _to_repo_rel(str(link_repo / "src" / "pkg" / "escape.py"), link_repo) is None
