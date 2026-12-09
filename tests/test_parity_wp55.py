"""End-to-end WP55 tests covering §3.17.3–§3.17.7, G26 activation, and all 25+ Naming Checks without mocks."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.observations import create_observation, update_observation_status
from bathos.parity.amend import amend_parity_record
from bathos.parity.axes import (
    ACTIVE_G_CODES,
    RING3_WAVE3_BATCH1_ACTIVE_G_CODES,
    RING3_WAVE3_BATCH2_ACTIVE_G_CODES,
    RING3_WP55_G_CODES,
    compute_axes_and_clauses,
)
from bathos.parity.badge import (
    format_prior_records_on_pair,
    render_t0,
    render_t1,
    validate_badge,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import register_discrepancies
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import ParityGradeError, grade_parity_record
from bathos.parity.judgement import append_judgement
from bathos.parity.schema import ALL_G_CODES, APPLICABLE_G_CODES, compute_cell_id
from bathos.parity.sealed_dump_writer import sealed_dump_arm, write_sealed_dump
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    without_declared_frameworks,
)
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    render_test_declaration,
    seed_scaffold_judgements,
)
from tests._parity_registry_seed import seed_default_test_registry

_IMPL_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_REF_COMMIT_1 = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
_REF_COMMIT_2 = "7c4e9a1f3b5d7092e4a6c8b0d2f4e6a8b0c2d4e6"
_SPEC_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze ledger clock so G03 and results_start ordering are deterministic."""
    freeze_ledger_clock(monkeypatch)

