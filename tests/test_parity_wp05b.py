"""Tests for WP05b: grader integration for G13, G14, G15, G17, G18, G24 and --reexecute."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.errors import (
    EXCEPTION_TO_CODE,
    RESOLUTION_HINTS,
    BathosErrorCode,
    ParityReexecuteError,
    SupplementaryNoRelaxError,
)
from bathos.parity.axes import (
    ACTIVE_G_CODES,
    RING3_WAVE3_BATCH1_ACTIVE_G_CODES,
    RING3_WAVE3_WP05B_ACTIVE_G_CODES,
)
from bathos.parity.compared_call import compared_call, digest_value
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import CellEvidenceError, validate_cell_evidence, write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_checks import (
    evaluate_c_np_witness,
    evaluate_g17_components,
    evaluate_g18_precedents,
    evaluate_g24_witness,
    evaluate_manifest_nondegeneracy,
    evaluate_rng_witnesses,
)
from bathos.parity.judgement import append_judgement
from bathos.parity.schema import ParityValidationError, compute_cell_id, validate_result_structure
from bathos.parity.store import ParityStore
from bathos.parity.supplementary import (
    SupplementaryCheckHandlers,
    apply_supplementary_checks,
    assert_no_relax_invariant,
)
from bathos.schema import Run
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import (
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    install_declare_seed,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_default_test_registry

_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "wp05b-test-actor",
    "model": "claude-model-x",
    "session_id": "sess-wp05b",
    "dispatch_id": "dsp_00000000000005b1",
    "agent_id": "agt-wp05b",
}


@pytest.fixture(autouse=True)
def _seed_judgements(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@bathos.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Bathos Test"], cwd=repo, check=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "README.md").write_text("wp05b test repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return head


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def _write_run(
    cat: Path,
    decl_path: Path,
    run_id: str,
    *,
    argv: list[str] | None = None,
    command: str = "bth run ev.py",
    git_hash: str = "a" * 40,
) -> Run:
    run = Run(
        id=run_id,
        project_slug="demo",
        command=command,
        argv=argv if argv is not None else [],
        git_hash=git_hash,
        git_branch="main",
        git_dirty=False,
        exit_code=0,
        status="completed",
        outcome="pass",
        declaration_blob_sha256=_sha_file(decl_path),
        epistemic_class="confirmatory",
        stage_name="validation",
        env_completeness="complete",
    )
    write_run(run, cat)
    return run


def _make_live_ref_decl(
    repo: Path,
    store: Path,
    record_id: str,
    *,
    ref_kind: str = "upstream_live",
    parity_kind: str = "within_tolerance",
    tol_block: str | None = None,
    extra_blocks: str = "",
    components_toml: str = "",
    cell_plan_toml: str | None = None,
    use_precedent_toml: str = 'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }\n',
    use_judgement_id: str = SCAFFOLD_USE_JUDGEMENT,
    tolerance_id_for_cell: str = "f32-owner",
) -> Path:
    ref_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
    if ref_kind == "reference_implementation":
        ref_section = (
            "[[reference]]\n"
            'id = "ref-impl"\n'
            'role = "comparator"\n'
            'kind = "reference_implementation"\n'
            f'identity = {{ repo = "https://github.com/bathos-tests/ref-impl", commit = "{ref_commit}", entrypoint = "ref_pkg:run_ref" }}\n'
            'licence = "MIT"\n'
        )
    else:
        ref_section = (
            "[[reference]]\n"
            'id = "upstream-ref"\n'
            'role = "comparator"\n'
            'kind = "upstream_live"\n'
            f'identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{ref_commit}" }}\n'
            'licence = "MIT"\n'
        )
    if tol_block is None:
        tol_block = (
            "[[tolerance]]\n"
            'id = "f32-owner"\n'
            'dtype = "float32"\n'
            'applies_to = ["model", "encoder", "stage1", "stage2"]\n'
            "atol = 1e-4\n"
            "rtol = 1e-4\n"
            'basis = "owner_stated"\n'
            'judgement_id = "jdg_a1b2c3d4e5f60002"\n'
        )
    if cell_plan_toml is None:
        tol_line = f'tolerance_id = "{tolerance_id_for_cell}"\n' if tolerance_id_for_cell else ""
        cell_plan_toml = (
            "[[cell_plan]]\n"
            'use_id = "score-main"\n'
            'component_id = "model"\n'
            "knob_setting = {}\n"
            'axis_value = { input = "example" }\n'
            'data_tier = "toy"\n'
            'pairing = "live"\n'
            'pooling_rule = "all_runs"\n'
            f"{tol_line}"
        )
    text = (
        "[parity]\n"
        'schema_version = "1.0.0"\n'
        f'record_id = "{record_id}"\n'
        'prong = "reimplementation"\n'
        'layer_under_test = "model"\n'
        'instrumentation = "instrumented"\n'
        'mode = "confirmatory"\n'
        'strictness = "inconclusive_blocks"\n'
        "prior_runs = []\n"
        "control = false\n"
        'badge_min_tier = "toy"\n\n'
        "[implementation]\n"
        'name = "demo-impl"\n'
        'repo = "https://github.com/bathos-tests/demo"\n'
        'licence = "MIT"\n'
        "third_party = false\n\n"
        f"{ref_section}\n"
        "[registry]\n"
        f'registry_id = "{TEST_REGISTRY_ID}"\n'
        "drift_status_max_age_days = 30\n\n"
        f"{components_toml}\n"
        "[[use]]\n"
        'id = "score-main"\n'
        'purpose = "Reproduce reference model scores"\n'
        'output_type = "scores"\n'
        'quantity = "Per-residue model score tensor"\n'
        f'parity_kind = "{parity_kind}"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }\n'
        'negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27", expect = "fail" }\n'
        f'judgement_id = "{use_judgement_id}"\n'
        f"{use_precedent_toml}\n"
        f"{tol_block}\n"
        f"{cell_plan_toml}\n"
        f"{extra_blocks}\n"
        "[environment]\n"
        "pool_critical = []\n"
        'frameworks = { ours = ["none"], reference = ["none"] }\n'
    )
    dp = repo / f"{record_id}.parity.bth.toml"
    dp.write_text(text, encoding="utf-8")
    _ = store
    return dp


def _make_manifest_for_cell(
    *,
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours_arr: np.ndarray,
    ref_arr: np.ndarray,
    witnesses: dict[str, Any] | None = None,
    git_hash: str = "a" * 40,
) -> dict[str, Any]:
    _write_run(cat, decl_path, run_id, git_hash=git_hash)
    env_sha = complete_reference_env_blob(store)
    w = {"reference_checkout": {"commit": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", "dirty": False, "status": "ok"}}
    if witnesses:
        w.update(witnesses)
    _, manifest = write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours_arr},
        reference_arrays={"scores": ref_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(
            store,
            run_id,
            ours_arrays={"scores": ours_arr},
            ref_arrays={"scores": ref_arr},
        ),
        witnesses=w,
        ref_env_blob_sha256=env_sha,
    )
    return manifest


# ---------------------------------------------------------------------------
# Gate Activation & Error Taxonomy
# ---------------------------------------------------------------------------


def test_wp05b_gate_activation_and_error_registration() -> None:
    expected_new = {"G13", "G14", "G15", "G17", "G18", "G24"}
    assert expected_new <= RING3_WAVE3_WP05B_ACTIVE_G_CODES <= ACTIVE_G_CODES
    assert RING3_WAVE3_BATCH1_ACTIVE_G_CODES < ACTIVE_G_CODES
    assert len(ACTIVE_G_CODES) == 26
    assert "G22" in ACTIVE_G_CODES
    assert "G26" in ACTIVE_G_CODES
    assert BathosErrorCode.PARITY_REEXECUTE_ERROR.value == "parity_reexecute_error"
    assert EXCEPTION_TO_CODE["ParityReexecuteError"] == BathosErrorCode.PARITY_REEXECUTE_ERROR
    assert RESOLUTION_HINTS[BathosErrorCode.PARITY_REEXECUTE_ERROR].strip()


# ---------------------------------------------------------------------------
# Witness Schema Validation (WP07 + WP08)
# ---------------------------------------------------------------------------


def test_validate_witnesses_accepts_wp07_and_wp08_schemas_and_rejects_malformed(tmp_path: Path) -> None:
    store = ParityStore(tmp_path / "store")
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    base_calls = keyed_both_sides(store.root, "run_0001", ours_arrays={"scores": arr}, ref_arrays={"scores": arr})

    # WP08 witness payload (c_np + rng_streams + g24_dispatch)
    wp08_witnesses = {
        "c_np": {
            "status": "passed",
            "passed": True,
            "off_1_sha256": "1" * 64,
            "off_2_sha256": "1" * 64,
            "on_sha256": "1" * 64,
            "off_bitwise_equal": True,
            "on_matches_off": True,
            "repro_floor_status": "bitwise_reproducible",
            "reason": None,
            "missing_components": [],
        },
        "rng_streams": {
            "passed": True,
            "status": "pass",
            "reason": None,
            "sites": [
                {"site_id": "drop_0", "cursor": 4, "length": 4, "overflow": False, "status": "ok"}
            ],
            "c_rng0": {
                "passed": True,
                "reason": None,
                "random_primitives": [],
                "generator_constructions": [],
            },
        },
        "g24_dispatch": {
            "dispatch_count": 2,
            "raw_entry_calls": 1,
            "reference_calls_during_ours": 0,
            "delegated_to_reference": False,
            "passed": True,
            "reason": None,
            "declared_impl": "xtrax_op.kernel",
            "kind": "io_callback_marker",
            "marker_present_in_lowering": True,
            "ours_code_key": {"status": "ok", "graph_key": "a" * 64},
            "reference_code_key": {"status": "ok", "graph_key": "b" * 64},
            "code_keys_differ": True,
        },
    }
    _, manifest = write_cell_evidence(
        store=store,
        record_id="wp08-schema-v1",
        cell_id="cell_0001",
        run_id="run_0001",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=base_calls,
        witnesses=wp08_witnesses,
    )
    assert validate_cell_evidence(manifest, store=store) == []

    # WP07 witness payload
    wp07_witnesses = {
        "c_np": {
            "schema_version": "c_np.v1",
            "status": "c_np_within_repro_floor",
            "passed": True,
            "bitwise_reproducible": False,
            "c_np_within_repro_floor": True,
            "has_repro_floor": True,
            "repro_floor_status": "c_np_within_repro_floor",
            "reason": None,
            "capture_off_1_sha256": "1" * 64,
            "capture_off_2_sha256": "2" * 64,
            "capture_on_sha256": "3" * 64,
            "missing_components": [],
        },
        "g24_dispatch": {
            "schema_version": "g24_dispatch.v1",
            "kind": "dispatch_counter",
            "dispatch_count": 1,
            "raw_entry_calls": 1,
            "reference_calls_during_ours": 0,
            "delegated_to_reference": False,
            "passed": True,
            "reason": None,
            "declared_impl": "my_pkg.layer",
            "ours_code_key": "c" * 64,
            "reference_code_key": "d" * 64,
            "code_keys_differ": True,
        },
    }
    _, m_wp07 = write_cell_evidence(
        store=store,
        record_id="wp07-schema-v1",
        cell_id="cell_0001",
        run_id="run_0001",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=base_calls,
        witnesses=wp07_witnesses,
    )
    assert validate_cell_evidence(m_wp07, store=store) == []

    # Malformed witnesses must be rejected
    with pytest.raises(CellEvidenceError, match="c_np"):
        write_cell_evidence(
            store=store,
            record_id="bad-cnp-v1",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=base_calls,
            witnesses={"c_np": {"status": "bogus", "passed": "yes"}},
        )
    with pytest.raises(CellEvidenceError, match="rng_streams"):
        write_cell_evidence(
            store=store,
            record_id="bad-rng-v1",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=base_calls,
            witnesses={"rng_streams": {"passed": True, "status": "pass", "sites": [{"site_id": "", "cursor": -1, "length": True}]}},
        )
    with pytest.raises(CellEvidenceError, match="g24_dispatch"):
        write_cell_evidence(
            store=store,
            record_id="bad-g24-v1",
            cell_id="cell_0001",
            run_id="run_0001",
            ours_arrays={"scores": arr},
            reference_arrays={"scores": arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=base_calls,
            witnesses={"g24_dispatch": {"dispatch_count": -1, "passed": "true"}},
        )


# ---------------------------------------------------------------------------
# G13: C-NP + Nondegeneracy NCs
# ---------------------------------------------------------------------------


def test_g13_nc_cnp_digests_differ_and_repro_floor_handling(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    comp_toml = (
        "[[component]]\n"
        'id = "model"\nparent = ""\nkind = "model"\norder = 0\n'
        'seam = { adapter = "torch_module", locator = "" }\n'
        "[[component]]\n"
        'id = "encoder"\nparent = "model"\nkind = "module"\norder = 1\n'
        'seam = { adapter = "torch_module", locator = "encoder" }\n'
    )
    cells_toml = (
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "model"\nknob_setting = {}\n'
        'axis_value = { input = "x" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "encoder"\nknob_setting = {}\n'
        'axis_value = { input = "x" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
    )
    dp = _make_live_ref_decl(
        repo,
        store,
        "g13-cnp-nc-v1",
        components_toml=comp_toml,
        cell_plan_toml=cells_toml,
    )
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid_model = _cell_id(decl, 0)
    cid_enc = _cell_id(decl, 1)

    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    # NC: capture-off digests match, capture-on digest differs -> component cells inconclusive + c_np_failed
    # Even if witness tries to set passed=True, grader compares digests directly!
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g13-cnp-nc-v1",
        cell_id=cid_model,
        run_id="r-cnp-bad",
        ours_arr=arr,
        ref_arr=arr,
        git_hash=git_hash,
        witnesses={
            "c_np": {
                "status": "failed",
                "passed": False,
                "off_1_sha256": "1" * 64,
                "off_2_sha256": "1" * 64,
                "on_sha256": "2" * 64,
                "off_bitwise_equal": True,
                "on_matches_off": False,
                "repro_floor_status": "capture_perturbed",
                "reason": "c_np_failed",
                "missing_components": [],
            }
        },
    )
    # Encoder cell itself has a passing manifest, but record-level C-NP failure marks all component cells inconclusive!
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g13-cnp-nc-v1",
        cell_id=cid_enc,
        run_id="r-enc-ok",
        ours_arr=arr,
        ref_arr=arr,
        git_hash=git_hash,
        witnesses={
            "c_np": {
                "status": "passed",
                "passed": True,
                "off_1_sha256": "1" * 64,
                "off_2_sha256": "1" * 64,
                "on_sha256": "1" * 64,
                "off_bitwise_equal": True,
                "on_matches_off": True,
                "repro_floor_status": "bitwise_reproducible",
                "reason": None,
                "missing_components": [],
            }
        },
    )
    seed_passing_nc(store, cat, "g13-cnp-nc-v1", "score-main", decl_sha=_sha_file(dp))
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    for cell in g.result["cells"]:
        assert cell["verdict"] == "inconclusive"
        assert "c_np_failed" in cell["flags"]

    # Unit checks for c_np_within_repro_floor vs no_repro_floor vs forged passed=True
    ok_floor, fl_floor, _ = evaluate_c_np_witness(
        {
            "witnesses": {
                "c_np": {
                    "status": "c_np_within_repro_floor",
                    "passed": True,
                    "capture_off_1_sha256": "1" * 64,
                    "capture_off_2_sha256": "2" * 64,
                    "capture_on_sha256": "3" * 64,
                    "c_np_within_repro_floor": True,
                    "repro_floor_status": "c_np_within_repro_floor",
                    "reason": None,
                    "missing_components": [],
                }
            }
        },
        has_tolerance=True,
    )
    assert ok_floor is True and fl_floor is None

    ok_no_tol, fl_no_tol, _ = evaluate_c_np_witness(
        {
            "witnesses": {
                "c_np": {
                    "status": "inconclusive",
                    "passed": False,
                    "off_1_sha256": "1" * 64,
                    "off_2_sha256": "2" * 64,
                    "on_sha256": "3" * 64,
                    "off_bitwise_equal": False,
                    "on_matches_off": False,
                    "repro_floor_status": "no_repro_floor",
                    "reason": "c_np_failed",
                    "missing_components": [],
                }
            }
        },
        has_tolerance=False,
    )
    assert ok_no_tol is False and fl_no_tol == "c_np_failed"

    ok_forged, fl_forged, _ = evaluate_c_np_witness(
        {
            "witnesses": {
                "c_np": {
                    "status": "passed",
                    "passed": True,
                    "off_1_sha256": "1" * 64,
                    "off_2_sha256": "1" * 64,
                    "on_sha256": "9" * 64,
                    "off_bitwise_equal": True,
                    "on_matches_off": True,
                    "repro_floor_status": "bitwise_reproducible",
                    "reason": None,
                    "missing_components": [],
                }
            }
        },
        has_tolerance=True,
    )
    assert ok_forged is False and fl_forged == "c_np_failed"


def test_g13_nc_two_all_zero_captures_and_allow_constant(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(repo, store, "g13-zeros-v1")
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)

    zeros = np.zeros((2, 3), dtype=np.float32)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g13-zeros-v1",
        cell_id=cid,
        run_id="r-zeros",
        ours_arr=zeros,
        ref_arr=zeros.copy(),
        git_hash=git_hash,
    )
    seed_passing_nc(store, cat, "g13-zeros-v1", "score-main", decl_sha=_sha_file(dp))
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    cell = g.result["cells"][0]
    assert cell["verdict"] == "inconclusive"
    assert "degenerate_capture" in cell["flags"]
    assert cell["nondegeneracy"]["status"] == "degenerate"

    # Non-degenerate capture replaces not_checked_ring0 with nondegenerate
    dp_ok = _make_live_ref_decl(repo, store, "g13-nondeg-v1")
    declare_parity_record(dp_ok, parity_store=store)
    decl_ok = tomllib.loads(dp_ok.read_text(encoding="utf-8"))
    cid_ok = _cell_id(decl_ok)
    good = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp_ok,
        record_id="g13-nondeg-v1",
        cell_id=cid_ok,
        run_id="r-good",
        ours_arr=good,
        ref_arr=good.copy(),
        git_hash=git_hash,
    )
    seed_passing_nc(store, cat, "g13-nondeg-v1", "score-main", decl_sha=_sha_file(dp_ok))
    g_ok = grade_parity_record(dp_ok, parity_store=store, catalog_dir=cat, track_run=False)
    cell_ok = g_ok.result["cells"][0]
    assert cell_ok["verdict"] == "pass"
    assert cell_ok["nondegeneracy"]["status"] == "nondegenerate"

    # allow_constant = true with expected_value passes nondegeneracy
    seam_const = {"adapter": "torch_module", "locator": "m", "allow_constant": True, "expected_value": 5.0}
    const_arr = np.full((2, 2), 5.0, dtype=np.float32)
    nd_const = evaluate_manifest_nondegeneracy(
        {"scores": const_arr},
        {"scores": const_arr.copy()},
        seam=seam_const,
    )
    assert nd_const["status"] == "nondegenerate"


# ---------------------------------------------------------------------------
# G14: RNG Witnesses NCs
# ---------------------------------------------------------------------------


def test_g14_nc_rng_streams_cursor_short_exhausted_and_crng0_fail(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(repo, store, "g14-rng-v1")
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)

    # NC: cursor < length -> fail, rng_check_failed
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g14-rng-v1",
        cell_id=cid,
        run_id="r-rng-short",
        ours_arr=arr,
        ref_arr=arr.copy(),
        git_hash=git_hash,
        witnesses={
            "rng_streams": {
                "passed": False,
                "status": "fail",
                "reason": "STREAM_UNUSED",
                "sites": [
                    {"site_id": "noise", "cursor": 2, "length": 5, "overflow": False, "status": "unused"}
                ],
                "c_rng0": {
                    "passed": True,
                    "reason": None,
                    "random_primitives": [],
                    "generator_constructions": [],
                },
            }
        },
    )
    seed_passing_nc(store, cat, "g14-rng-v1", "score-main", decl_sha=_sha_file(dp))
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    cell = g.result["cells"][0]
    assert cell["verdict"] == "fail"
    assert "rng_check_failed" in cell["flags"]

    # Unit checks for cursor > length, overflow, c_rng0 failure, and clean pass
    ok_over, fl_over, _ = evaluate_rng_witnesses(
        {
            "witnesses": {
                "rng_streams": {
                    "passed": True,
                    "status": "pass",
                    "reason": None,
                    "sites": [{"site_id": "s", "cursor": 6, "length": 5, "overflow": True, "status": "exhausted"}],
                    "c_rng0": {"passed": True, "reason": None, "random_primitives": [], "generator_constructions": []},
                }
            }
        }
    )
    assert ok_over is False and "rng_check_failed" in fl_over

    ok_crng, fl_crng, _ = evaluate_rng_witnesses(
        {
            "witnesses": {
                "rng_streams": {
                    "passed": False,
                    "status": "fail",
                    "reason": "hardcoded_key",
                    "sites": [],
                    "c_rng0": {
                        "passed": False,
                        "reason": "random_bits detected",
                        "random_primitives": ["random_bits"],
                        "generator_constructions": [],
                    },
                }
            }
        }
    )
    assert ok_crng is False and "rng_check_failed" in fl_crng

    ok_clean, fl_clean, _ = evaluate_rng_witnesses(
        {
            "witnesses": {
                "rng_streams": {
                    "passed": True,
                    "status": "pass",
                    "reason": None,
                    "sites": [{"site_id": "s", "cursor": 5, "length": 5, "overflow": False, "status": "ok"}],
                    "c_rng0": {"passed": True, "reason": None, "random_primitives": [], "generator_constructions": []},
                }
            }
        }
    )
    assert ok_clean is True and fl_clean == []


# ---------------------------------------------------------------------------
# G15: Supplementary Checks Default Wiring & No-Relax Invariant
# ---------------------------------------------------------------------------


def test_g15_default_supplementary_wiring_and_no_relax_invariant(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    sup_py = repo / "supp_checks.py"
    sup_py.write_text(
        "def check_always_fail(target):\n"
        "    if isinstance(target, dict) and 'ok' in target:\n"
        "        return bool(target['ok'])\n"
        "    return False\n\n"
        "def pos_ctrl():\n"
        "    return {'ok': True}\n\n"
        "def neg_ctrl():\n"
        "    return {'ok': False}\n",
        encoding="utf-8",
    )
    f_sha = _sha_file(sup_py)[:12]
    check_block = (
        "[[check]]\n"
        'id = "sup-g15-default"\n'
        'status = "supplementary"\n'
        'kind = "invariant"\n'
        f'impl = "{sup_py.as_posix()}::check_always_fail@{f_sha}"\n'
        'targets = ["cell:*"]\n'
        f'positive_control = {{ kind = "reference_self", impl = "{sup_py.as_posix()}::pos_ctrl@{f_sha}" }}\n'
        f'negative_control = {{ kind = "mutant", impl = "{sup_py.as_posix()}::neg_ctrl@{f_sha}", expect = "fail" }}\n'
        'proposed_by = "jdg_1122334455667788"\n'
    )

    # 1. Passing cell becomes contested via default supplementary check wiring (NO manual hook!)
    dp_pass = _make_live_ref_decl(repo, store, "g15-contested-v1", extra_blocks=check_block)
    declare_parity_record(dp_pass, parity_store=store)
    seed_default_test_registry(store)
    decl_p = tomllib.loads(dp_pass.read_text(encoding="utf-8"))
    cid_p = _cell_id(decl_p)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp_pass,
        record_id="g15-contested-v1",
        cell_id=cid_p,
        run_id="r-g15-p",
        ours_arr=arr,
        ref_arr=arr.copy(),
        git_hash=git_hash,
    )
    seed_passing_nc(store, cat, "g15-contested-v1", "score-main", decl_sha=_sha_file(dp_pass))
    gp = grade_parity_record(dp_pass, parity_store=store, catalog_dir=cat, track_run=False)
    assert gp.result["cells"][0]["verdict"] == "contested"
    assert "supplementary_failed:sup-g15-default" in gp.result["cells"][0]["flags"]
    assert len(gp.result["checks_admissibility"]) == 1
    assert gp.result["checks_admissibility"][0]["admissible"] is True
    assert len(gp.result["supplementary"]) == 1
    assert gp.result["supplementary"][0]["verdict"] == "fail"

    # 2. NC: supplementary failure on a required fail cell stays fail (never relaxes)
    dp_fail = _make_live_ref_decl(repo, store, "g15-fail-stays-v1", extra_blocks=check_block)
    declare_parity_record(dp_fail, parity_store=store)
    decl_f = tomllib.loads(dp_fail.read_text(encoding="utf-8"))
    cid_f = _cell_id(decl_f)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp_fail,
        record_id="g15-fail-stays-v1",
        cell_id=cid_f,
        run_id="r-g15-f",
        ours_arr=arr + 10.0,
        ref_arr=arr.copy(),
        git_hash=git_hash,
    )
    seed_passing_nc(store, cat, "g15-fail-stays-v1", "score-main", decl_sha=_sha_file(dp_fail))
    gf = grade_parity_record(dp_fail, parity_store=store, catalog_dir=cat, track_run=False)
    assert gf.result["cells"][0]["verdict"] == "fail"
    assert "kind_shortfall" in gf.result["cells"][0]["flags"]
    assert "supplementary_failed:sup-g15-default" in gf.result["cells"][0]["flags"]

    # Attempting to relax raises SupplementaryNoRelaxError (PARITY_SUPPLEMENTARY_ERROR)
    before = [{"cell_id": "c1", "verdict": "fail", "flags": ["kind_shortfall"]}]
    after = [{"cell_id": "c1", "verdict": "pass", "flags": ["kind_shortfall"]}]
    with pytest.raises(SupplementaryNoRelaxError):
        assert_no_relax_invariant(before, after)
    assert EXCEPTION_TO_CODE["SupplementaryNoRelaxError"] == BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR
    _ = (apply_supplementary_checks, SupplementaryCheckHandlers)


# ---------------------------------------------------------------------------
# G17: Component Tree, Consistency Flags & First Divergence (Informational)
# ---------------------------------------------------------------------------


def test_g17_components_consistency_flags_and_first_divergence_no_crash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    comp_toml = (
        "[[component]]\n"
        'id = "model"\nparent = ""\nkind = "model"\norder = 0\n'
        'seam = { adapter = "torch_module", locator = "" }\n'
        "[[component]]\n"
        'id = "stage1"\nparent = "model"\nkind = "stage"\norder = 1\n'
        'seam = { adapter = "torch_module", locator = "stage1" }\n'
        "[[component]]\n"
        'id = "stage2"\nparent = "model"\nkind = "stage"\norder = 2\n'
        'seam = { adapter = "torch_module", locator = "stage2" }\n'
    )
    cells_toml = (
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "model"\nknob_setting = {}\n'
        'axis_value = { input = "x" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "stage1"\nknob_setting = {}\n'
        'axis_value = { input = "x" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "stage2"\nknob_setting = {}\n'
        'axis_value = { input = "x" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
    )
    dp = _make_live_ref_decl(
        repo,
        store,
        "g17-comp-v1",
        components_toml=comp_toml,
        cell_plan_toml=cells_toml,
    )
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid_model = _cell_id(decl, 0)
    cid_s1 = _cell_id(decl, 1)
    cid_s2 = _cell_id(decl, 2)

    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    # model passes, stage1 fails, stage2 passes -> masked_divergence!
    _make_manifest_for_cell(
        store=store, cat=cat, decl_path=dp, record_id="g17-comp-v1",
        cell_id=cid_model, run_id="r-m", ours_arr=arr, ref_arr=arr.copy(), git_hash=git_hash,
    )
    _make_manifest_for_cell(
        store=store, cat=cat, decl_path=dp, record_id="g17-comp-v1",
        cell_id=cid_s1, run_id="r-s1", ours_arr=arr + 5.0, ref_arr=arr.copy(), git_hash=git_hash,
    )
    _make_manifest_for_cell(
        store=store, cat=cat, decl_path=dp, record_id="g17-comp-v1",
        cell_id=cid_s2, run_id="r-s2", ours_arr=arr, ref_arr=arr.copy(), git_hash=git_hash,
    )
    seed_passing_nc(store, cat, "g17-comp-v1", "score-main", decl_sha=_sha_file(dp))

    # Without localisation control -> first_divergence is not_defined cleanly (no crash!)
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert len(g.result["components"]) == 3
    assert any(f["flag"] == "masked_divergence" for f in g.result["consistency_flags"])
    assert g.result["first_divergence"]["status"] == "not_defined"
    assert validate_result_structure(g.result) == []

    # With passed localisation control -> locates stage1
    _, cflags, fdiv = evaluate_g17_components(
        declaration={
            **decl,
            "localisation_control": {"passed": True, "planted_component": "stage1", "located_component": "stage1"},
        },
        evaluated_cells=g.result["cells"],
    )
    assert any(f["flag"] == "masked_divergence" for f in cflags)
    assert fdiv["status"] == "located"
    assert fdiv["component_id"] == "stage1"


# ---------------------------------------------------------------------------
# G18: Precedent Citation at declare & grade
# ---------------------------------------------------------------------------


def test_g18_nc_missing_or_empty_precedent_rejected_at_declare_and_linked_judgement_accepted(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = tmp_path / "store"

    # 1. Missing inline precedent AND no precedent on linked judgement -> refused at declare
    bare_jdg_id = "jdg_bbbbbbbbbbbb0001"
    append_judgement(
        store,
        {
            "id": bare_jdg_id,
            "step": "choose_metric",
            "subject": "use:score-main",
            "choice": "max_abs_diff",
            "rationale": "Elementwise comparison for float32 scores.",
            "alternatives": [{"option": "spearman_rho", "why_set_aside": "elementwise needed"}],
            "wrong_if": "tolerance masks systematic shift",
            "actor": _ACTOR,
            "created_at": "2026-12-01T10:00:00+00:00",
            # no precedent!
        },
        mirror=None,
    )
    dp_missing = _make_live_ref_decl(
        repo,
        store,
        "g18-missing-prec-v1",
        use_precedent_toml="",
        use_judgement_id=bare_jdg_id,
    )
    with pytest.raises(ParityValidationError, match="G18_PRECEDENT"):
        declare_parity_record(dp_missing, parity_store=store)

    # 2. Explicit empty precedent { followed = [], departure_reason = "" } -> refused at declare
    dp_empty = _make_live_ref_decl(
        repo,
        store,
        "g18-empty-prec-v1",
        use_precedent_toml='precedent = { followed = [], departure_reason = "" }\n',
        use_judgement_id=bare_jdg_id,
    )
    with pytest.raises(ParityValidationError, match="G18_PRECEDENT"):
        declare_parity_record(dp_empty, parity_store=store)

    # 3. Omitted inline precedent BUT valid precedent on linked judgement record in store -> accepted!
    prec_jdg_id = "jdg_bbbbbbbbbbbb0002"
    append_judgement(
        store,
        {
            "id": prec_jdg_id,
            "step": "choose_metric",
            "subject": "use:score-main",
            "choice": "max_abs_diff",
            "rationale": "Elementwise comparison following Bland-Altman precedent.",
            "alternatives": [{"option": "spearman_rho", "why_set_aside": "elementwise needed"}],
            "wrong_if": "tolerance masks systematic shift",
            "precedent": {"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
            "actor": _ACTOR,
            "created_at": "2026-12-01T10:00:00+00:00",
        },
        mirror=None,
    )
    dp_jdg = _make_live_ref_decl(
        repo,
        store,
        "g18-jdg-prec-v1",
        use_precedent_toml="",
        use_judgement_id=prec_jdg_id,
    )
    res_ok = declare_parity_record(dp_jdg, parity_store=store)
    assert res_ok.record_id == "g18-jdg-prec-v1"

    # 4. Grade-time informational lookup_g18_precedent_data
    decl_ok = tomllib.loads(dp_jdg.read_text(encoding="utf-8"))
    g18_info = evaluate_g18_precedents(store=ParityStore(store), declaration=decl_ok)
    assert g18_info["all_valid"] is True
    assert g18_info["uses"]["score-main"]["followed_resolved"] == ["seed_bland_altman_1986"]

    # Also verify render_test_declaration works out of the box with G18
    scaffold_dp = repo / "scaffold.parity.bth.toml"
    scaffold_dp.write_text(without_declared_frameworks(render_test_declaration("g18-scaffold-v1")), encoding="utf-8")
    declare_parity_record(scaffold_dp, parity_store=store)


# ---------------------------------------------------------------------------
# G24: Runtime Path-Taken Counter NCs
# ---------------------------------------------------------------------------


def test_g24_nc_zero_counter_even_with_lowering_marker_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(
        repo,
        store,
        "g24-marker-zero-v1",
        ref_kind="reference_implementation",
    )
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)

    # NC: reference_implementation record with dispatch_count == 0 even though marker_present_in_lowering == True
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g24-marker-zero-v1",
        cell_id=cid,
        run_id="r-g24-zero",
        ours_arr=arr,
        ref_arr=arr.copy(),
        git_hash=git_hash,
        witnesses={
            "g24_dispatch": {
                "dispatch_count": 0,
                "raw_entry_calls": 1,
                "reference_calls_during_ours": 1,
                "delegated_to_reference": False,
                "passed": False,
                "reason": "own_path_not_shown",
                "declared_impl": "ours.kernel",
                "kind": "io_callback_marker",
                "marker_present_in_lowering": True,
                "ours_code_key": {"status": "ok", "graph_key": "a" * 64},
                "reference_code_key": {"status": "ok", "graph_key": "b" * 64},
                "code_keys_differ": True,
            }
        },
    )
    seed_passing_nc(store, cat, "g24-marker-zero-v1", "score-main", decl_sha=_sha_file(dp))
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    cell = g.result["cells"][0]
    assert cell["verdict"] == "fail"
    assert "own_path_not_shown" in cell["flags"]

    # Missing g24_dispatch on reference_implementation -> fail, own_path_not_shown
    ok_miss, fl_miss, _ = evaluate_g24_witness({"witnesses": {}}, ref_kind="reference_implementation")
    assert ok_miss is False and "own_path_not_shown" in fl_miss

    # Passing g24_dispatch on reference_implementation -> pass
    dp_ok = _make_live_ref_decl(
        repo,
        store,
        "g24-pass-v1",
        ref_kind="reference_implementation",
    )
    declare_parity_record(dp_ok, parity_store=store)
    decl_ok = tomllib.loads(dp_ok.read_text(encoding="utf-8"))
    cid_ok = _cell_id(decl_ok)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp_ok,
        record_id="g24-pass-v1",
        cell_id=cid_ok,
        run_id="r-g24-ok",
        ours_arr=arr,
        ref_arr=arr.copy(),
        git_hash=git_hash,
        witnesses={
            "g24_dispatch": {
                "dispatch_count": 3,
                "raw_entry_calls": 1,
                "reference_calls_during_ours": 0,
                "delegated_to_reference": False,
                "passed": True,
                "reason": None,
                "declared_impl": "ours.kernel",
                "kind": "dispatch_counter",
                "ours_code_key": {"status": "ok", "graph_key": "a" * 64},
                "reference_code_key": {"status": "ok", "graph_key": "b" * 64},
                "code_keys_differ": True,
            }
        },
    )
    seed_passing_nc(store, cat, "g24-pass-v1", "score-main", decl_sha=_sha_file(dp_ok))
    g_ok = grade_parity_record(dp_ok, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_ok.result["cells"][0]["verdict"] == "pass"


# ---------------------------------------------------------------------------
# --verify --reexecute
# ---------------------------------------------------------------------------


def _write_reexec_script(script_path: Path, *, record_id: str, cell_id: str, run_id: str) -> None:
    script_path.write_text(
        f'''import os
from pathlib import Path
import numpy as np
from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import write_cell_evidence

store = Path(os.environ["BTH_PARITY_STORE"])
bias = float(os.environ.get("TEST_DRIFT_BIAS", "0.0"))
x = np.array([1.0, 2.0, 3.0], dtype=np.float32)

def ours_fn(v):
    return v + np.float32(bias)

def ref_fn(v):
    return v.copy()

with compared_call(side="ours", frameworks=["none"]) as cco:
    out_o = cco.call(ours_fn, x)
with compared_call(side="reference", frameworks=["none"]) as ccr:
    out_r = ccr.call(ref_fn, x)

write_cell_evidence(
    store=store,
    record_id={record_id!r},
    cell_id={cell_id!r},
    run_id={run_id!r},
    ours_arrays={{"scores": out_o}},
    reference_arrays={{"scores": out_r}},
    input_sha256={{"ours": ["a" * 64], "reference": ["a" * 64]}},
    compared_calls=[dict(cco.records[0]), dict(ccr.records[0])],
)
''',
        encoding="utf-8",
    )


def test_verify_reexecute_match_and_mismatch_nc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(repo, store, "reexec-v1")
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)

    script = repo / "run_ev.py"
    _write_reexec_script(script, record_id="reexec-v1", cell_id=cid, run_id="r-reexec")
    # Initial execution into store
    subprocess.run(
        [sys.executable, str(script)],
        cwd=repo,
        env={**dict(__import__("os").environ), "BTH_PARITY_STORE": str(store)},
        check=True,
    )
    # Add ref_env_blob_sha256 & reference_checkout witness to stored manifest? Actually write_run + seed_passing_nc
    _write_run(
        cat,
        dp,
        "r-reexec",
        argv=[sys.executable, str(script)],
        command=f"{sys.executable} {script}",
        git_hash=git_hash,
    )
    # Also seed reference_checkout and ref_env_blob_sha256 into stored manifest via re-writing or env
    # Re-write manifest with ref_env_blob_sha256 and matching digests by importing script output
    env_sha = complete_reference_env_blob(store)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)

    def _ours_fn(v: np.ndarray) -> np.ndarray:
        return v + np.float32(0.0)

    def _ref_fn(v: np.ndarray) -> np.ndarray:
        return v.copy()

    with compared_call(side="ours", frameworks=["none"]) as cco:
        out_o = cco.call(_ours_fn, arr)
    with compared_call(side="reference", frameworks=["none"]) as ccr:
        out_r = ccr.call(_ref_fn, arr)
    # Note: script's compared_calls have script's output_sha256 (which depends only on output array value!)
    assert cco.records[0]["output_sha256"] == digest_value(out_o)
    cc_keyed = keyed_both_sides(
        store,
        "r-reexec",
        ours_arrays={"scores": out_o},
        ref_arrays={"scores": out_r},
    )
    cc_keyed[0]["output_sha256"] = cco.records[0]["output_sha256"]
    cc_keyed[1]["output_sha256"] = ccr.records[0]["output_sha256"]
    write_cell_evidence(
        store=store,
        record_id="reexec-v1",
        cell_id=cid,
        run_id="r-reexec",
        ours_arrays={"scores": out_o},
        reference_arrays={"scores": out_r},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=cc_keyed,
        witnesses={"reference_checkout": {"commit": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    seed_passing_nc(store, cat, "reexec-v1", "score-main", decl_sha=_sha_file(dp))

    # Grade initially -> evidence_level is self_reported
    g_init = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_init.result["cells"][0]["verdict"] == "pass"
    assert g_init.result["cells"][0]["evidence_level"] == "self_reported"

    # Re-execute without verify -> ParityReexecuteError
    with pytest.raises(ParityReexecuteError):
        grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=False, reexecute=True)

    # 1. --verify --reexecute matching -> evidence_level becomes reexecuted!
    g_match = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_match.verified is True
    assert g_match.result["cells"][0]["verdict"] == "pass"
    assert g_match.result["cells"][0]["evidence_level"] == "reexecuted"

    # Also test CLI `bth parity grade --verify --reexecute --json`
    wt_src = str(Path(__file__).resolve().parents[1] / "src")
    cli_env = {**dict(__import__("os").environ), "PYTHONPATH": wt_src}
    cli_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "bathos.cli_cyclopts",
            "parity",
            "grade",
            str(dp),
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--verify",
            "--reexecute",
            "--json",
        ],
        cwd=repo,
        env=cli_env,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_json = json.loads(cli_proc.stdout)
    assert cli_json["verified"] is True
    assert cli_json["reexecuted"] is True
    assert cli_json["result"]["cells"][0]["evidence_level"] == "reexecuted"

    # 2. NC: Re-executed subprocess output digest differs from stored -> inconclusive, side_not_invoked, stays self_reported
    monkeypatch.setenv("TEST_DRIFT_BIAS", "0.5")
    g_diff = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_diff.verified is False
    cell_d = g_diff.result["cells"][0]
    assert cell_d["verdict"] == "inconclusive"
    assert "side_not_invoked" in cell_d["flags"]
    assert cell_d["evidence_level"] == "self_reported"


def test_g13_nc_cnp_on_sha_none_or_empty_fails() -> None:
    """C-NP must fail when off1 == off2 and on_sha is None or empty."""
    ok_none, flag_none, details_none = evaluate_c_np_witness(
        {
            "witnesses": {
                "c_np": {
                    "status": "passed",
                    "passed": True,
                    "off_1_sha256": "1" * 64,
                    "off_2_sha256": "1" * 64,
                    "on_sha256": None,
                    "repro_floor_status": "bitwise_reproducible",
                    "reason": None,
                }
            }
        },
        has_tolerance=True,
    )
    assert ok_none is False
    assert flag_none == "c_np_failed"
    assert details_none["status"] == "passed"

    ok_empty, flag_empty, _ = evaluate_c_np_witness(
        {
            "witnesses": {
                "c_np": {
                    "status": "passed",
                    "passed": True,
                    "capture_off_1_sha256": "1" * 64,
                    "capture_off_2_sha256": "1" * 64,
                    "capture_on_sha256": "",
                    "repro_floor_status": "bitwise_reproducible",
                    "reason": None,
                }
            }
        },
        has_tolerance=True,
    )
    assert ok_empty is False
    assert flag_empty == "c_np_failed"


def test_g24_nc_identical_normalized_code_keys_fail_even_when_code_keys_differ_true(tmp_path: Path) -> None:
    """G24 must ignore self-reported code_keys_differ=True when normalized code keys match."""
    same_key = "a" * 64
    ok, flags, details = evaluate_g24_witness(
        {
            "witnesses": {
                "g24_dispatch": {
                    "dispatch_count": 2,
                    "raw_entry_calls": 1,
                    "reference_calls_during_ours": 0,
                    "delegated_to_reference": False,
                    "passed": True,
                    "code_keys_differ": True,
                    "ours_code_key": {"status": "ok", "graph_key": same_key},
                    "reference_code_key": {"status": "ok", "code_digest": same_key},
                }
            }
        },
        ref_kind="reference_implementation",
    )
    assert ok is False
    assert "own_path_not_shown" in flags
    assert "code_keys_equal" in details["reasons"]

    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    dp = _make_live_ref_decl(repo, store, "g24-forged-ck-v1", ref_kind="reference_implementation")
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    _make_manifest_for_cell(
        store=store,
        cat=cat,
        decl_path=dp,
        record_id="g24-forged-ck-v1",
        cell_id=cid,
        run_id="r-g24-forged",
        ours_arr=arr,
        ref_arr=arr.copy(),
        git_hash=git_hash,
        witnesses={
            "g24_dispatch": {
                "dispatch_count": 3,
                "raw_entry_calls": 1,
                "reference_calls_during_ours": 0,
                "delegated_to_reference": False,
                "passed": True,
                "reason": None,
                "declared_impl": "ours.kernel",
                "kind": "dispatch_counter",
                "ours_code_key": {"status": "ok", "graph_key": same_key},
                "reference_code_key": {"status": "ok", "code_digest": same_key},
                "code_keys_differ": True,
            }
        },
    )
    seed_passing_nc(store, cat, "g24-forged-ck-v1", "score-main", decl_sha=_sha_file(dp))
    g = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    cell = g.result["cells"][0]
    assert cell["verdict"] == "fail"
    assert "own_path_not_shown" in cell["flags"]


def test_g18_nc_amend_parity_record_rejects_added_use_with_empty_precedent(tmp_path: Path) -> None:
    """amend_parity_record must enforce G18 precedent checks on newly added or edited [[use]] entries."""
    from bathos.parity.amend import amend_parity_record

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(repo, store, "g18-amend-v1")
    declare_parity_record(dp, parity_store=store)

    # Append a new [[use]] with an empty precedent (and a judgement without precedent)
    bare_jdg_id = "jdg_cccccccccccc0001"
    append_judgement(
        store,
        {
            "id": bare_jdg_id,
            "step": "choose_metric",
            "subject": "use:score-added",
            "choice": "max_abs_diff",
            "rationale": "Added use without precedent.",
            "alternatives": [{"option": "spearman_rho", "why_set_aside": "elementwise needed"}],
            "wrong_if": "tolerance masks systematic shift",
            "actor": _ACTOR,
            "created_at": "2026-12-01T10:00:00+00:00",
        },
        mirror=None,
    )
    added_use = (
        "\n[[use]]\n"
        'id = "score-added"\n'
        'purpose = "Secondary score"\n'
        'output_type = "scores"\n'
        'quantity = "Secondary score tensor"\n'
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }\n'
        'negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27", expect = "fail" }\n'
        f'judgement_id = "{bare_jdg_id}"\n'
        'precedent = { followed = [], departure_reason = "" }\n'
    )
    dp.write_text(dp.read_text(encoding="utf-8") + added_use, encoding="utf-8")

    with pytest.raises(ParityValidationError, match="G18_PRECEDENT_MISSING"):
        amend_parity_record(
            dp,
            reason="Add secondary use without precedent",
            phase="pre_results",
            parity_store=store,
            catalog_dir=cat,
        )


def test_verify_reexecute_skips_superseded_broken_runs_and_initializes_tmp_cat(tmp_path: Path) -> None:
    """--verify --reexecute must skip superseded runs and initialize tmp_cat before subprocess launch."""
    from bathos.supersession import add_supersession_edge

    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    dp = _make_live_ref_decl(repo, store, "reexec-sup-v1")
    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)

    # Broken superseded script: fails hard if ever re-executed!
    broken_script = repo / "run_broken.py"
    broken_script.write_text("import sys; sys.stderr.write('should not run superseded'); sys.exit(99)\n", encoding="utf-8")
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    _write_run(
        cat,
        dp,
        "r-sup-old",
        argv=[sys.executable, str(broken_script)],
        command=f"{sys.executable} {broken_script}",
        git_hash=git_hash,
    )
    env_sha = complete_reference_env_blob(store)
    write_cell_evidence(
        store=store,
        record_id="reexec-sup-v1",
        cell_id=cid,
        run_id="r-sup-old",
        ours_arrays={"scores": arr + 9.0},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "r-sup-old", ours_arrays={"scores": arr + 9.0}, ref_arrays={"scores": arr.copy()}),
        witnesses={"reference_checkout": {"commit": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )

    # Active replacement script: also verifies tmp_cat was initialized via init_catalog(tmp_cat)
    active_script = repo / "run_active.py"
    active_script.write_text(
        f'''import os
from pathlib import Path
import numpy as np
from bathos.catalog import read_runs
from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import write_cell_evidence

cat_dir = Path(os.environ["BTH_CATALOG_DIR"])
if not (cat_dir / "runs").is_dir():
    raise RuntimeError(f"tmp_cat not initialized: {{cat_dir}}")
_ = read_runs(cat_dir)

store = Path(os.environ["BTH_PARITY_STORE"])
x = np.array([1.0, 2.0, 3.0], dtype=np.float32)
def ours_fn(v):
    return v.copy()
def ref_fn(v):
    return v.copy()

with compared_call(side="ours", frameworks=["none"]) as cco:
    out_o = cco.call(ours_fn, x)
with compared_call(side="reference", frameworks=["none"]) as ccr:
    out_r = ccr.call(ref_fn, x)

write_cell_evidence(
    store=store,
    record_id="reexec-sup-v1",
    cell_id={cid!r},
    run_id="r-sup-new",
    ours_arrays={{"scores": out_o}},
    reference_arrays={{"scores": out_r}},
    input_sha256={{"ours": ["a" * 64], "reference": ["a" * 64]}},
    compared_calls=[dict(cco.records[0]), dict(ccr.records[0])],
)
''',
        encoding="utf-8",
    )
    _write_run(
        cat,
        dp,
        "r-sup-new",
        argv=[sys.executable, str(active_script)],
        command=f"{sys.executable} {active_script}",
        git_hash=git_hash,
    )
    cc_new = keyed_both_sides(store, "r-sup-new", ours_arrays={"scores": arr}, ref_arrays={"scores": arr})
    with compared_call(side="ours", frameworks=["none"]) as cco:
        cco.call(lambda v: v.copy(), arr)
    with compared_call(side="reference", frameworks=["none"]) as ccr:
        ccr.call(lambda v: v.copy(), arr)
    cc_new[0]["output_sha256"] = cco.records[0]["output_sha256"]
    cc_new[1]["output_sha256"] = ccr.records[0]["output_sha256"]
    write_cell_evidence(
        store=store,
        record_id="reexec-sup-v1",
        cell_id=cid,
        run_id="r-sup-new",
        ours_arrays={"scores": arr},
        reference_arrays={"scores": arr.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=cc_new,
        witnesses={"reference_checkout": {"commit": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    add_supersession_edge("run", "r-sup-old", "run", "r-sup-new", "replaced broken run", catalog_dir=cat)
    seed_passing_nc(store, cat, "reexec-sup-v1", "score-main", decl_sha=_sha_file(dp))

    g_init = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_init.result["cells"][0]["verdict"] == "pass"

    g_re = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_re.verified is True
    assert g_re.result["cells"][0]["verdict"] == "pass"
    assert g_re.result["cells"][0]["evidence_level"] == "reexecuted"


def test_verify_reexecute_rejects_with_raised_outcome_match_and_divergence_nc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--verify --reexecute compares rejection outcomes (raised) and fails if re-execution stops rejecting."""
    from bathos.parity.corpus import store_corpus_list

    repo = tmp_path / "repo"
    git_hash = _init_git_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)

    inp_bad = "e" * 64
    inp_ok = "f" * 64
    both = [inp_bad, inp_ok]
    csha = store_corpus_list(ParityStore(store), both)
    extra_use = (
        "[[use]]\n"
        'id = "reject-main"\n'
        'purpose = "Reject malformed inputs cleanly"\n'
        'output_type = "scores"\n'
        'quantity = "Per-residue model score tensor"\n'
        'parity_kind = "bitwise"\n'
        "min_n = 1\n"
        'rejects_with = ["ValueError"]\n'
        'metric = { id = "bw", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27", expect = "fail" }\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }\n'
    )
    cells_toml = (
        "[[cell_plan]]\n"
        'use_id = "reject-main"\ncomponent_id = "model"\nknob_setting = {}\n'
        'axis_value = { input = "bad" }\ndata_tier = "toy"\npairing = "live"\n'
        f'pooling_rule = "per_input"\ncorpus_sha256 = "{csha}"\n'
    )
    dp = _make_live_ref_decl(
        repo,
        store,
        "reexec-rej-v1",
        parity_kind="bitwise",
        tol_block="",
        cell_plan_toml=cells_toml,
        extra_blocks=extra_use,
    )
    # Remove the default score-main [[use]] so only reject-main is present
    txt = dp.read_text(encoding="utf-8")
    s_idx = txt.index('[[use]]\nid = "score-main"')
    c_idx = txt.index("[[cell_plan]]")
    dp.write_text(txt[:s_idx] + txt[c_idx:], encoding="utf-8")

    declare_parity_record(dp, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(dp.read_text(encoding="utf-8"))
    cid = _cell_id(decl)
    env_sha = complete_reference_env_blob(store)

    script = repo / "run_reject.py"
    script.write_text(
        f'''import os
from pathlib import Path
import numpy as np
from bathos.parity.compared_call import compared_call
from bathos.parity.corpus import store_corpus_list
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.store import ParityStore

store = Path(os.environ["BTH_PARITY_STORE"])
store_corpus_list(ParityStore(store), [{inp_bad!r}, {inp_ok!r}])
mode = os.environ.get("TEST_REJECT_MODE", "value_error")
x = np.array([1.0, 2.0], dtype=np.float32)

def run_side(v):
    if mode == "value_error":
        raise ValueError("rejected bad input")
    if mode == "type_error":
        raise TypeError("wrong exception")
    return v.copy()

calls = []
per_entry = {{}}
per_entry_ok = {{}}
for side in ("ours", "reference"):
    with compared_call(side=side, frameworks=["none"]) as cc:
        try:
            out = cc.call(run_side, x)
            per_entry[side] = {{"status": "accepted", "arrays": {{"scores": out}}}}
        except Exception as exc:
            per_entry[side] = {{"status": "rejected", "reason": str(exc)}}
    rec = dict(cc.records[0])
    rec["input_sha256"] = {inp_bad!r}
    calls.append(rec)

# A second input both sides accept, so the cell compares an output.
for side in ("ours", "reference"):
    with compared_call(side=side, frameworks=["none"]) as cc:
        out = cc.call(lambda v: v.copy(), x)
        per_entry_ok.setdefault(side, {{"status": "accepted", "arrays": {{"scores": out}}}})
    rec = dict(cc.records[0])
    rec["input_sha256"] = {inp_ok!r}
    calls.append(rec)

write_cell_evidence(
    store=store,
    record_id="reexec-rej-v1",
    cell_id={cid!r},
    run_id="r-rej-1",
    input_sha256={{"ours": [{inp_bad!r}, {inp_ok!r}], "reference": [{inp_bad!r}, {inp_ok!r}]}},
    per_input={{{inp_bad!r}: per_entry, {inp_ok!r}: per_entry_ok}},
    compared_calls=calls,
    corpus_sha256={csha!r},
)
''',
        encoding="utf-8",
    )

    _write_run(
        cat,
        dp,
        "r-rej-1",
        argv=[sys.executable, str(script)],
        command=f"{sys.executable} {script}",
        git_hash=git_hash,
    )
    # Seed initial stored evidence with ValueError raised on both sides + code keys
    import contextlib

    stored_calls = []
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["none"]) as cc, contextlib.suppress(ValueError):
            cc.call(
                lambda _v: (_ for _ in ()).throw(ValueError("rejected bad input")),
                np.array([1.0, 2.0], dtype=np.float32),
            )
        rec = dict(cc.records[0])
        rec["input_sha256"] = inp_bad
        stored_calls.append(rec)
    accepted: dict[str, dict] = {}
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["none"]) as cc:
            out = cc.call(lambda v: v.copy(), np.array([1.0, 2.0], dtype=np.float32))
        accepted[side] = {"status": "accepted", "arrays": {"scores": out}}
        rec = dict(cc.records[0])
        rec["input_sha256"] = inp_ok
        stored_calls.append(rec)
    write_cell_evidence(
        store=store,
        record_id="reexec-rej-v1",
        cell_id=cid,
        run_id="r-rej-1",
        input_sha256={"ours": both, "reference": both},
        per_input={
            inp_ok: accepted,
            inp_bad: {
                "ours": {"status": "rejected", "reason": "rejected bad input"},
                "reference": {"status": "rejected", "reason": "rejected bad input"},
            }
        },
        compared_calls=stored_calls,
        corpus_sha256=csha,
        witnesses={"reference_checkout": {"commit": "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f", "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    seed_passing_nc(store, cat, "reexec-rej-v1", "reject-main", decl_sha=_sha_file(dp))

    g_init = grade_parity_record(dp, parity_store=store, catalog_dir=cat, track_run=False)
    assert g_init.result["cells"][0]["verdict"] == "pass"

    # Matching rejection outcome -> verified=True, evidence_level="reexecuted"
    monkeypatch.setenv("TEST_REJECT_MODE", "value_error")
    g_ok = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_ok.verified is True
    assert g_ok.result["cells"][0]["verdict"] == "pass"
    assert g_ok.result["cells"][0]["evidence_level"] == "reexecuted"

    # NC 1: Re-execution returns instead of raising -> fails!
    monkeypatch.setenv("TEST_REJECT_MODE", "return")
    g_ret = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_ret.verified is False
    assert g_ret.result["cells"][0]["verdict"] == "inconclusive"
    assert "side_not_invoked" in g_ret.result["cells"][0]["flags"]
    assert g_ret.result["cells"][0]["evidence_level"] == "self_reported"

    # NC 2: Re-execution raises a different exception -> fails!
    monkeypatch.setenv("TEST_REJECT_MODE", "type_error")
    g_exc = grade_parity_record(dp, parity_store=store, catalog_dir=cat, verify=True, reexecute=True)
    assert g_exc.verified is False
    assert g_exc.result["cells"][0]["verdict"] == "inconclusive"
    assert "side_not_invoked" in g_exc.result["cells"][0]["flags"]
    assert g_exc.result["cells"][0]["evidence_level"] == "self_reported"
