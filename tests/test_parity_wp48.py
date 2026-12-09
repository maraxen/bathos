"""Tests for WP48: evidence-tier CI lanes, tier-filtered badges, and staleness (Spec 261123 §3.15.6, §12.2)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml

from bathos.catalog import init_catalog, write_run
from bathos.parity.axes import ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.badge import render_t0, render_t1, validate_badge
from bathos.parity.ci_lanes import (
    FAST_LANE_TIERS,
    FAST_LANE_TRIGGERS,
    HEAVY_LANE_TIERS,
    HEAVY_LANE_TRIGGERS,
    assert_valid_ci_parity_lanes_workflow,
    default_lane_specs,
    lane_for_tier,
    load_ci_parity_lanes_template,
    parse_ci_parity_lanes_workflow,
    render_ci_parity_lanes_workflow,
    tier_allowed_in_lane,
    validate_ci_parity_lanes_workflow,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.pins import (
    assess_record_staleness,
    install_staleness_overlay,
    uninstall_staleness_overlay,
)
from bathos.parity.report import build_parity_report
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore
from bathos.registry.models import AxisBounds, AxisEntry
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import install_declare_seed, render_test_declaration
from tests._parity_registry_seed import seed_verified_registry

_REF_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_RUN_TS = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_AS_OF = "2026-12-01T12:00:00+00:00"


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


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init"], repo)
    _git(["config", "user.email", "t@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    src = repo / "src" / "pkg"
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text("", encoding="utf-8")
    (src / "model.py").write_text("def forward(x):\n    return x + 1\n", encoding="utf-8")
    _git(["add", ".bth.toml", "src/pkg/__init__.py", "src/pkg/model.py"], repo)
    _git(["commit", "--no-verify", "-m", "init"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _store_env_blob(store: ParityStore, *, git_sha: str) -> str:
    blob = {
        "schema": "env_blob/1",
        "hostname": "gate-host",
        "git": {"status": "ok", "commit": git_sha, "dirty": False},
        "groups": {
            "python": {"version": "3.13.1"},
            "accelerators": {"jax": "0.11.1", "jaxlib": "0.11.1", "cuda": "12.4"},
            "env": {
                "status": "captured",
                "values": {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"},
                "redacted": [],
            },
        },
    }
    return store.put_bytes(json.dumps(blob, sort_keys=True).encode("utf-8"))


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_multi_tier_decl(
    *,
    record_id: str,
    registry_id: str,
    badge_min_tier: str,
    include_prod_cell: bool = True,
    include_smoke_cell: bool = False,
    include_toy_cell: bool = True,
) -> str:
    base = without_declared_frameworks(render_test_declaration(record_id, impl_name="pkg"))
    base = base.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}',
    )
    # Replace registry_id and badge_min_tier; drop default [[cell_plan]] and construct explicit tier cells.
    lines = base.splitlines()
    head_lines: list[str] = []
    skip_cell = False
    for line in lines:
        if line.strip() == "[[cell_plan]]":
            skip_cell = True
            continue
        if skip_cell and line.startswith("["):
            skip_cell = False
        if not skip_cell:
            head_lines.append(line)
    text = "\n".join(head_lines)
    # Replace registry_id with the verified registry id we seeded.
    for old_line in text.splitlines():
        if old_line.strip().startswith("registry_id = "):
            text = text.replace(old_line, f'registry_id = "{registry_id}"')
            break
    text = text.replace('badge_min_tier = "production_shape"', f'badge_min_tier = "{badge_min_tier}"')
    text = text.replace('badge_min_tier = "toy"', f'badge_min_tier = "{badge_min_tier}"')

    cells_toml: list[str] = [
        '[[assumption]]',
        'id = "AS-1"',
        'text = "Residue ordering and padding length match between sides"',
        'load_bearing = false',
        'status = "probed"',
        'evidence = "checked"',
        '',
    ]
    if include_smoke_cell:
        cells_toml.extend(
            [
                '[[cell_plan]]',
                'use_id = "score-main"',
                'component_id = "model"',
                'knob_setting = { dtype = "float32" }',
                'axis_value = { padded_length = 32 }',
                'data_tier = "smoke"',
                'pairing = "live"',
                'pooling_rule = "all_runs"',
                'tolerance_id = "f32-owner"',
                'reference_members = { scores = "scores" }',
                '',
            ]
        )
    if include_toy_cell:
        cells_toml.extend(
            [
                '[[cell_plan]]',
                'use_id = "score-main"',
                'component_id = "model"',
                'knob_setting = { dtype = "float32" }',
                'axis_value = { padded_length = 96 }',
                'data_tier = "toy"',
                'pairing = "live"',
                'pooling_rule = "all_runs"',
                'tolerance_id = "f32-owner"',
                'reference_members = { scores = "scores" }',
                '',
            ]
        )
    if include_prod_cell:
        cells_toml.extend(
            [
                '[[cell_plan]]',
                'use_id = "score-main"',
                'component_id = "model"',
                'knob_setting = { dtype = "float32" }',
                'axis_value = { padded_length = 512 }',
                'data_tier = "production_shape"',
                'pairing = "live"',
                'pooling_rule = "all_runs"',
                'tolerance_id = "f32-owner"',
                'reference_members = { scores = "scores" }',
                '',
            ]
        )
    return text + "\n" + "\n".join(cells_toml)


def _find_cell_id(decl: dict[str, Any], tier: str) -> str:
    for c in decl["cell_plan"]:
        if str(c["data_tier"]) == tier:
            return compute_cell_id(
                str(c["component_id"]),
                str(c["use_id"]),
                c["knob_setting"],
                c["axis_value"],
                str(c["data_tier"]),
                str(c["pairing"]),
            )
    raise KeyError(f"no cell for data_tier={tier!r}")


def _seed_cell_evidence(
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
    code_digest: str,
    input_shapes: dict[str, Any] | None = None,
) -> None:
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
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
            timestamp=_RUN_TS,
        ),
        cat,
    )
    rows = [{"module": "pkg", "sha256": "a" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["pkg"])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    calls = matching_both_sides({"scores": arr}, {"scores": arr})
    for c in calls:
        if c.get("side") == "ours":
            c["code_key"] = {
                "status": "ok",
                "provider": "xtrax",
                "coverage": "graph_key",
                "graph_key": code_digest,
                "code_digest": code_digest,
                "constants_digest": "2" * 64,
                "scope": {"jax": "0.11.1", "jaxlib": "0.11.1", "backend": "cpu", "device_kind": "cpu"},
            }
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr},
        input_sha256={"ours": ["1" * 64], "reference": ["1" * 64]},
        input_shapes=input_shapes,
        compared_calls=calls,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=ref_env_sha,
    )


def _setup_wp48_repo(
    tmp_path: Path,
    *,
    record_id: str,
    badge_min_tier: str,
    include_prod_cell: bool = True,
    include_smoke_cell: bool = False,
    include_toy_cell: bool = True,
) -> tuple[Path, Path, Path, Path, dict[str, Any], str, str, str]:
    repo = tmp_path / f"repo_{record_id}"
    commit = _init_repo(repo)
    store = tmp_path / f"store_{record_id}"
    cat = tmp_path / f"cat_{record_id}"
    init_catalog(cat)
    prod_axis = AxisEntry(
        name="padded_length",
        kind="length_bin",
        tier="production_shape",
        values=(96, 512),
        bounds=AxisBounds(shapes={"padded_length": (512, 512)}),
    )
    snap, _ = seed_verified_registry(
        store,
        axes=(prod_axis,),
        drift_timestamp="2026-11-30T00:00:00+00:00",
    )
    raw = _build_multi_tier_decl(
        record_id=record_id,
        registry_id=snap.registry_id,
        badge_min_tier=badge_min_tier,
        include_prod_cell=include_prod_cell,
        include_smoke_cell=include_smoke_cell,
        include_toy_cell=include_toy_cell,
    )
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, record_id, "score-main")
    decl = tomllib.loads(raw)
    pstore = ParityStore(store)
    env_sha = _store_env_blob(pstore, git_sha=commit)
    ref_env_sha = complete_reference_env_blob(store)
    return repo, store, cat, decl_path, decl, commit, env_sha, ref_env_sha


# ---------------------------------------------------------------------------
# Template & Helper Tests
# ---------------------------------------------------------------------------


def test_ci_parity_lanes_template_valid_yaml_and_separates_lanes() -> None:
    raw = load_ci_parity_lanes_template()
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)
    assert parse_ci_parity_lanes_workflow(raw) == parsed
    assert validate_ci_parity_lanes_workflow(parsed) == []
    assert_valid_ci_parity_lanes_workflow(raw)

    triggers = parsed.get("on") if "on" in parsed else parsed.get(True)
    assert isinstance(triggers, dict)
    assert "pull_request" in triggers
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers

    fast_job = parsed["jobs"]["parity-fast"]
    heavy_job = parsed["jobs"]["parity-heavy"]
    assert fast_job["env"]["BTH_PARITY_LANE"] == "fast"
    assert fast_job["env"]["BTH_PARITY_TIERS"] == "smoke,toy"
    assert "production_shape" not in fast_job["env"]["BTH_PARITY_TIERS"]
    assert "pull_request" in str(fast_job["if"])

    assert heavy_job["env"]["BTH_PARITY_LANE"] == "heavy"
    assert heavy_job["env"]["BTH_PARITY_TIERS"] == "production_shape"
    assert "schedule" in str(heavy_job["if"])
    assert "workflow_dispatch" in str(heavy_job["if"])
    assert "pull_request" not in str(heavy_job["if"])


def test_ci_lanes_helper_rejects_tier_leak_and_bad_triggers() -> None:
    specs = default_lane_specs()
    assert specs["fast"].tiers == FAST_LANE_TIERS == ("smoke", "toy")
    assert specs["fast"].triggers == FAST_LANE_TRIGGERS == ("pull_request",)
    assert specs["heavy"].tiers == HEAVY_LANE_TIERS == ("production_shape",)
    assert specs["heavy"].triggers == HEAVY_LANE_TRIGGERS == ("schedule", "workflow_dispatch")

    assert lane_for_tier("smoke") == "fast"
    assert lane_for_tier("toy") == "fast"
    assert lane_for_tier("production_shape") == "heavy"
    assert tier_allowed_in_lane("smoke", "fast")
    assert tier_allowed_in_lane("toy", "fast")
    assert not tier_allowed_in_lane("production_shape", "fast")
    assert tier_allowed_in_lane("production_shape", "heavy")
    assert not tier_allowed_in_lane("toy", "heavy")

    with pytest.raises(ValueError, match="tier"):
        lane_for_tier("invalid_tier")

    # Mutate template so fast lane leaks production_shape -> must fail validation
    leaked = parse_ci_parity_lanes_workflow()
    leaked["jobs"]["parity-fast"]["env"]["BTH_PARITY_TIERS"] = "smoke,toy,production_shape"
    errs_leak = validate_ci_parity_lanes_workflow(leaked)
    assert any("production_shape" in err for err in errs_leak)

    # Mutate template so heavy lane runs on pull_request -> must fail validation
    pr_heavy = parse_ci_parity_lanes_workflow()
    pr_heavy["jobs"]["parity-heavy"]["if"] = "github.event_name == 'pull_request'"
    errs_pr = validate_ci_parity_lanes_workflow(pr_heavy)
    assert any("pull_request" in err for err in errs_pr)

    # Mutate template missing schedule trigger -> must fail validation
    no_sched = parse_ci_parity_lanes_workflow()
    triggers = no_sched.get("on") if "on" in no_sched else no_sched.get(True)
    del triggers["schedule"]
    errs_sched = validate_ci_parity_lanes_workflow(no_sched)
    assert any("schedule" in err for err in errs_sched)


def test_render_ci_parity_lanes_workflow_produces_valid_yaml() -> None:
    rendered = render_ci_parity_lanes_workflow(
        name="Aminx Parity Lanes",
        fast_command="uv run pytest -m parity_fast",
        heavy_command="uv run pytest -m parity_heavy",
        heavy_runner="gate-host",
        schedule_cron="0 6 * * 1",
    )
    parsed = yaml.safe_load(rendered)
    assert parsed["name"] == "Aminx Parity Lanes"
    assert parsed["jobs"]["parity-heavy"]["runs-on"] == "gate-host"
    assert validate_ci_parity_lanes_workflow(parsed) == []


# ---------------------------------------------------------------------------
# WP48 Acceptance & Negative Controls (End-to-End with bathos.parity)
# ---------------------------------------------------------------------------


def test_wp48_acceptance_fast_lane_pass_appears_only_in_toy_never_production_shape(
    tmp_path: Path,
) -> None:
    """Acceptance: a fast-lane pass appears only in toy (or smoke) cells, never production_shape."""
    _repo, store, cat, decl_path, decl, commit, env_sha, ref_env_sha = _setup_wp48_repo(
        tmp_path,
        record_id="wp48-accept-v1",
        badge_min_tier="toy",
        include_smoke_cell=True,
        include_toy_cell=True,
        include_prod_cell=True,
    )
    smoke_cid = _find_cell_id(decl, "smoke")
    toy_cid = _find_cell_id(decl, "toy")
    prod_cid = _find_cell_id(decl, "production_shape")

    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-accept-v1",
        cell_id=smoke_cid,
        run_id="run-smoke-fast",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest="1" * 64,
        input_shapes={"padded_length": 32},
    )
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-accept-v1",
        cell_id=toy_cid,
        run_id="run-toy-fast",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest="1" * 64,
        input_shapes={"padded_length": 96},
    )

    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of=_AS_OF, track_run=False
    )
    by_tier = {c["data_tier"]: c for c in graded.result["cells"]}
    assert by_tier["smoke"]["verdict"] == "pass"
    assert by_tier["toy"]["verdict"] == "pass"
    assert by_tier["production_shape"]["verdict"] == "not_run"

    # Attempting to feed toy-shaped evidence (padded_length=96) into production_shape fails G19.
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-accept-v1",
        cell_id=prod_cid,
        run_id="run-prod-cheat",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest="1" * 64,
        input_shapes={"padded_length": 96},
    )
    graded_cheat = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of=_AS_OF, track_run=False
    )
    cheat_prod = next(c for c in graded_cheat.result["cells"] if c["data_tier"] == "production_shape")
    assert cheat_prod["verdict"] == "fail"
    assert "tier_shortfall" in cheat_prod["flags"]


def test_wp48_nc1_production_shape_without_heavy_run_since_code_key_change_is_stale(
    tmp_path: Path,
) -> None:
    """NC1: production_shape cell with no heavy run since code_key changed reads stale."""
    _repo, store, cat, decl_path, decl, commit, env_sha, ref_env_sha = _setup_wp48_repo(
        tmp_path,
        record_id="wp48-nc1-v1",
        badge_min_tier="production_shape",
        include_toy_cell=True,
        include_prod_cell=True,
    )
    toy_cid = _find_cell_id(decl, "toy")
    prod_cid = _find_cell_id(decl, "production_shape")

    old_code_key = "1" * 64
    new_code_key = "9" * 64

    # Prior heavy run ran on old_code_key; fast-lane toy run ran after PR edit on new_code_key.
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-nc1-v1",
        cell_id=prod_cid,
        run_id="run-prod-old",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest=old_code_key,
        input_shapes={"padded_length": 512},
    )
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-nc1-v1",
        cell_id=toy_cid,
        run_id="run-toy-new",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest=new_code_key,
        input_shapes={"padded_length": 96},
    )

    hook = install_staleness_overlay(
        target_code_keys={
            "graph_key": new_code_key,
            "code_digest": new_code_key,
            "constants_digest": "2" * 64,
        },
    )
    try:
        graded = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, as_of=_AS_OF, track_run=False
        )
        _, rep = build_parity_report(
            graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
        )
    finally:
        uninstall_staleness_overlay(hook)

    by_tier = {c["data_tier"]: c for c in graded.result["cells"]}
    assert by_tier["toy"]["verdict"] == "pass"
    assert not any(str(ov).startswith("stale") for ov in by_tier["toy"]["overlays"])
    assert by_tier["production_shape"]["verdict"] == "pass"
    assert any(str(ov).startswith("stale(code_key:") for ov in by_tier["production_shape"]["overlays"])
    assert graded.result["clauses"][0]["axes"]["freshness"]["value"] == "stale"

    staleness = assess_record_staleness(
        "wp48-nc1-v1",
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        target_code_keys={"graph_key": new_code_key, "code_digest": new_code_key, "constants_digest": "2" * 64},
        _result_obj=graded.result,
        _declaration=decl,
    )
    assert staleness["freshness"] == "stale"
    assert staleness["stale_count"] == 1
    assert staleness["stale_cells"][0]["cell_id"] == prod_cid
    assert "stale (1)" in rep["badge"]["t1"]


def test_wp48_nc2_only_toy_passing_at_badge_min_tier_production_shape_is_no_result(
    tmp_path: Path,
) -> None:
    """NC2: only passing cells are toy at badge_min_tier=production_shape -> NO RESULT (not PASSES)."""
    _repo, store, cat, decl_path, decl, commit, env_sha, ref_env_sha = _setup_wp48_repo(
        tmp_path,
        record_id="wp48-nc2-v1",
        badge_min_tier="production_shape",
        include_toy_cell=True,
        include_prod_cell=True,
    )
    toy_cid = _find_cell_id(decl, "toy")
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-nc2-v1",
        cell_id=toy_cid,
        run_id="run-toy-only",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest="1" * 64,
        input_shapes={"padded_length": 96},
    )

    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of=_AS_OF, track_run=False
    )
    by_tier = {c["data_tier"]: c for c in graded.result["cells"]}
    assert by_tier["toy"]["verdict"] == "pass"
    assert by_tier["production_shape"]["verdict"] == "not_run"

    # Toy cell is excluded from counted set, so production_shape clause has 0 passing and NO RESULT.
    assert len(graded.result["clauses"]) == 1
    assert graded.result["clauses"][0]["axes"]["result"]["value"] == "NO RESULT"
    assert graded.result["clauses"][0]["passing"] == 0

    _, rep = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    t0 = rep["badge"]["t0"]
    t1 = rep["badge"]["t1"]
    assert "PASSES" not in t0
    assert "PASSES" not in t1
    assert "NO RESULT" in t0
    assert "NO RESULT" in t1
    assert "tier production_shape" in t1
    assert validate_badge(t0, t1, rep) == []

    # Also verify pure axes/badge path when ONLY toy cells exist at badge_min_tier=production_shape
    toy_only_clauses, gates, counts = compute_axes_and_clauses(
        declaration=decl,
        cells=[by_tier["toy"]],
        active_g_codes=ACTIVE_G_CODES,
    )
    assert toy_only_clauses == []
    assert counts["passing"] == 0
    assert counts["required"] == 0
    body = {
        "standard_version": "1.0.0",
        "parity_metadata": {"mode": "confirmatory", "badge_min_tier": "production_shape"},
        "tool": {"name": "pkg", "revision": commit},
        "references": [{"id": "ref", "role": "comparator", "kind": "upstream_live", "identity": {"commit": _REF_COMMIT}}],
        "clauses": toy_only_clauses,
        "cells": [by_tier["toy"]],
        "cell_counts": counts,
        "gates": gates,
        "environment": {"evidence_runs": []},
        "evidence_level": "self_reported",
    }
    t1_empty = render_t1(body, "b" * 64)
    t0_empty = render_t0(body, "a" * 64)
    assert "PASSES" not in t0_empty
    assert "PASSES" not in t1_empty
    assert "NO RESULT" in t0_empty
    assert "NO RESULT" in t1_empty
    assert "tier production_shape" in t1_empty


def test_wp48_nc3_badge_min_tier_smoke_shows_tier_smoke(tmp_path: Path) -> None:
    """NC3: badge_min_tier = smoke -> badge shows 'tier smoke'."""
    _repo, store, cat, decl_path, decl, commit, env_sha, ref_env_sha = _setup_wp48_repo(
        tmp_path,
        record_id="wp48-nc3-v1",
        badge_min_tier="smoke",
        include_smoke_cell=True,
        include_toy_cell=False,
        include_prod_cell=False,
    )
    smoke_cid = _find_cell_id(decl, "smoke")
    _seed_cell_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp48-nc3-v1",
        cell_id=smoke_cid,
        run_id="run-smoke-only",
        git_hash=commit,
        env_blob_sha=env_sha,
        ref_env_sha=ref_env_sha,
        code_digest="1" * 64,
        input_shapes={"padded_length": 32},
    )

    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of=_AS_OF, track_run=False
    )
    _, rep = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    t0 = rep["badge"]["t0"]
    t1 = rep["badge"]["t1"]
    assert "tier smoke" in t1.split(" · ")
    assert "PASSES" in t0
    assert "PASSES" in t1
    assert validate_badge(t0, t1, rep) == []