_JUDGE_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "wp55-judge",
    "model": "claude-model-x",
    "session_id": "sess-wp55-judge",
    "dispatch_id": "dsp_1111222233334444",
    "agent_id": "agt-wp55",
}
_TEST_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "wp55-test-runner",
    "model": "claude-model-x",
    "session_id": "sess-wp55-test",
    "dispatch_id": "dsp_5555666677778888",
    "agent_id": "agt-wp55-test",
}


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path, files: dict[str, str] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "wp55@example.com"], repo)
    _git(["config", "user.name", "WP55 Test"], repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    for rel, content in (files or {}).items():
        fpath = repo / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    _git(["add", "."], repo)
    _git(["commit", "--no-verify", "-q", "-m", "init"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    pc = decl["cell_plan"][idx]
    return compute_cell_id(
        str(pc["component_id"]),
        str(pc["use_id"]),
        pc["knob_setting"],
        pc["axis_value"],
        str(pc["data_tier"]),
        str(pc["pairing"]),
    )


def _store_ref_only_loaded_files(
    store: Path,
    run_id: str,
    *,
    modules: list[dict[str, str]] | None = None,
) -> None:
    rows = modules or [{"module": "upstream_ref.core", "path": "/opt/upstream/core.py", "sha256": "9" * 64}]
    pkgs = sorted({str(r["module"]).split(".")[0] for r in rows})
    status = store_loaded_files(
        run_id=run_id,
        merged={
            "schema": MERGED_SCHEMA,
            "coverage": "exit_hook_only",
            "seed_reads": "not_counted",
            "processes": [{"pid": 1234, "token": "abc", "chain": "absent", "module_count": len(rows)}],
            "unreadable_records": 0,
            "modules": rows,
            "code_keys": file_hash_code_keys(rows, pkgs),
        },
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    assert status == "stored"


def _store_impl_loaded_files(
    store: Path,
    run_id: str,
    *,
    pkg: str = "my_tool",
    file_path: str = "src/my_tool/core.py",
    file_sha: str,
) -> None:
    rows = [{"module": f"{pkg}.core", "path": file_path, "sha256": file_sha}]
    status = store_loaded_files(
        run_id=run_id,
        merged={
            "schema": MERGED_SCHEMA,
            "coverage": "exit_hook_only",
            "seed_reads": "not_counted",
            "processes": [{"pid": 2234, "token": "def", "chain": "absent", "module_count": 1}],
            "unreadable_records": 0,
            "modules": rows,
            "code_keys": file_hash_code_keys(rows, [pkg]),
        },
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    assert status == "stored"


def _write_ev_run(
    *,
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours: np.ndarray,
    ref: np.ndarray,
    timestamp: datetime,
    env_sha: str | None = None,
    ref_commit: str = _REF_COMMIT_1,
    input_ours: str | None = None,
    input_ref: str | None = None,
    metadata: dict[str, Any] | None = None,
    witnesses: dict[str, Any] | None = None,
    per_input: dict[str, Any] | None = None,
    decl_sha_override: str | None = None,
) -> str:
    decl_sha = decl_sha_override or hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=_IMPL_COMMIT,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_sha,
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=timestamp,
            metadata=json.dumps(metadata) if metadata else None,
        ),
        cat,
    )
    io_sha = input_ours or ("1" * 64)
    ir_sha = input_ref or ("1" * 64)
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": [io_sha], "reference": [ir_sha]},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
        witnesses=witnesses if witnesses is not None else {"reference_checkout": {"commit": ref_commit, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
        per_input=per_input,
    )
    return decl_sha


def _append_amend_judgement(
    store: Path,
    jid: str,
    *,
    obs_id: str,
    bears_on: list[str],
    rationale: str = "Verified observation justifies amendment.",
) -> None:
    append_judgement(
        store,
        {
            "id": jid,
            "step": "amend",
            "subject": f"amendment:{jid}",
            "choice": "amend",
            "rationale": rationale,
            "alternatives": [{"option": "reject", "why_set_aside": "verified"}],
            "wrong_if": "later confirmation fails",
            "observed": [obs_id],
            "evidence": [{"observation_id": obs_id, "bears_on": bears_on}],
            "why_original_wrong": "Original threshold/discrepancy missed observed behavior.",
            "actor": _JUDGE_ACTOR,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
        mirror=None,
    )


def _setup_upstream_workspace(
    tmp_path: Path,
    *,
    record_id: str = "wp55-rec-v1",
    atol: str = "1e-6",
    rtol: str = "0.0",
    prior_runs: str = "[]",
    drift_max_age: str = "30",
    floor_multiple: str | None = None,
    extra_toml: str = "",
    impl_files: dict[str, str] | None = None,
) -> dict[str, Any]:
    set_ledger_clock(LEDGER_CLOCK)
    repo = tmp_path / "repo"
    _init_repo(repo, files=impl_files or {"src/my_tool/core.py": "def run(x):\n    return x\n"})
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    env_sha = complete_reference_env_blob(store)

    raw = without_declared_frameworks(render_test_declaration(record_id, impl_name="my-tool"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT_1}" }}',
    )
    raw = (
        raw.replace('data_tier = "production_shape"', 'data_tier = "toy"')
        .replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
        .replace("atol = 1e-4", f"atol = {atol}")
        .replace("rtol = 1e-4", f"rtol = {rtol}")
        .replace("prior_runs = []", f"prior_runs = {prior_runs}")
        .replace("drift_status_max_age_days = 30", f"drift_status_max_age_days = {drift_max_age}")
    )
    if floor_multiple is not None:
        raw = raw.replace('basis = "owner_stated"', f'basis = "owner_stated"\nfloor_multiple = {floor_multiple}')
    if extra_toml:
        raw = raw + "\n" + extra_toml
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    seed_scaffold_judgements(store)
    seed_default_test_registry(store)
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, record_id, "score-main")
    decl = tomllib.loads(raw)
    return {
        "repo": repo,
        "store": store,
        "cat": cat,
        "decl_path": decl_path,
        "decl": decl,
        "env_sha": env_sha,
        "cid": _cell_id(decl),
        "raw": raw,
    }


def _make_ref_observation(
    *,
    cat: Path,
    store: Path,
    repo: Path,
    run_id: str,
    bears_on: str,
    timestamp: datetime,
    modules: list[dict[str, str]] | None = None,
    with_loaded_files: bool = True,
) -> str:
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ref_probe.py",
            argv=["bth", "run", "ref_probe.py"],
            git_hash=_REF_COMMIT_1,
            git_branch="main",
            git_dirty=False,
            epistemic_class="exploratory",
            stage_name="exploration",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=timestamp,
        ),
        cat,
    )
    if with_loaded_files:
        _store_ref_only_loaded_files(store, run_id, modules=modules)
    obs = create_observation(
        run_id=run_id,
        text=f"Reference-only observation for {bears_on}",
        bears_on=bears_on,
        catalog_dir=cat,
        project_root=repo,
    )
    return obs.id


def _wp55_argmax_decision(arr: Any) -> int:
    return int(np.argmax(np.asarray(arr)))


def _build_report_body(result: dict[str, Any], decl: dict[str, Any], *, mode_override: str | None = None) -> dict[str, Any]:
    parity = decl["parity"]
    impl = decl["implementation"]
    body: dict[str, Any] = {
        "schema_version": "parity_report.v1",
        "standard_version": result["standard_version"],
        "record_id": result["record_id"],
        "record_sha256": result["record_sha256"],
        "parity_metadata": {
            "layer_under_test": parity["layer_under_test"],
            "badge_min_tier": parity["badge_min_tier"],
            "instrumentation": parity["instrumentation"],
            "mode": mode_override or parity["mode"],
            "has_owner_stated_tolerance": any(t.get("basis") == "owner_stated" for t in decl.get("tolerance", [])),
            "control": bool(parity.get("control", False)),
        },
        "tool": {
            "name": impl["name"],
            "revision": result["grade_inputs"]["target_revisions"]["implementation"],
            "third_party": bool(impl.get("third_party", False)),
        },
        "references": decl["reference"],
        "cells": result["cells"],
        "cell_counts": result["cell_counts"],
        "clauses": result["clauses"],
        "gates": result["gates"],
        "amendments": result["amendments"],
        "dual_display_result": result["dual_display_result"],
        "prior_records_on_pair": result["prior_records_on_pair"],
        "evidence_level": "self_reported",
    }
    if "reference_set" in decl:
        body["reference_set"] = decl["reference_set"]
    return body


def _render_and_validate_badge(result: dict[str, Any], decl: dict[str, Any]) -> tuple[str, str, list[str]]:
    body = _build_report_body(result, decl)
    h2 = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(body, h1)
    errs = validate_badge(t0, t1, body)
    return t0, t1, errs


# ---------------------------------------------------------------------------
# Gate Activation, Badge PROVISIONAL Drop, Lakens 2024, Prior Records Line
# ---------------------------------------------------------------------------


def test_g26_activation_26_of_26_and_provisional_behavior() -> None:
    assert "G26" in RING3_WP55_G_CODES
    assert (RING3_WAVE3_BATCH1_ACTIVE_G_CODES | {"G26"}) == RING3_WAVE3_BATCH2_ACTIVE_G_CODES
    assert ACTIVE_G_CODES == RING3_WAVE3_BATCH2_ACTIVE_G_CODES
    assert len(ACTIVE_G_CODES) == 26
    assert set(ALL_G_CODES) == set(ACTIVE_G_CODES)
    assert set(APPLICABLE_G_CODES) <= set(ACTIVE_G_CODES)

    from bathos.parity.amendments_g26 import LAKENS_2024_VOCABULARY

    assert "registered_declaration" in str(LAKENS_2024_VOCABULARY)
    assert format_prior_records_on_pair(0) is None
    assert format_prior_records_on_pair(3) == "prior records on this pair (3)"

    # With 26/26 active, pending_count == 0 -> gated, no PROVISIONAL token
    decl = tomllib.loads(render_test_declaration("wp55-act-v1"))
    cells = [
        {"cell_id": "0" * 16, "data_tier": "production_shape", "pairing": "fixture", "declared_kind": "within_tolerance", "verdict": "pass", "overlays": []}
    ]
    cl, gates, counts = compute_axes_and_clauses(
        declaration=decl,
        cells=cells,
        active_g_codes=ACTIVE_G_CODES,
        has_registered_declaration=True,
        knobs_uncovered=0,
        knobs_non_excluded=1,
        knobs_covered=1,
    )
    assert cl[0]["axes"]["assurance"]["value"] == "gated"
    assert cl[0]["axes"]["assurance"]["pending_count"] == 0
    assert cl[0]["axes"]["registration"]["axis_basis_pending"] == []
    body = _build_report_body(
        {
            "standard_version": "1.0.0",
            "record_id": "wp55-act-v1",
            "record_sha256": "a" * 64,
            "grade_inputs": {"target_revisions": {"implementation": _IMPL_COMMIT}},
            "cells": cells,
            "cell_counts": counts,
            "clauses": cl,
            "gates": gates,
            "amendments": [],
            "dual_display_result": None,
            "prior_records_on_pair": 0,
        },
        decl,
    )
    t1 = render_t1(body, "b" * 64)
    t0 = render_t0(body, hashlib.sha256(t1.encode("utf-8")).hexdigest())
    assert "PROVISIONAL" not in t0
    assert "PROVISIONAL" not in t1
    assert "0 not active" in t1
    assert validate_badge(t0, t1, body) == []

    # When pending_count > 0 (e.g. Ring 0 active set), PROVISIONAL (k checks pending) is preserved
    cl_p, gates_p, counts_p = compute_axes_and_clauses(
        declaration=decl,
        cells=cells,
        active_g_codes=frozenset({"G01", "G02", "G04"}),
        has_registered_declaration=True,
        knobs_uncovered=0,
    )
    assert cl_p[0]["axes"]["assurance"]["value"] == "PROVISIONAL"
    k_pend = cl_p[0]["axes"]["assurance"]["pending_count"]
    assert k_pend == 21
    body_p = dict(body, clauses=cl_p, gates=gates_p, cell_counts=counts_p)
    t1_p = render_t1(body_p, "b" * 64)
    t0_p = render_t0(body_p, hashlib.sha256(t1_p.encode("utf-8")).hexdigest())
    assert t0_p.startswith("PROVISIONAL · ")
    assert t1_p.startswith(f"PROVISIONAL ({k_pend} checks pending) · ")


# ---------------------------------------------------------------------------
# NC1, NC2, NC3: Route V (decomposition_floor & reference_repro_floor)
# ---------------------------------------------------------------------------


def test_nc1_nc2_nc3_widened_tolerance_route_v_decomposition_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    ws = _setup_upstream_workspace(tmp_path, record_id="wp55-nc123-v1", atol="1e-6", rtol="0.0")
    store, cat, decl_path, env_sha, cid = ws["store"], ws["cat"], ws["decl_path"], ws["env_sha"], ws["cid"]

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp55-nc123-v1",
        cell_id=cid,
        run_id="r-reg",
        ours=np.array([1.0001], dtype=np.float32),
        ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts,
        env_sha=env_sha,
    )
    g0 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g0.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"
    assert g0.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"

    # Reference-only observation supporting tolerance amendment
    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=ws["repo"], run_id="r-ref-obs", bears_on="tolerance:f32-owner", timestamp=t0_ts + timedelta(seconds=10)
    )
    _append_amend_judgement(
        store,
        "jdg_1111000000000001",
        obs_id=obs_id,
        bears_on=["tolerance:f32-owner"],
        rationale="Widen tolerance based on float32 decomposition.",
    )

    # NC1: widened owner_stated tolerance with no recomputed floor -> stays in M, amended, as registered: FAILS
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("atol = 1e-6", "atol = 1e-2"),
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(
        decl_path,
        judgement_id="jdg_1111000000000001",
        parity_store=store,
        catalog_dir=cat,
    )
    t1_ts = LEDGER_CLOCK + timedelta(minutes=5)
    _write_ev_run(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp55-nc123-v1",
        cell_id=cid,
        run_id="r-wide",
        ours=np.array([1.0001], dtype=np.float32),
        ref=np.array([1.0], dtype=np.float32),
        timestamp=t1_ts,
        env_sha=env_sha,
    )
    g1 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g1.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
    assert g1.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert g1.result["dual_display_result"]["basis"] == "registered"
    assert g1.result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"] == "FAILS"
    t0_1, t1_1, errs_1 = _render_and_validate_badge(g1.result, tomllib.loads(decl_path.read_text(encoding="utf-8")))
    assert errs_1 == []
    assert "amended · as registered: FAILS" in t0_1
    assert "amendments after results (1)" in t1_1

    # Build a real sealed_dump.v1 with quantized_to_lower_arm where floor_atol >= 2.5e-5 -> 4 * floor_atol >= 1e-4
    x32 = np.array([1.0], dtype=np.float32)
    x64 = x32.astype(np.float64)
    ref_f32 = np.array([1.0001], dtype=np.float32)
    ref_f64 = np.array([1.0], dtype=np.float64)
    floor_script = tmp_path / "floor_producer.py"
    floor_script.write_text("# sealed dump producer\n", encoding="utf-8")
    with sealed_dump_arm("f32", frameworks=["none"]) as arm_f32:
        pass
    with sealed_dump_arm("f64", frameworks=["none"]) as arm_f64:
        pass
    dump_res = write_sealed_dump(
        store=ParityStore(store),
        upstream_repo="https://github.com/bathos-tests/ref",
        upstream_commit=_REF_COMMIT_1,
        producer_script=floor_script,
        producer_run_id="r-floor-basis",
        input_quantization="quantized_to_lower_arm",
        cases={
            "case_01": {
                "f32_x": x32,
                "f64_x": x64,
                "f32_scores": ref_f32,
                "f64_scores": ref_f64,
            }
        },
        arm_runtimes={"f32": arm_f32, "f64": arm_f64},
        input_pairs=[{"case": "case_01", "lower_key": "f32_x", "higher_key": "f64_x"}],
    )
    basis_ts = LEDGER_CLOCK + timedelta(minutes=6)
    write_run(
        Run(
            id="r-floor-basis",
            project_slug="demo",
            command="bth run floor.py",
            argv=["bth", "run", "floor.py"],
            git_hash=_REF_COMMIT_1,
            git_branch="main",
            git_dirty=False,
            epistemic_class="exploratory",
            stage_name="exploration",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=basis_ts,
        ),
        cat,
    )
    _store_ref_only_loaded_files(store, "r-floor-basis")

    # NC2: Re-derived by decomposition_floor at standard/registered floor_multiple=4.0 -> clears!
    tol_replacement = (
        'id = "f32-owner"\n'
        'dtype = "float32"\n'
        'applies_to = ["model"]\n'
        "atol = 2e-4\n"
        "rtol = 2e-4\n"
        'basis = "decomposition_floor"\n'
        "floor_multiple = 4.0\n"
        f'basis_evidence = {{ run_id = "r-floor-basis", data_tier = "toy", shapes = {{ scores = [1] }}, dtypes = {{ scores = "float32" }}, dump_sha256 = "{dump_res.dump_sha256}" }}\n'
    )
    old_tol_block = (
        'id = "f32-owner"\n'
        'dtype = "float32"\n'
        'applies_to = ["model"]\n'
        "atol = 1e-2\n"
        "rtol = 0.0\n"
        'basis = "owner_stated"\n'
        f'judgement_id = "{SCAFFOLD_TOLERANCE_JUDGEMENT}"\n'
    )
    txt = decl_path.read_text(encoding="utf-8")
    assert old_tol_block in txt
    decl_path.write_text(txt.replace(old_tol_block, tol_replacement), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=6, seconds=30))
    amend_parity_record(
        decl_path,
        judgement_id="jdg_1111000000000001",
        parity_store=store,
        catalog_dir=cat,
    )
    t2_ts = LEDGER_CLOCK + timedelta(minutes=7)
    _write_ev_run(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp55-nc123-v1",
        cell_id=cid,
        run_id="r-v3-floor",
        ours=np.array([1.0001], dtype=np.float32),
        ref=np.array([1.0], dtype=np.float32),
        timestamp=t2_ts,
        env_sha=env_sha,
    )
    g2 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g2.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
    assert g2.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert g2.result["dual_display_result"]["basis"] == "registered"
    t0_2, t1_2, errs_2 = _render_and_validate_badge(g2.result, tomllib.loads(decl_path.read_text(encoding="utf-8")))
    assert errs_2 == []
    assert "as registered: FAILS" in t0_2
    assert "amended ·" not in t0_2
    assert "amended, re-derived from reference (1)" in t1_2

    # NC3: Raised floor_multiple = 8.0 -> NEVER clears!
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("floor_multiple = 4.0", "floor_multiple = 8.0"),
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=7, seconds=30))
    amend_parity_record(
        decl_path,
        judgement_id="jdg_1111000000000001",
        parity_store=store,
        catalog_dir=cat,
    )
    _write_ev_run(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id="wp55-nc123-v1",
        cell_id=cid,
        run_id="r-v4-raised-fm",
        ours=np.array([1.0001], dtype=np.float32),
        ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=8),
        env_sha=env_sha,
    )
    g3 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g3.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert any(a["status"] == "uncleared" for a in g3.result["amendments"])


def test_route_v_reference_repro_floor_for_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, files={"src/my_tool/dec.py": "def decide(x):\n    return int(x['scores'][0] > 0.5)\n"})
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    env_sha = complete_reference_env_blob(store)
    set_ledger_clock(LEDGER_CLOCK)
    seed_scaffold_judgements(store)
    seed_default_test_registry(store)

    # Create a corpus of 10 inputs
    from bathos.parity.corpus import store_corpus_list

    inps = [f"{i:064x}" for i in range(1, 11)]
    c_sha = store_corpus_list(ParityStore(store), inps)

    decl_text = (
        '[parity]\n'
        'schema_version = "1.0.0"\n'
        'record_id = "wp55-repro-v1"\n'
        'prong = "reimplementation"\n'
        'layer_under_test = "model"\n'
        'instrumentation = "instrumented"\n'
        'mode = "confirmatory"\n'
        'strictness = "inconclusive_blocks"\n'
        'prior_runs = []\n'
        'badge_min_tier = "toy"\n\n'
        '[implementation]\n'
        'name = "my-tool"\n'
        'repo = "https://github.com/bathos-tests/my-tool"\n'
        'licence = "MIT"\n'
        'loads_trained_parameters = false\n\n'
        '[[reference]]\n'
        'id = "upstream-ref"\n'
        'role = "comparator"\n'
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT_1}" }}\n'
        'licence = "MIT"\n\n'
        '[registry]\n'
        f'registry_id = "{TEST_REGISTRY_ID}"\n'
        'drift_status_max_age_days = 30\n\n'
        '[[use]]\n'
        'id = "beh-main"\n'
        'purpose = "Behavioural parity"\n'
        'output_type = "scores"\n'
        'quantity = "decision"\n'
        'parity_kind = "behavioural"\n'
        'threshold = 1.0\n'
        'min_n = 10\n'
        'interval = "clopper_pearson"\n'
        'multiplicity = "none"\n'
        'decision_function = "tests.test_parity_wp55:_wp55_argmax_decision"\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        '[use.metric]\n'
        'id = "beh_agree"\n'
        'impl = "bathos.parity.metrics:compare_behavioural"\n'
        '[use.negative_control]\n'
        'kind = "mutant"\n'
        'impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27"\n'
        'expect = "fail"\n'
        '[use.precedent]\n'
        'followed = []\n'
        'departure_reason = "first"\n\n'
        '[[cell_plan]]\n'
        'component_id = "model"\n'
        'use_id = "beh-main"\n'
        'knob_setting = {}\n'
        'axis_value = "corpus_1"\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "per_input"\n'
        f'corpus_sha256 = "{c_sha}"\n\n'
        '[environment]\n'
        'pool_critical = ["x64_enabled", "xla_flags", "device_kind", "platform", "git_sha", "torch_deterministic_algorithms", "torch_tf32", "torch_default_dtype", "python_version", "jax_version"]\n'
        'frameworks = { ours = ["none"], reference = ["none"] }\n'
    )
    decl_path = repo / "wp55-repro-v1.parity.bth.toml"
    decl_path.write_text(decl_text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, "wp55-repro-v1", "beh-main")
    cid = _cell_id(tomllib.loads(decl_text))

    # Registered run: 8/10 inputs agree (threshold = 1.0 fails)
    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    arr_0 = np.array([1.0, 0.0], dtype=np.float32)
    arr_1 = np.array([0.0, 1.0], dtype=np.float32)

    def _beh_pi_and_calls(agree_n: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pi_d: dict[str, Any] = {}
        calls_l: list[dict[str, Any]] = []
        for idx, inp in enumerate(inps):
            ref_a = arr_0 if idx < agree_n else arr_1
            pi_d[inp] = {
                "ours": {"accepted": True, "arrays": {"scores": arr_0}},
                "reference": {"accepted": True, "arrays": {"scores": ref_a}},
            }
            for rec_c in matching_both_sides({"scores": arr_0}, {"scores": ref_a}):
                rc = dict(rec_c)
                rc["input_sha256"] = inp
                calls_l.append(rc)
        return pi_d, calls_l

    pi_8, calls_8 = _beh_pi_and_calls(8)
    write_run(
        Run(
            id="r-reg-beh",
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=_IMPL_COMMIT,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            declaration_blob_sha256=hashlib.sha256(decl_path.read_bytes()).hexdigest(),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_sha,
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=t0_ts,
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id="wp55-repro-v1",
        cell_id=cid,
        run_id="r-reg-beh",
        per_input=pi_8,
        corpus_sha256=c_sha,
        input_sha256={"ours": list(inps), "reference": list(inps)},
        compared_calls=calls_8,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT_1, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    g0 = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, evidence_run_ids=["r-reg-beh"], track_run=False
    )
    assert g0.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"

    # Two independent reference-only runs on registered inputs agreeing on 8/10 = 0.80
    t_ref = LEDGER_CLOCK + timedelta(minutes=3)
    for r_id, agree_n in (("ref-repro-a", 10), ("ref-repro-b", 8)):
        pi_ref, calls_ref = _beh_pi_and_calls(agree_n)
        write_run(
            Run(
                id=r_id,
                project_slug="demo",
                command="bth run ref.py",
                argv=["bth", "run", "ref.py"],
                git_hash=_REF_COMMIT_1,
                git_branch="main",
                git_dirty=False,
                epistemic_class="exploratory",
                stage_name="exploration",
                env_completeness="complete",
                exit_code=0,
                status="completed",
                outcome="pass",
                timestamp=t_ref,
            ),
            cat,
        )
        _store_ref_only_loaded_files(store, r_id)
        write_cell_evidence(
            store=store,
            record_id="wp55-repro-v1",
            cell_id=cid,
            run_id=r_id,
            per_input=pi_ref,
            corpus_sha256=c_sha,
            input_sha256={"ours": list(inps), "reference": list(inps)},
            compared_calls=calls_ref,
        )

    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=repo, run_id="r-obs-repro", bears_on="use:beh-main", timestamp=t0_ts + timedelta(seconds=5)
    )
    _append_amend_judgement(store, "jdg_1111000000000002", obs_id=obs_id, bears_on=["use:beh-main"])

    updated = (
        decl_text.replace("threshold = 1.0", "threshold = 0.80")
        .replace(
            'departure_reason = "first"\n',
            'departure_reason = "first"\n\n[use.reference_repro_floor]\nrun_ids = ["ref-repro-a", "ref-repro-b"]\n',
        )
    )
    decl_path.write_text(updated, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=4))
    amend_parity_record(decl_path, judgement_id="jdg_1111000000000002", parity_store=store, catalog_dir=cat)
    write_run(
        Run(
            id="r-v2-beh",
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=_IMPL_COMMIT,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            declaration_blob_sha256=hashlib.sha256(decl_path.read_bytes()).hexdigest(),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_sha,
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=LEDGER_CLOCK + timedelta(minutes=5),
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id="wp55-repro-v1",
        cell_id=cid,
        run_id="r-v2-beh",
        per_input=pi_8,
        corpus_sha256=c_sha,
        input_sha256={"ours": list(inps), "reference": list(inps)},
        compared_calls=calls_8,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT_1, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    g_ok = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, evidence_run_ids=["r-v2-beh"], track_run=False
    )
    assert g_ok.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert any(a["status"] == "cleared" and a["route"] == "V" for a in g_ok.result["amendments"])

    # Looser than repro rate (0.50 < 0.80) -> stays in M!
    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace("threshold = 0.80", "threshold = 0.50"), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=5, seconds=30))
    amend_parity_record(decl_path, judgement_id="jdg_1111000000000002", parity_store=store, catalog_dir=cat)
    write_run(
        Run(
            id="r-v3-beh",
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=_IMPL_COMMIT,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            declaration_blob_sha256=hashlib.sha256(decl_path.read_bytes()).hexdigest(),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            env_blob_sha256=env_sha,
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=LEDGER_CLOCK + timedelta(minutes=6),
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id="wp55-repro-v1",
        cell_id=cid,
        run_id="r-v3-beh",
        per_input=pi_8,
        corpus_sha256=c_sha,
        input_sha256={"ours": list(inps), "reference": list(inps)},
        compared_calls=calls_8,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT_1, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    g_loose = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, evidence_run_ids=["r-v3-beh"], track_run=False
    )
    assert g_loose.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert any(a["status"] == "uncleared" for a in g_loose.result["amendments"])


# ---------------------------------------------------------------------------
# NC4, NC5, NC6, NC7: Never Clears / Tightening / Partly Tightened
# ---------------------------------------------------------------------------


def test_nc4_waiver_added_after_results_never_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    ws = _setup_upstream_workspace(tmp_path, record_id="wp55-nc4-v1")
    store, cat, decl_path, env_sha, cid = ws["store"], ws["cat"], ws["decl_path"], ws["env_sha"], ws["cid"]

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc4-v1", cell_id=cid,
        run_id="r-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts, env_sha=env_sha,
    )
    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=ws["repo"], run_id="r-obs", bears_on="waiver", timestamp=t0_ts + timedelta(seconds=5)
    )
    _append_amend_judgement(store, "jdg_2222000000000001", obs_id=obs_id, bears_on=["waiver"])

    waiver_block = (
        "\n[[waiver]]\n"
        f'cell_selector = "{cid}"\n'
        'reason_code = "out_of_scope"\n'
        'reason_text = "Added after results"\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
    )
    decl_path.write_text(decl_path.read_text(encoding="utf-8") + waiver_block, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(decl_path, judgement_id="jdg_2222000000000001", parity_store=store, catalog_dir=cat)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc4-v1", cell_id=cid,
        run_id="r-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env_sha,
    )
    g = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert g.result["dual_display_result"]["basis"] == "registered"
    assert any(a["kind"] == "waiver" and a["status"] == "uncleared" and a["route"] is None for a in g.result["amendments"])


def test_nc5_nc6_nc7_cell_deleted_badge_min_tier_lowered_tightening_and_partly_tightened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    extra_cell = (
        "\n[[cell_plan]]\n"
        'component_id = "model"\n'
        'use_id = "score-main"\n'
        "knob_setting = {}\n"
        'axis_value = "case_extra"\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        'tolerance_id = "f32-owner"\n'
    )
    ws = _setup_upstream_workspace(tmp_path, record_id="wp55-nc567-v1", atol="1e-2", extra_toml=extra_cell)
    store, cat, decl_path, env_sha = ws["store"], ws["cat"], ws["decl_path"], ws["env_sha"]
    decl_v1 = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid0 = _cell_id(decl_v1, 0)
    cid1 = _cell_id(decl_v1, 1)

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=cid0,
        run_id="r-c0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts, env_sha=env_sha,
    )
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=cid1,
        run_id="r-c1", ours=np.array([1.0], dtype=np.float32), ref=np.array([2.0], dtype=np.float32),
        timestamp=t0_ts + timedelta(seconds=1), env_sha=env_sha,
    )

    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=ws["repo"], run_id="r-obs-567", bears_on="record", timestamp=t0_ts + timedelta(seconds=5)
    )
    _append_amend_judgement(store, "jdg_3333000000000001", obs_id=obs_id, bears_on=["record", "tolerance:f32-owner"])

    # NC6: Stricter tolerance (1e-2 -> 1e-4) + added cell -> NOT judged, prospective!
    added_cell = (
        "\n[[cell_plan]]\n"
        'component_id = "model"\n'
        'use_id = "score-main"\n'
        "knob_setting = {}\n"
        'axis_value = "case_added"\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        'tolerance_id = "f32-owner"\n'
    )
    v2_text = ws["raw"].replace("atol = 1e-2", "atol = 1e-4") + added_cell
    decl_path.write_text(v2_text, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(decl_path, judgement_id="jdg_3333000000000001", parity_store=store, catalog_dir=cat)
    decl_v2 = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid2 = _cell_id(decl_v2, 2)
    t_v2 = LEDGER_CLOCK + timedelta(minutes=3)
    for c_i, r_i in ((cid0, "r-v2-0"), (cid1, "r-v2-1"), (cid2, "r-v2-2")):
        _write_ev_run(
            store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=c_i,
            run_id=r_i, ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=t_v2, env_sha=env_sha,
        )
    g_tight = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_tight.result["amendments"] == []
    assert g_tight.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"

    # NC7: Loosened (1e-4 -> 1.0) and then partly tightened (1.0 -> 0.5, still > 1e-2) -> stays in M!
    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1.0"), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=4))
    amend_parity_record(decl_path, judgement_id="jdg_3333000000000001", parity_store=store, catalog_dir=cat)
    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace("atol = 1.0", "atol = 0.5"), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=4, seconds=30))
    amend_parity_record(decl_path, judgement_id="jdg_3333000000000001", parity_store=store, catalog_dir=cat)
    t_v4 = LEDGER_CLOCK + timedelta(minutes=5)
    for c_i, r_i in ((cid0, "r-v4-0"), (cid1, "r-v4-1"), (cid2, "r-v4-2")):
        _write_ev_run(
            store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=c_i,
            run_id=r_i, ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=t_v4, env_sha=env_sha,
        )
    g_part = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_part.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert any(a["kind"] == "tolerance" and a["status"] == "uncleared" for a in g_part.result["amendments"])

    # Also test NC7b: tightened all the way back to <= registered (1e-5) without Route V -> STILL stays in M!
    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace("atol = 0.5", "atol = 1e-5"), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=5, seconds=30))
    amend_parity_record(decl_path, judgement_id="jdg_3333000000000001", parity_store=store, catalog_dir=cat)
    t_v5 = LEDGER_CLOCK + timedelta(minutes=6)
    for c_i, r_i in ((cid0, "r-v5-0"), (cid1, "r-v5-1"), (cid2, "r-v5-2")):
        _write_ev_run(
            store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=c_i,
            run_id=r_i, ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=t_v5, env_sha=env_sha,
        )
    g_sticky = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_sticky.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert any(a["kind"] == "tolerance" and a["status"] == "uncleared" for a in g_sticky.result["amendments"])

    # NC5: Deleting failing cell cid1 and lowering badge_min_tier ("toy" -> "smoke") -> never clears!
    no_c1 = decl_path.read_text(encoding="utf-8").replace(extra_cell.strip(), "").replace('badge_min_tier = "toy"', 'badge_min_tier = "smoke"')
    decl_path.write_text(no_c1, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=6, seconds=30))
    amend_parity_record(decl_path, judgement_id="jdg_3333000000000001", parity_store=store, catalog_dir=cat)
    t_v6 = LEDGER_CLOCK + timedelta(minutes=7)
    for c_i, r_i in ((cid0, "r-v6-0"), (cid2, "r-v6-2")):
        _write_ev_run(
            store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc567-v1", cell_id=c_i,
            run_id=r_i, ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=t_v6, env_sha=env_sha,
        )
    g_del = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_del.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    kinds = {a["kind"] for a in g_del.result["amendments"] if a["status"] == "uncleared"}
    assert "cell_removed" in kinds
    assert "badge_min_tier" in kinds


# ---------------------------------------------------------------------------
# Acceptance & NC8, NC9, NC10, NC10b, NC11, NC26: Route P
# ---------------------------------------------------------------------------


def _setup_route_p_fixture(
    tmp_path: Path,
    *,
    anchor_holdout: bool = True,
) -> dict[str, Any]:
    set_ledger_clock(LEDGER_CLOCK)
    repo = tmp_path / "repo"
    _init_repo(repo, files={"src/my_tool/core.py": "def run(x):\n    return x\n"})
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    env_sha = complete_reference_env_blob(store)
    seed_scaffold_judgements(store)
    seed_default_test_registry(store)

    append_judgement(
        store,
        {
            "id": "jdg_4444000000000001",
            "step": "select_authoritative_source",
            "subject": "record:wp55-rp-v1/source:upstream-ref",
            "choice": "upstream-ref",
            "rationale": "Upstream live is authoritative.",
            "alternatives": [{"option": "paper-spec", "why_set_aside": "code is primary"}],
            "wrong_if": "upstream breaks",
            "actor": _JUDGE_ACTOR,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
        mirror=None,
    )
    append_judgement(
        store,
        {
            "id": "jdg_4444000000000002",
            "step": "resolve_discrepancy",
            "subject": "discrepancy:D-LATE",
            "choice": "neither",
            "rationale": "Policy difference confirmed.",
            "alternatives": [{"option": "follow_ref", "why_set_aside": "breaks convention"}],
            "wrong_if": "spec changes",
            "actor": _JUDGE_ACTOR,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
        mirror=None,
    )

    h_pool = ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    holdout_toml = (
        "\n[holdout]\n"
        f"pool = {json.dumps(h_pool)}\n"
        'permutation = "perm_v1"\n'
        "floor = 2\n"
        if anchor_holdout
        else ""
    )
    extra = (
        "\n[[reference]]\n"
        'id = "paper-spec"\n'
        'role = "specification"\n'
        'kind = "paper"\n'
        f'identity = {{ sha256 = "{_SPEC_SHA}" }}\n'
        'licence = "CC-BY-4.0"\n'
        "\n[reference_set]\n"
        'authoritative = "upstream-ref"\n'
        'authority_judgement = "jdg_4444000000000001"\n'
        "\n[[cell_plan]]\n"
        'component_id = "model"\n'
        'use_id = "score-main"\n'
        "knob_setting = {}\n"
        'axis_value = 2\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        'tolerance_id = "f32-owner"\n'
        + holdout_toml
    )
    raw = without_declared_frameworks(render_test_declaration("wp55-rp-v1", impl_name="my-tool"))
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\nidentity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT_1}" }}',
    )
    raw = (
        raw.replace('data_tier = "production_shape"', 'data_tier = "toy"')
        .replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
        .replace('id = "sealed"', 'id = "upstream-ref"')
        + extra
    )
    decl_path = repo / "wp55-rp-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, "wp55-rp-v1", "score-main")
    decl = tomllib.loads(raw)
    cid0 = _cell_id(decl, 0)
    cid1 = _cell_id(decl, 1)

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-rp-v1", cell_id=cid0,
        run_id="r-early-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts, env_sha=env_sha, input_ours="1" * 64, input_ref="1" * 64,
    )
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-rp-v1", cell_id=cid1,
        run_id="r-early-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t0_ts + timedelta(seconds=1), env_sha=env_sha, input_ours="3" * 64, input_ref="3" * 64,
    )

    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    disc_path = decl_path.with_name("wp55-rp-v1.discrepancies.bth.toml")
    disc_path.write_text(
        '[[discrepancy]]\n'
        'id = "D-LATE"\n'
        'topic = "late policy difference"\n'
        'kind = "policy_difference"\n'
        'we_follow = "neither"\n'
        'reason = "Late discrepancy caught after initial results."\n'
        'reproduction_run_id = "r-repro"\n'
        'our_test_run_id = "r-our-test"\n'
        f'normal_cell_ids = ["{cid0}"]\n'
        'judgement_id = "jdg_4444000000000002"\n'
        '[discrepancy.format_citation]\n'
        'source = "paper-spec"\n'
        'version = "1.0"\n'
        'section = "Section 4.1"\n'
        f'sha256 = "{_SPEC_SHA}"\n'
        '[discrepancy.effect]\n'
        'measured = true\n',
        encoding="utf-8",
    )
    reg = register_discrepancies(disc_path, record_id="wp55-rp-v1", parity_store=store, decl_path=decl_path)
    created_id = reg.created_by_id["D-LATE"]
    write_run(
        Run(id="r-repro", project_slug="demo", command="bth run repro.py", argv=[], git_hash=_REF_COMMIT_1, git_branch="main", git_dirty=False, epistemic_class="exploratory", stage_name="exploration", env_completeness="complete", status="completed", outcome="pass", exit_code=0, timestamp=t0_ts + timedelta(seconds=2)),
        cat,
    )
    write_run(
        Run(id="r-our-test", project_slug="demo", command="bth run our.py", argv=[], git_hash=_IMPL_COMMIT, git_branch="main", git_dirty=False, epistemic_class="exploratory", stage_name="exploration", env_completeness="complete", status="completed", outcome="pass", exit_code=0, timestamp=t0_ts + timedelta(seconds=2), metadata=json.dumps({"actor": _TEST_ACTOR})),
        cat,
    )
    # Link D-LATE to cid1
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("axis_value = 2\n", 'axis_value = 2\ndiscrepancy_id = "D-LATE"\n', 1),
        encoding="utf-8",
    )
    return {
        "repo": repo,
        "store": store,
        "cat": cat,
        "decl_path": decl_path,
        "env_sha": env_sha,
        "cid0": cid0,
        "cid1": cid1,
        "created_id": created_id,
        "h_pool": h_pool,
        "t0_ts": t0_ts,
    }


def test_acceptance_and_nc26_route_p_clearing_and_refuted_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _setup_route_p_fixture(tmp_path, anchor_holdout=True)
    store, cat, decl_path, env_sha = fx["store"], fx["cat"], fx["decl_path"], fx["env_sha"]
    cid0, cid1, created_id, h_pool, t0_ts = fx["cid0"], fx["cid1"], fx["created_id"], fx["h_pool"], fx["t0_ts"]

    # Create reference-only observation & amend
    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=fx["repo"], run_id="r-ref-obs-p", bears_on="D-LATE", timestamp=t0_ts + timedelta(seconds=10)
    )
    _append_amend_judgement(store, "jdg_4444000000000003", obs_id=obs_id, bears_on=["D-LATE", created_id])
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(decl_path, judgement_id="jdg_4444000000000003", parity_store=store, catalog_dir=cat)

    # Before confirmation runs: reads FAILS beside its registered result (NC10: held-out listed, not run!)
    t_v2 = LEDGER_CLOCK + timedelta(minutes=4)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-rp-v1", cell_id=cid0,
        run_id="r-v2-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_v2, env_sha=env_sha, input_ours="1" * 64, input_ref="1" * 64,
    )
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-rp-v1", cell_id=cid1,
        run_id="r-v2-1-unconf", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2 + timedelta(seconds=1), env_sha=env_sha, input_ours="3" * 64, input_ref="3" * 64,
    )
    g_before = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_before.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"
    assert g_before.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert g_before.result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"] == "FAILS"
    c1_before = next(c for c in g_before.result["cells"] if c["cell_id"] == cid1)
    assert "deviation_declared_after_results" in c1_before["flags"]

    # Run confirmation on held-out pool slice (2 inputs from pool) alongside union
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-rp-v1", cell_id=cid1,
        run_id="r-v2-1-conf", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2 + timedelta(seconds=2), env_sha=env_sha,
        input_ours=h_pool[0], input_ref=h_pool[0],
        metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": h_pool[:2]},
    )

    # NC11: Grading on held-out confirmation runs ONLY -> refused (union required)!
    with pytest.raises(ParityGradeError, match="union"):
        grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            evidence_run_ids=["r-v2-1-conf"],
            track_run=False,
        )

    # Full union grade clears Route P!
    g_cleared = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    c1_cleared = next(c for c in g_cleared.result["cells"] if c["cell_id"] == cid1)
    assert c1_cleared["verdict"] == "declared_deviation"
    assert g_cleared.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert "PASSES EXCEPT DECLARED DEVIATIONS (1)" in g_cleared.result["clauses"][0]["axes"]["result"]["value"]
    t0_c, t1_c, errs_c = _render_and_validate_badge(g_cleared.result, tomllib.loads(decl_path.read_text(encoding="utf-8")))
    assert errs_c == []
    assert "amended, confirmed on held-out inputs (1)" in t1_c
    assert "as registered: FAILS" in t0_c

    # NC26: Observation later marked refuted -> clearing withdrawn!
    update_observation_status(
        obs_id,
        "refuted",
        reason="Follow-up refuted the discrepancy observation.",
        catalog_dir=cat,
    )
    g_refuted = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    c1_ref = next(c for c in g_refuted.result["cells"] if c["cell_id"] == cid1)
    assert c1_ref["verdict"] == "fail"
    assert "deviation_declared_after_results" in c1_ref["flags"]
    assert g_refuted.result["clauses"][0]["axes"]["registration"]["value"] == "amended"


def test_nc8_nc9_nc10b_route_p_rejects_locator_only_site_packages_copy_and_unanchored_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)

    # NC8: Run-less locator-only observation -> does not clear
    fx8 = _setup_route_p_fixture(tmp_path / "nc8", anchor_holdout=True)
    obs_loc = create_observation(
        ref="doi:10.1234/example",
        locator="Table 2, p. 5",
        claim="Reference mentions different convention.",
        bears_on="D-LATE",
        catalog_dir=fx8["cat"],
        project_root=fx8["repo"],
    )
    _append_amend_judgement(fx8["store"], "jdg_4444000000000008", obs_id=obs_loc.id, bears_on=["D-LATE", fx8["created_id"]])
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(fx8["decl_path"], judgement_id="jdg_4444000000000008", parity_store=fx8["store"], catalog_dir=fx8["cat"])
    t_v2 = LEDGER_CLOCK + timedelta(minutes=4)
    _write_ev_run(
        store=fx8["store"], cat=fx8["cat"], decl_path=fx8["decl_path"], record_id="wp55-rp-v1", cell_id=fx8["cid0"],
        run_id="r-v2-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_v2, env_sha=fx8["env_sha"],
    )
    _write_ev_run(
        store=fx8["store"], cat=fx8["cat"], decl_path=fx8["decl_path"], record_id="wp55-rp-v1", cell_id=fx8["cid1"],
        run_id="r-v2-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2 + timedelta(seconds=1), env_sha=fx8["env_sha"],
        input_ours=fx8["h_pool"][0], input_ref=fx8["h_pool"][0],
        metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": fx8["h_pool"][:2]},
    )
    g8 = grade_parity_record(fx8["decl_path"], parity_store=fx8["store"], catalog_dir=fx8["cat"], track_run=False)
    assert next(c for c in g8.result["cells"] if c["cell_id"] == fx8["cid1"])["verdict"] == "fail"

    # NC9: Reference-only run loaded a copy of our module from site-packages (content hash matches!) -> not evidence
    fx9 = _setup_route_p_fixture(tmp_path / "nc9", anchor_holdout=True)
    impl_file = fx9["repo"] / "src" / "my_tool" / "core.py"
    impl_sha = hashlib.sha256(impl_file.read_bytes()).hexdigest()
    obs_sp = _make_ref_observation(
        cat=fx9["cat"],
        store=fx9["store"],
        repo=fx9["repo"],
        run_id="r-ref-sp",
        bears_on="D-LATE",
        timestamp=fx9["t0_ts"] + timedelta(seconds=10),
        modules=[
            {"module": "upstream_ref.core", "path": "/opt/upstream/core.py", "sha256": "9" * 64},
            {"module": "copied_pkg.core", "path": "/usr/lib/python3.13/site-packages/copied_pkg/core.py", "sha256": impl_sha},
        ],
    )
    _append_amend_judgement(fx9["store"], "jdg_4444000000000009", obs_id=obs_sp, bears_on=["D-LATE", fx9["created_id"]])
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(fx9["decl_path"], judgement_id="jdg_4444000000000009", parity_store=fx9["store"], catalog_dir=fx9["cat"])
    t_v2_9 = LEDGER_CLOCK + timedelta(minutes=4)
    _write_ev_run(
        store=fx9["store"], cat=fx9["cat"], decl_path=fx9["decl_path"], record_id="wp55-rp-v1", cell_id=fx9["cid0"],
        run_id="r-v2-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_v2_9, env_sha=fx9["env_sha"],
    )
    _write_ev_run(
        store=fx9["store"], cat=fx9["cat"], decl_path=fx9["decl_path"], record_id="wp55-rp-v1", cell_id=fx9["cid1"],
        run_id="r-v2-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2_9 + timedelta(seconds=1), env_sha=fx9["env_sha"],
        input_ours=fx9["h_pool"][0], input_ref=fx9["h_pool"][0],
        metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": fx9["h_pool"][:2]},
    )
    g9 = grade_parity_record(fx9["decl_path"], parity_store=fx9["store"], catalog_dir=fx9["cat"], track_run=False)
    assert next(c for c in g9.result["cells"] if c["cell_id"] == fx9["cid1"])["verdict"] == "fail"

    # NC10b: Pool added after results (not anchored in time) -> does not clear
    fx10b = _setup_route_p_fixture(tmp_path / "nc10b", anchor_holdout=False)
    obs_10b = _make_ref_observation(
        cat=fx10b["cat"], store=fx10b["store"], repo=fx10b["repo"], run_id="r-ref-10b", bears_on="D-LATE", timestamp=fx10b["t0_ts"] + timedelta(seconds=10)
    )
    _append_amend_judgement(fx10b["store"], "jdg_4444000000000010", obs_id=obs_10b, bears_on=["D-LATE", fx10b["created_id"]])
    late_holdout = f'\n[holdout]\npool = {json.dumps(fx10b["h_pool"])}\npermutation = "perm_v1"\nfloor = 2\n'
    fx10b["decl_path"].write_text(fx10b["decl_path"].read_text(encoding="utf-8") + late_holdout, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(fx10b["decl_path"], judgement_id="jdg_4444000000000010", parity_store=fx10b["store"], catalog_dir=fx10b["cat"])
    t_v2_10 = LEDGER_CLOCK + timedelta(minutes=4)
    _write_ev_run(
        store=fx10b["store"], cat=fx10b["cat"], decl_path=fx10b["decl_path"], record_id="wp55-rp-v1", cell_id=fx10b["cid0"],
        run_id="r-v2-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_v2_10, env_sha=fx10b["env_sha"],
    )
    _write_ev_run(
        store=fx10b["store"], cat=fx10b["cat"], decl_path=fx10b["decl_path"], record_id="wp55-rp-v1", cell_id=fx10b["cid1"],
        run_id="r-v2-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2_10 + timedelta(seconds=1), env_sha=fx10b["env_sha"],
        input_ours=fx10b["h_pool"][0], input_ref=fx10b["h_pool"][0],
        metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": fx10b["h_pool"][:2]},
    )
    g10b = grade_parity_record(fx10b["decl_path"], parity_store=fx10b["store"], catalog_dir=fx10b["cat"], track_run=False)
    assert next(c for c in g10b.result["cells"] if c["cell_id"] == fx10b["cid1"])["verdict"] == "fail"

    # Run-with-no-loaded-files: observation run lacking loaded_files -> does NOT clear Route P
    fx_nolf = _setup_route_p_fixture(tmp_path / "nolf", anchor_holdout=True)
    obs_nolf = _make_ref_observation(
        cat=fx_nolf["cat"],
        store=fx_nolf["store"],
        repo=fx_nolf["repo"],
        run_id="r-ref-nolf",
        bears_on="D-LATE",
        timestamp=fx_nolf["t0_ts"] + timedelta(seconds=10),
        with_loaded_files=False,
    )
    _append_amend_judgement(
        fx_nolf["store"], "jdg_4444000000000011", obs_id=obs_nolf, bears_on=["D-LATE", fx_nolf["created_id"]]
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(
        fx_nolf["decl_path"], judgement_id="jdg_4444000000000011", parity_store=fx_nolf["store"], catalog_dir=fx_nolf["cat"]
    )
    t_v2_nolf = LEDGER_CLOCK + timedelta(minutes=4)
    _write_ev_run(
        store=fx_nolf["store"], cat=fx_nolf["cat"], decl_path=fx_nolf["decl_path"], record_id="wp55-rp-v1", cell_id=fx_nolf["cid0"],
        run_id="r-v2-0", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_v2_nolf, env_sha=fx_nolf["env_sha"],
    )
    _write_ev_run(
        store=fx_nolf["store"], cat=fx_nolf["cat"], decl_path=fx_nolf["decl_path"], record_id="wp55-rp-v1", cell_id=fx_nolf["cid1"],
        run_id="r-v2-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([9.0], dtype=np.float32),
        timestamp=t_v2_nolf + timedelta(seconds=1), env_sha=fx_nolf["env_sha"],
        input_ours=fx_nolf["h_pool"][0], input_ref=fx_nolf["h_pool"][0],
        metadata={"confirmation_of": "D-LATE", "heldout_inputs_count": 2, "heldout_inputs": fx_nolf["h_pool"][:2]},
    )
    g_nolf = grade_parity_record(fx_nolf["decl_path"], parity_store=fx_nolf["store"], catalog_dir=fx_nolf["cat"], track_run=False)
    assert next(c for c in g_nolf.result["cells"] if c["cell_id"] == fx_nolf["cid1"])["verdict"] == "fail"
    assert g_nolf.result["clauses"][0]["axes"]["registration"]["value"] == "amended"


# ---------------------------------------------------------------------------
# NC12 - NC19: Route R (Scope, Ownership, G03, Unchanged Criteria, First-Decl)
# ---------------------------------------------------------------------------


def test_nc12_upstream_live_commit_bump_and_nc16c_g03_and_nc17_first_decl_owner_tol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    # NC12 + NC16c: upstream_live commit bump re-run under unchanged criteria -> Route R clears
    ws = _setup_upstream_workspace(tmp_path / "nc12", record_id="wp55-nc12-v1", atol="1e-4")
    store, cat, decl_path, env_sha, cid = ws["store"], ws["cat"], ws["decl_path"], ws["env_sha"], ws["cid"]

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc12-v1", cell_id=cid,
        run_id="r-old", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts, env_sha=env_sha, ref_commit=_REF_COMMIT_1,
    )
    obs_id = _make_ref_observation(
        cat=cat, store=store, repo=ws["repo"], run_id="r-obs-r", bears_on="reference:sealed", timestamp=t0_ts + timedelta(seconds=5)
    )
    _append_amend_judgement(store, "jdg_5555000000000001", obs_id=obs_id, bears_on=["reference:sealed"])

    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace(_REF_COMMIT_1, _REF_COMMIT_2), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(decl_path, judgement_id="jdg_5555000000000001", parity_store=store, catalog_dir=cat)

    # NC16c: Run started BEFORE amendment (or citing old version) -> not G03 evidence -> does NOT clear R!
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc12-v1", cell_id=cid,
        run_id="r-too-early", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts + timedelta(seconds=2), env_sha=env_sha, ref_commit=_REF_COMMIT_2,
    )
    g_no = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_no.result["clauses"][0]["axes"]["registration"]["value"] == "amended"

    # Confirmation run citing new version, started after amendment -> Route R clears!
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc12-v1", cell_id=cid,
        run_id="r-new-v2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env_sha, ref_commit=_REF_COMMIT_2,
    )
    g_ok = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_ok.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
    assert g_ok.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert g_ok.result["dual_display_result"]["basis"] == "registered"
    assert g_ok.result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"] == "PASSES"
    t0_ok, t1_ok, errs_ok = _render_and_validate_badge(g_ok.result, tomllib.loads(decl_path.read_text(encoding="utf-8")))
    assert errs_ok == []
    assert "amended, re-run under unchanged criteria (1)" in t1_ok
    assert "as registered: PASSES" in t0_ok

    # NC17: Pin bump on a record whose first declaration had an owner-stated tolerance -> pin clears, tolerance stays in M!
    ws17 = _setup_upstream_workspace(tmp_path / "nc17", record_id="wp55-nc17-v1", atol="1e-4", prior_runs='["run_prev"]')
    store17, cat17, dp17, env17, cid17 = ws17["store"], ws17["cat"], ws17["decl_path"], ws17["env_sha"], ws17["cid"]
    t17 = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store17, cat=cat17, decl_path=dp17, record_id="wp55-nc17-v1", cell_id=cid17,
        run_id="r-17-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t17, env_sha=env17, ref_commit=_REF_COMMIT_1,
    )
    obs17 = _make_ref_observation(
        cat=cat17, store=store17, repo=ws17["repo"], run_id="r-obs-17", bears_on="reference:sealed", timestamp=t17 + timedelta(seconds=5)
    )
    _append_amend_judgement(store17, "jdg_5555000000000017", obs_id=obs17, bears_on=["reference:sealed"])
    dp17.write_text(dp17.read_text(encoding="utf-8").replace(_REF_COMMIT_1, _REF_COMMIT_2), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(dp17, judgement_id="jdg_5555000000000017", parity_store=store17, catalog_dir=cat17)
    _write_ev_run(
        store=store17, cat=cat17, decl_path=dp17, record_id="wp55-nc17-v1", cell_id=cid17,
        run_id="r-17-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env17, ref_commit=_REF_COMMIT_2,
    )
    g17 = grade_parity_record(dp17, parity_store=store17, catalog_dir=cat17, track_run=False)
    assert g17.result["clauses"][0]["axes"]["registration"]["value"] == "retrospective"
    assert any(a["route"] == "R" and a["status"] == "cleared" for a in g17.result["amendments"])
    assert any(a["kind"] == "tolerance" and a["status"] == "uncleared" for a in g17.result["amendments"])
    t0_17, t1_17, errs_17 = _render_and_validate_badge(g17.result, tomllib.loads(dp17.read_text(encoding="utf-8")))
    assert errs_17 == []
    assert "amended, re-run under unchanged criteria (1)" in t1_17
    assert "amendments after results (" in t1_17
    assert "as first declared:" in t0_17

    # NC13: upstream_live release-form bump (package + version + artifact_sha256) -> Route R clears!
    rel_dir = tmp_path / "nc13-release"
    repo_rel = rel_dir / "repo"
    _init_repo(repo_rel)
    st_rel = rel_dir / "store"
    cat_rel = rel_dir / "cat"
    init_catalog(cat_rel)
    env_rel = complete_reference_env_blob(st_rel)
    seed_scaffold_judgements(st_rel)
    seed_default_test_registry(st_rel)
    raw_rel = without_declared_frameworks(render_test_declaration("wp55-nc13-v1", impl_name="my-tool"))
    art_1 = hashlib.sha256(b"upstream-pkg-1.0.0-wheel").hexdigest()
    art_2 = hashlib.sha256(b"upstream-pkg-1.1.0-wheel").hexdigest()
    raw_rel = (
        raw_rel.replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
            'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            f'identity = {{ package = "refpkg", version = "1.0.0", artifact_sha256 = "{art_1}" }}',
        )
        .replace('data_tier = "production_shape"', 'data_tier = "toy"')
        .replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
    )
    dp_rel = repo_rel / "wp55-nc13-v1.parity.bth.toml"
    dp_rel.write_text(raw_rel, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK)
    declare_parity_record(dp_rel, parity_store=st_rel)
    seed_passing_nc(st_rel, cat_rel, "wp55-nc13-v1", "score-main")
    cid_rel = _cell_id(tomllib.loads(raw_rel))
    w_rel_1 = {"reference_wheel": {"package": "refpkg", "version": "1.0.0", "sha256": art_1, "status": "ok"}}
    w_rel_2 = {"reference_wheel": {"package": "refpkg", "version": "1.1.0", "sha256": art_2, "status": "ok"}}
    t_rel = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=st_rel, cat=cat_rel, decl_path=dp_rel, record_id="wp55-nc13-v1", cell_id=cid_rel,
        run_id="r-rel-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t_rel, env_sha=env_rel, witnesses=w_rel_1,
    )
    obs_rel = _make_ref_observation(cat=cat_rel, store=st_rel, repo=repo_rel, run_id="r-obs-rel", bears_on="reference:sealed", timestamp=t_rel + timedelta(seconds=5))
    _append_amend_judgement(st_rel, "jdg_5555000000000013", obs_id=obs_rel, bears_on=["reference:sealed"])
    dp_rel.write_text(
        dp_rel.read_text(encoding="utf-8")
        .replace('package = "refpkg", version = "1.0.0"', 'package = "refpkg", version = "1.1.0"')
        .replace(art_1, art_2),
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(dp_rel, judgement_id="jdg_5555000000000013", parity_store=st_rel, catalog_dir=cat_rel)
    _write_ev_run(
        store=st_rel, cat=cat_rel, decl_path=dp_rel, record_id="wp55-nc13-v1", cell_id=cid_rel,
        run_id="r-rel-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env_rel, witnesses=w_rel_2,
    )
    g_rel = grade_parity_record(dp_rel, parity_store=st_rel, catalog_dir=cat_rel, track_run=False)
    assert g_rel.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert any(a["route"] == "R" and a["status"] == "cleared" for a in g_rel.result["amendments"])


def test_nc14_nc15_nc16_route_r_scope_sealed_dump_ref_impl_ownership_and_own_prior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)

    # NC14: sealed_dump re-rolled at the SAME upstream_commit -> NOT Route R, never clears!
    repo14 = tmp_path / "r14" / "repo"
    _init_repo(repo14)
    st14 = tmp_path / "r14" / "store"
    cat14 = tmp_path / "r14" / "cat"
    init_catalog(cat14)
    env14 = complete_reference_env_blob(st14)
    seed_scaffold_judgements(st14)
    seed_default_test_registry(st14)
    dp14 = repo14 / "nc14.parity.bth.toml"
    raw14 = without_declared_frameworks(render_test_declaration("wp55-nc14-v1"))
    raw14 = raw14.replace('data_tier = "production_shape"', 'data_tier = "toy"').replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')

    def _write_dump_sha(tag: str, val: float) -> str:
        pscript = tmp_path / "r14" / f"prod_{tag}.py"
        pscript.parent.mkdir(parents=True, exist_ok=True)
        pscript.write_text(f"# prod {tag}\n", encoding="utf-8")
        with sealed_dump_arm("f32", frameworks=["none"]) as arm_f32:
            pass
        res = write_sealed_dump(
            store=ParityStore(st14),
            upstream_repo="https://github.com/bathos-tests/ref",
            upstream_commit=_REF_COMMIT_1,
            producer_script=pscript,
            producer_run_id="run_prod_71c2",
            input_quantization="single_arm",
            arrays={"scores": np.array([val], dtype=np.float32)},
            runtime=arm_f32,
        )
        return res.dump_sha256

    dsha1 = _write_dump_sha("1", 1.0)
    dsha2 = _write_dump_sha("2", 1.00001)
    assert dsha1 != dsha2

    from tests._parity_judgements import TEST_DUMP_SHA256

    raw14 = raw14.replace(TEST_DUMP_SHA256, dsha1).replace("4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", _REF_COMMIT_1)
    dp14.write_text(raw14, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK)
    declare_parity_record(dp14, parity_store=st14)
    seed_passing_nc(st14, cat14, "wp55-nc14-v1", "score-main")
    cid14 = _cell_id(tomllib.loads(raw14))

    t14 = LEDGER_CLOCK + timedelta(minutes=1)
    write_run(
        Run(id="r14-1", project_slug="demo", command="bth run", argv=[], git_hash=_IMPL_COMMIT, git_branch="main", git_dirty=False, declaration_blob_sha256=hashlib.sha256(dp14.read_bytes()).hexdigest(), epistemic_class="confirmatory", stage_name="validation", env_completeness="complete", env_blob_sha256=env14, status="completed", outcome="pass", exit_code=0, timestamp=t14),
        cat14,
    )
    write_cell_evidence(store=st14, record_id="wp55-nc14-v1", cell_id=cid14, run_id="r14-1", ours_arrays={"scores": np.array([1.0], dtype=np.float32)}, reference_dump_sha256=dsha1, reference_dump_keys={"scores": "scores"}, input_sha256={"ours": ["1" * 64], "reference": ["1" * 64]}, compared_calls=matching_both_sides({"scores": np.array([1.0], dtype=np.float32)}), ref_env_blob_sha256=env14)
    obs14 = _make_ref_observation(cat=cat14, store=st14, repo=repo14, run_id="r14-obs", bears_on="reference:sealed", timestamp=t14 + timedelta(seconds=5))
    _append_amend_judgement(st14, "jdg_6666000000000001", obs_id=obs14, bears_on=["reference:sealed"])
    dp14.write_text(dp14.read_text(encoding="utf-8").replace(dsha1, dsha2), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(dp14, judgement_id="jdg_6666000000000001", parity_store=st14, catalog_dir=cat14)
    write_run(
        Run(id="r14-2", project_slug="demo", command="bth run", argv=[], git_hash=_IMPL_COMMIT, git_branch="main", git_dirty=False, declaration_blob_sha256=hashlib.sha256(dp14.read_bytes()).hexdigest(), epistemic_class="confirmatory", stage_name="validation", env_completeness="complete", env_blob_sha256=env14, status="completed", outcome="pass", exit_code=0, timestamp=LEDGER_CLOCK + timedelta(minutes=5)),
        cat14,
    )
    write_cell_evidence(store=st14, record_id="wp55-nc14-v1", cell_id=cid14, run_id="r14-2", ours_arrays={"scores": np.array([1.0], dtype=np.float32)}, reference_dump_sha256=dsha2, reference_dump_keys={"scores": "scores"}, input_sha256={"ours": ["1" * 64], "reference": ["1" * 64]}, compared_calls=matching_both_sides({"scores": np.array([1.0], dtype=np.float32)}), ref_env_blob_sha256=env14)
    g14 = grade_parity_record(dp14, parity_store=st14, catalog_dir=cat14, track_run=False)
    assert g14.result["clauses"][0]["axes"]["registration"]["value"] == "amended"

    # NC15: reference_implementation in repo we DO NOT own -> Route R clears!
    # NC16: reference_implementation in repo we DO own (same repo or in_house=true) -> NEVER clears!
    # NC16b: own_prior_version commit bump -> NEVER clears!
    for label, ref_block, expect_clear in (
        (
            "nc15-other",
            f'kind = "reference_implementation"\nidentity = {{ repo = "https://github.com/third-party/ref-impl", commit = "{_REF_COMMIT_1}", entrypoint = "ref:fn" }}',
            True,
        ),
        (
            "nc16-owned",
            f'kind = "reference_implementation"\nin_house = true\nidentity = {{ repo = "https://github.com/bathos-tests/my-tool", commit = "{_REF_COMMIT_1}", entrypoint = "ref:fn" }}',
            False,
        ),
        (
            "nc16b-own-prior",
            f'kind = "own_prior_version"\nidentity = {{ repo = "https://github.com/bathos-tests/my-tool", commit = "{_REF_COMMIT_1}" }}',
            False,
        ),
    ):
        r_dir = tmp_path / label
        repo_x = r_dir / "repo"
        _init_repo(repo_x)
        st_x = r_dir / "store"
        cat_x = r_dir / "cat"
        init_catalog(cat_x)
        env_x = complete_reference_env_blob(st_x)
        seed_scaffold_judgements(st_x)
        seed_default_test_registry(st_x)
        raw_x = without_declared_frameworks(render_test_declaration(f"wp55-{label}-v1"))
        raw_x = raw_x.replace(
            'kind = "sealed_dump"\n'
            f'identity = {{ dump_sha256 = "{TEST_DUMP_SHA256}", '
            'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            ref_block,
        ).replace('data_tier = "production_shape"', 'data_tier = "toy"').replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
        dp_x = repo_x / f"{label}.parity.bth.toml"
        dp_x.write_text(raw_x, encoding="utf-8")
        set_ledger_clock(LEDGER_CLOCK)
        declare_parity_record(dp_x, parity_store=st_x)
        seed_passing_nc(st_x, cat_x, f"wp55-{label}-v1", "score-main")
        cid_x = _cell_id(tomllib.loads(raw_x))
        tx = LEDGER_CLOCK + timedelta(minutes=1)
        w1 = {"reference_checkout": {"commit": _REF_COMMIT_1, "dirty": False, "status": "ok"}}
        w2 = {"reference_checkout": {"commit": _REF_COMMIT_2, "dirty": False, "status": "ok"}}
        if "reference_implementation" in ref_block:
            g24_ok = {
                "dispatch_count": 1,
                "delegated_to_reference": False,
                "reference_calls_during_ours": 0,
                "passed": True,
                "code_keys_differ": True,
            }
            w1["g24_dispatch"] = g24_ok
            w2["g24_dispatch"] = g24_ok
        _write_ev_run(
            store=st_x, cat=cat_x, decl_path=dp_x, record_id=f"wp55-{label}-v1", cell_id=cid_x,
            run_id="rx-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=tx, env_sha=env_x, ref_commit=_REF_COMMIT_1, witnesses=w1,
        )
        obs_x = _make_ref_observation(cat=cat_x, store=st_x, repo=repo_x, run_id="rx-obs", bears_on="reference:sealed", timestamp=tx + timedelta(seconds=5))
        _append_amend_judgement(st_x, "jdg_7777000000000001", obs_id=obs_x, bears_on=["reference:sealed"])
        dp_x.write_text(dp_x.read_text(encoding="utf-8").replace(_REF_COMMIT_1, _REF_COMMIT_2), encoding="utf-8")
        set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
        amend_parity_record(dp_x, judgement_id="jdg_7777000000000001", parity_store=st_x, catalog_dir=cat_x)
        _write_ev_run(
            store=st_x, cat=cat_x, decl_path=dp_x, record_id=f"wp55-{label}-v1", cell_id=cid_x,
            run_id="rx-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
            timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env_x, ref_commit=_REF_COMMIT_2, witnesses=w2,
        )
        gx = grade_parity_record(dp_x, parity_store=st_x, catalog_dir=cat_x, track_run=False)
        expected_reg = "prospective" if expect_clear else "amended"
        assert gx.result["clauses"][0]["axes"]["registration"]["value"] == expected_reg, label


# ---------------------------------------------------------------------------
# NC20 - NC25: First-decl standards, non-criteria, exploratory, badge validation
# ---------------------------------------------------------------------------


def test_nc20_nc21_nc22_nc23_first_decl_standards_and_strictness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)

    # NC20: No registered declaration + drift_status_max_age_days = 365 in first decl -> judged, registration stays retrospective!
    ws20 = _setup_upstream_workspace(
        tmp_path / "nc20", record_id="wp55-nc20-v1", prior_runs='["prior_1"]', drift_max_age="365"
    )
    dp20 = ws20["decl_path"]
    _write_ev_run(
        store=ws20["store"], cat=ws20["cat"], decl_path=dp20, record_id="wp55-nc20-v1", cell_id=ws20["cid"],
        run_id="r-20", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=1), env_sha=ws20["env_sha"],
    )
    g20 = grade_parity_record(dp20, parity_store=ws20["store"], catalog_dir=ws20["cat"], track_run=False)
    assert g20.result["clauses"][0]["axes"]["registration"]["value"] == "retrospective"
    assert any(a["kind"] == "drift_status_max_age_days" and a["status"] == "uncleared" for a in g20.result["amendments"])

    # NC21: drift_status_max_age_days = 365 set AFTER first declaration -> amended, as first declared: shown!
    ws21 = _setup_upstream_workspace(tmp_path / "nc21", record_id="wp55-nc21-v1", prior_runs='["prior_1"]')
    dp21 = ws21["decl_path"]
    t21 = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=ws21["store"], cat=ws21["cat"], decl_path=dp21, record_id="wp55-nc21-v1", cell_id=ws21["cid"],
        run_id="r-21-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t21, env_sha=ws21["env_sha"],
    )
    obs21 = _make_ref_observation(cat=ws21["cat"], store=ws21["store"], repo=ws21["repo"], run_id="r-obs-21", bears_on="registry.drift_status_max_age_days", timestamp=t21 + timedelta(seconds=5))
    _append_amend_judgement(ws21["store"], "jdg_8888000000000001", obs_id=obs21, bears_on=["registry.drift_status_max_age_days"])
    dp21.write_text(dp21.read_text(encoding="utf-8").replace("drift_status_max_age_days = 30", "drift_status_max_age_days = 365"), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(dp21, judgement_id="jdg_8888000000000001", parity_store=ws21["store"], catalog_dir=ws21["cat"])
    _write_ev_run(
        store=ws21["store"], cat=ws21["cat"], decl_path=dp21, record_id="wp55-nc21-v1", cell_id=ws21["cid"],
        run_id="r-21-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=ws21["env_sha"],
    )
    g21 = grade_parity_record(dp21, parity_store=ws21["store"], catalog_dir=ws21["cat"], track_run=False)
    assert g21.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert g21.result["dual_display_result"]["basis"] == "first_declared"
    t0_21, _, errs_21 = _render_and_validate_badge(g21.result, tomllib.loads(dp21.read_text(encoding="utf-8")))
    assert errs_21 == []
    assert "as first declared:" in t0_21

    # NC22: Project template setting floor_multiple = 10 -> not standard value -> judged!
    ws22 = _setup_upstream_workspace(
        tmp_path / "nc22", record_id="wp55-nc22-v1", prior_runs='["prior_1"]', floor_multiple="10.0"
    )
    dp22 = ws22["decl_path"]
    _write_ev_run(
        store=ws22["store"], cat=ws22["cat"], decl_path=dp22, record_id="wp55-nc22-v1", cell_id=ws22["cid"],
        run_id="r-22", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=1), env_sha=ws22["env_sha"],
    )
    g22 = grade_parity_record(dp22, parity_store=ws22["store"], catalog_dir=ws22["cat"], track_run=False)
    assert any(a["kind"] == "floor_multiple" and a["status"] == "uncleared" for a in g22.result["amendments"])

    # NC23: strictness change -> NOT judged!
    ws23 = _setup_upstream_workspace(tmp_path / "nc23", record_id="wp55-nc23-v1", atol="1e-4")
    dp23 = ws23["decl_path"]
    t23 = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=ws23["store"], cat=ws23["cat"], decl_path=dp23, record_id="wp55-nc23-v1", cell_id=ws23["cid"],
        run_id="r-23-1", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t23, env_sha=ws23["env_sha"],
    )
    obs23 = _make_ref_observation(cat=ws23["cat"], store=ws23["store"], repo=ws23["repo"], run_id="r-obs-23", bears_on="parity.strictness", timestamp=t23 + timedelta(seconds=5))
    _append_amend_judgement(ws23["store"], "jdg_8888000000000002", obs_id=obs23, bears_on=["parity.strictness"])
    dp23.write_text(dp23.read_text(encoding="utf-8").replace('strictness = "inconclusive_blocks"', 'strictness = "inconclusive_allowed"'), encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(dp23, judgement_id="jdg_8888000000000002", parity_store=ws23["store"], catalog_dir=ws23["cat"])
    _write_ev_run(
        store=ws23["store"], cat=ws23["cat"], decl_path=dp23, record_id="wp55-nc23-v1", cell_id=ws23["cid"],
        run_id="r-23-2", ours=np.array([1.0], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=ws23["env_sha"],
    )
    g23 = grade_parity_record(dp23, parity_store=ws23["store"], catalog_dir=ws23["cat"], track_run=False)
    assert g23.result["amendments"] == []
    assert g23.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"


def test_nc24_nc25_confirmatory_to_exploratory_and_missing_dual_segment_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    ws = _setup_upstream_workspace(tmp_path, record_id="wp55-nc24-v1", atol="1e-6")
    store, cat, decl_path, env_sha, cid = ws["store"], ws["cat"], ws["decl_path"], ws["env_sha"], ws["cid"]

    t0_ts = LEDGER_CLOCK + timedelta(minutes=1)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc24-v1", cell_id=cid,
        run_id="r-24-fail", ours=np.array([1.01], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=t0_ts, env_sha=env_sha,
    )
    g_fail = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_fail.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"

    # Switch confirmatory -> exploratory after failing
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace('mode = "confirmatory"', 'mode = "exploratory"').replace("atol = 1e-6", "atol = 1e-1"),
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(decl_path, reason="Exploratory probe after failing", parity_store=store, catalog_dir=cat)
    _write_ev_run(
        store=store, cat=cat, decl_path=decl_path, record_id="wp55-nc24-v1", cell_id=cid,
        run_id="r-24-exp", ours=np.array([1.01], dtype=np.float32), ref=np.array([1.0], dtype=np.float32),
        timestamp=LEDGER_CLOCK + timedelta(minutes=5), env_sha=env_sha,
    )
    g_exp = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_exp.result["amendments"] == []
    assert g_exp.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
    assert g_exp.result["dual_display_result"]["basis"] == "registered"
    assert g_exp.result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"] == "FAILS"

    decl_exp = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    t0_exp, t1_exp, errs_exp = _render_and_validate_badge(g_exp.result, decl_exp)
    assert errs_exp == []
    assert t0_exp.startswith("EXPLORATORY · ")
    assert t1_exp.startswith("EXPLORATORY · ")
    assert "amended · as registered: FAILS" in t0_exp

    # NC25: Badge without required `as registered:` or `as first declared:` segment at ANY tier -> validation error!
    body = _build_report_body(g_exp.result, decl_exp)
    t0_missing = " · ".join(seg for seg in t0_exp.split(" · ") if not seg.startswith("as registered:"))
    t1_missing = " · ".join(seg for seg in t1_exp.split(" · ") if not seg.startswith("as registered:"))
    errs_t0 = validate_badge(t0_missing, t1_exp, body)
    errs_t1 = validate_badge(t0_exp, t1_missing, body)
    assert any("as registered:" in e for e in errs_t0)
    assert any("as registered:" in e for e in errs_t1)

    body_fd = dict(body)
    body_fd["dual_display_result"] = {
        "basis": "first_declared",
        "clauses": g_exp.result["dual_display_result"]["clauses"],
    }
    errs_fd = validate_badge(t0_missing, t1_exp, body_fd)
    assert any("as first declared:" in e for e in errs_fd)
