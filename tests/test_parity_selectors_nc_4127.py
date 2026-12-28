"""Tests for Slice 1 (#4127): canonical cell selectors, negative_control.expect_cells, G23/G26/portable/audit."""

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
from bathos.errors import ParityVerifyError
from bathos.observations import create_observation
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import register_discrepancies
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import compute_cell_id, validate_declaration
from bathos.parity.selectors import (
    SelectorEmptyMatchError,
    SelectorSchemaError,
    resolve_cell_selector,
)
from bathos.parity.store import ParityStore
from bathos.parity.supersede import supersede_parity_runs
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    without_declared_frameworks,
)
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    seed_scaffold_judgements,
)
from tests._parity_registry_seed import seed_default_test_registry

_IMPL_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_REF_COMMIT = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"

_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-runner-independent",
    "model": "claude-model-x",
    "session_id": "sess-nc-4127",
    "dispatch_id": "dsp_9999000011112222",
    "agent_id": "agt-nc-4127",
}
_ACTOR_JUDGE: dict[str, Any] = {
    "kind": "agent",
    "name": "judge-4127",
    "model": "claude-model-x",
    "session_id": "sess-judge-4127",
    "dispatch_id": "dsp_1111222233334444",
    "agent_id": "agt-judge-4127",
}
_ACTOR_RUNNER: dict[str, Any] = {
    "kind": "agent",
    "name": "runner-4127",
    "model": "claude-model-x",
    "session_id": "sess-runner-4127",
    "dispatch_id": "dsp_5555666677778888",
    "agent_id": "agt-runner-4127",
}


@pytest.fixture(autouse=True)
def _freeze_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "s207@example.com"], repo)
    _git(["config", "user.name", "S207 Test"], repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "impl.py").write_text("def run(): return 1\n", encoding="utf-8")
    _git(["add", "."], repo)
    _git(["commit", "--no-verify", "-q", "-m", "init"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _store_ref_only_loaded(store: Path, run_id: str) -> None:
    rows = [{"module": "upstream_ref.core", "path": "/opt/upstream/core.py", "sha256": "9" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={
            "schema": MERGED_SCHEMA,
            "coverage": "exit_hook_only",
            "seed_reads": "not_counted",
            "processes": [{"pid": 1, "token": "t", "chain": "absent", "module_count": 1}],
            "unreadable_records": 0,
            "modules": rows,
            "code_keys": file_hash_code_keys(rows, ["upstream_ref"]),
        },
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )


def _seed_cell_ev(
    store_dir: Path,
    *,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours: np.ndarray,
    ref: np.ndarray,
    env_sha: str,
) -> None:
    st = ParityStore(store_dir)
    in_sha = put_input_bytes(st, f"in-{cell_id}".encode()).sha256
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": [in_sha], "reference": [in_sha]},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )


def _write_completed_run(
    cat: Path,
    decl_path: Path,
    run_id: str,
    *,
    ts: datetime,
    env_sha: str | None = None,
    git_hash: str = "0" * 40,
    metadata: dict[str, Any] | None = None,
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run test.py",
            argv=["bth", "run", "test.py"],
            git_hash=git_hash,
            git_branch="main",
            git_dirty=False,
            env_blob_sha256=env_sha,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=ts,
            metadata=json.dumps(metadata, sort_keys=True) if metadata else None,
        ),
        cat,
    )


def _multi_pair_decl_toml(
    record_id: str,
    *,
    nc_block: str,
    pairs: tuple[str, ...] = ("A-A", "A-N", "H-H", "L-W"),
    mode: str = "confirmatory",
    extra_top: str = "",
    cell_extras: dict[str, str] | None = None,
) -> str:
    cells_toml = []
    for p in pairs:
        extra_c = (cell_extras or {}).get(p, "")
        cells_toml.append(
            f"""[[cell_plan]]
use_id = "u-bit"
component_id = "model"
knob_setting = {{}}
axis_value = {{ pair = "{p}" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
{extra_c}
"""
        )
    return without_declared_frameworks(
        f"""[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "kernel"
instrumentation = "black_box"
mode = "{mode}"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false
{extra_top}

[implementation]
name = "aminx"
repo = "https://github.com/bathos-tests/aminx"
licence = "MIT"
third_party = false

[[reference]]
id = "upstream-ref"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}" }}
licence = "MIT"

[registry]
registry_id = "{TEST_REGISTRY_ID}"
drift_status_max_age_days = 30

[[use]]
id = "u-bit"
purpose = "bitwise matrix entry"
output_type = "scores"
quantity = "scores"
parity_kind = "bitwise"
metric = {{ id = "bitwise", impl = "bathos.parity.metrics:compare_bitwise" }}
{nc_block}
judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"
precedent = {{ followed = [], departure_reason = "first" }}

[[tolerance]]
id = "tol-0"
dtype = "float32"
applies_to = ["model"]
atol = 1e-5
rtol = 1e-5
basis = "owner_stated"
judgement_id = "{SCAFFOLD_TOLERANCE_JUDGEMENT}"

{"".join(cells_toml)}

[environment]
pool_critical = ["x64_enabled", "xla_flags", "device_kind", "platform", "git_sha", "torch_deterministic_algorithms", "torch_tf32", "torch_default_dtype", "python_version", "jax_version", "jaxlib_version", "torch_version", "cuda_version", "cudnn_version", "driver_version"]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
"""
    )


def test_selectors_canonical_matching_typos_and_errors() -> None:
    cells = [
        {
            "component_id": "model",
            "use_id": "u1",
            "knob_setting": {"k": 1},
            "axis_value": {"pair": "A-N", "flag": True},
            "data_tier": "toy",
            "pairing": "fixture",
        },
        {
            "component_id": "model",
            "use_id": "u1",
            "knob_setting": {"k": True},
            "axis_value": {"pair": "A-N", "flag": 1},
            "data_tier": "toy",
            "pairing": "fixture",
        },
        {
            "component_id": "model",
            "use_id": "u1",
            "knob_setting": {"k": 1},
            "axis_value": {"pair": "H-H"},
            "data_tier": "toy",
            "pairing": "fixture",
        },
    ]
    cid0 = compute_cell_id("model", "u1", {"k": 1}, {"pair": "A-N", "flag": True}, "toy", "fixture")
    cid1 = compute_cell_id("model", "u1", {"k": True}, {"pair": "A-N", "flag": 1}, "toy", "fixture")
    cid2 = compute_cell_id("model", "u1", {"k": 1}, {"pair": "H-H"}, "toy", "fixture")

    # Exact key-set & type equality (1 != True!)
    assert resolve_cell_selector(
        {"knob_setting": {"k": 1}, "axis_value": {"pair": "A-N", "flag": True}}, cells
    ) == [cid0]
    assert resolve_cell_selector(
        {"knob_setting": {"k": True}, "axis_value": {"pair": "A-N", "flag": 1}}, cells
    ) == [cid1]
    assert resolve_cell_selector({"use_id": "u1", "axis_values": [{"pair": "H-H"}]}, cells) == [
        cid2
    ]

    # Partial key-set on axis_value does NOT match {pair, flag}
    with pytest.raises(SelectorEmptyMatchError):
        resolve_cell_selector({"axis_value": {"pair": "A-N"}}, cells)

    # Typo / unknown / forbidden keys
    with pytest.raises(SelectorSchemaError, match="predicted_cells"):
        resolve_cell_selector({"affected_cells": ["x"]}, cells)
    with pytest.raises(SelectorSchemaError, match="cell_ids"):
        resolve_cell_selector({"cell_id": cid0}, cells)
    with pytest.raises(SelectorSchemaError, match="use_id"):
        resolve_cell_selector({"use_ids": ["u1"]}, cells)
    with pytest.raises(SelectorSchemaError, match="baseline_status"):
        resolve_cell_selector({"use_id": "u1", "baseline_status": "pass"}, cells)
    with pytest.raises(SelectorSchemaError, match="domain_scope"):
        resolve_cell_selector(
            {"use_id": "u1", "domain_scope": "agreeing_only"}, cells, allow_domain_scope=False
        )
    assert resolve_cell_selector(
        {"use_id": "u1", "domain_scope": "agreeing_only"}, cells, allow_domain_scope=True
    ) == sorted([cid0, cid1, cid2])

    # XOR axis_value / axis_values
    with pytest.raises(SelectorSchemaError, match="combine"):
        resolve_cell_selector(
            {"axis_value": {"pair": "H-H"}, "axis_values": [{"pair": "H-H"}]}, cells
        )


def test_schema_validates_expect_cells() -> None:
    good = tomllib.loads(
        _multi_pair_decl_toml(
            "rec-4127-schema-ok",
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-N" }, { pair = "H-H" }] }], '
                'expect_cells_mode = "exact", domain_scope = "agreeing_only" }'
            ),
        )
    )
    assert not [i for i in validate_declaration(good) if "expect_cells" in i.path]

    bad_empty = tomllib.loads(
        _multi_pair_decl_toml(
            "rec-4127-schema-bad",
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "NOPE" }] }] }'
            ),
        )
    )
    issues = validate_declaration(bad_empty)
    assert any(i.code == "G01_SELECTOR_INVALID" and "expect_cells" in i.path for i in issues)


def test_g23_expect_cells_anti_self_report_incomplete_domain_and_post_g21_ordering(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4127-g23.parity.bth.toml"
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-g23",
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-N" }, { pair = "H-H" }] }], '
                'expect_cells_mode = "exact", domain_scope = "agreeing_only" }'
            ),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    decl = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    cids = {
        pc["axis_value"]["pair"]: compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        for pc in decl["cell_plan"]
    }

    ev_ts = LEDGER_CLOCK + timedelta(minutes=5)
    _write_completed_run(cat_dir, decl_p, "run-ev-1", ts=ev_ts, env_sha=env_sha, git_hash=git_sha)

    # Baseline: A-A, A-N, H-H, L-W all pass
    for pair, cid in cids.items():
        arr = np.array([1.0, 2.0], dtype=np.float32)
        _seed_cell_ev(
            store_dir,
            record_id="rec-4127-g23",
            cell_id=cid,
            run_id="run-ev-1",
            ours=arr,
            ref=arr,
            env_sha=env_sha,
        )

    # 1. Anti-self-report: caller claims failed=True on A-N/H-H in cell_specs, but raw arrays are equal -> FAIL G23!
    nc_ts = LEDGER_CLOCK + timedelta(minutes=6)
    _write_completed_run(cat_dir, decl_p, "nc-lie-1", ts=nc_ts, env_sha=env_sha, git_hash=git_sha)
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    cell_arrays_lie = {cid: {"ours": eq_arr, "ref": eq_arr} for cid in cids.values()}
    fake_specs = [
        {
            "cell_id": cid,
            "failed": pair in ("A-N", "H-H"),
            "compared_calls": matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
        }
        for pair, cid in cids.items()
    ]
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-g23",
        use_id="u-bit",
        run_id="nc-lie-1",
        actor=_ACTOR_NC,
        cell_arrays=cell_arrays_lie,
        cell_specs=fake_specs,
    )
    res_lie = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_lie.json"
    )
    assert all(c["verdict"] == "inconclusive" for c in res_lie.result["cells"])
    assert all("nc_expect_cells_mismatch" in c["flags"] for c in res_lie.result["cells"])

    # 2. Incomplete domain: omit L-W from tested_cell_ids -> nc_incomplete_domain
    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-inc-2",
        ts=nc_ts + timedelta(minutes=1),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    diff_arr = np.array([9.0, 9.0], dtype=np.float32)
    partial_cids = {k: v for k, v in cids.items() if k != "L-W"}
    cell_arrays_partial = {
        cid: {"ours": diff_arr if pair in ("A-N", "H-H") else eq_arr, "ref": eq_arr}
        for pair, cid in partial_cids.items()
    }
    specs_partial = [
        {
            "cell_id": cid,
            "compared_calls": matching_both_sides(
                {"scores": diff_arr if pair in ("A-N", "H-H") else eq_arr}, {"scores": eq_arr}
            ),
        }
        for pair, cid in partial_cids.items()
    ]
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-g23",
        use_id="u-bit",
        run_id="nc-inc-2",
        actor=_ACTOR_NC,
        cell_arrays=cell_arrays_partial,
        cell_specs=specs_partial,
    )
    res_inc = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_inc.json"
    )
    assert all("nc_incomplete_domain" in c["flags"] for c in res_inc.result["cells"])

    # 3. Complete domain & exact match -> PASS!
    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-ok-3",
        ts=nc_ts + timedelta(minutes=2),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    cell_arrays_ok = {
        cid: {"ours": diff_arr if pair in ("A-N", "H-H") else eq_arr, "ref": eq_arr}
        for pair, cid in cids.items()
    }
    specs_ok = [
        {
            "cell_id": cid,
            "compared_calls": matching_both_sides(
                {"scores": diff_arr if pair in ("A-N", "H-H") else eq_arr}, {"scores": eq_arr}
            ),
        }
        for pair, cid in cids.items()
    ]
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-g23",
        use_id="u-bit",
        run_id="nc-ok-3",
        actor=_ACTOR_NC,
        cell_arrays=cell_arrays_ok,
        cell_specs=specs_ok,
    )
    res_ok = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_ok.json"
    )
    assert all(c["verdict"] == "pass" for c in res_ok.result["cells"])
    assert res_ok.result["grade_inputs"]["nc_run_ids_by_use"] == {"u-bit": ["nc-ok-3"]}
    grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_ok.json",
        verify=True,
    )


def test_g23_never_skips_agreeing_only_when_all_fail_and_downgrades_declared_deviation(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4127-allfail.parity.bth.toml"
    # Include a normal passing cell on a second use u-ok so code_defect has a normal_cell_id while ALL u-bit cells fail/deviate
    base_toml = _multi_pair_decl_toml(
        "rec-4127-allfail",
        pairs=("A-A", "A-N"),
        nc_block=(
            'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
            'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-A" }] }], '
            'expect_cells_mode = "exact", domain_scope = "agreeing_only" }'
        ),
        cell_extras={
            "A-A": 'incompatibility = { class = "reference_defect", behaviour = "corrected", discrepancy_id = "DISC-1" }\ndiscrepancy_id = "DISC-1"',
            "A-N": 'incompatibility = { class = "reference_defect", behaviour = "corrected", discrepancy_id = "DISC-1" }\ndiscrepancy_id = "DISC-1"',
        },
    )
    extra_use_toml = f"""
[[use]]
id = "u-ok"
purpose = "control passing use"
output_type = "scores"
quantity = "scores"
parity_kind = "bitwise"
metric = {{ id = "bitwise", impl = "bathos.parity.metrics:compare_bitwise" }}
negative_control = {{ kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail" }}
judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"
precedent = {{ followed = [], departure_reason = "first" }}

[[cell_plan]]
use_id = "u-ok"
component_id = "model"
knob_setting = {{}}
axis_value = {{ pair = "OK" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
"""
    decl_p.write_text(base_toml + extra_use_toml, encoding="utf-8")
    ok_cid = compute_cell_id("model", "u-ok", {}, {"pair": "OK"}, "toy", "fixture")
    disc_p = repo / "rec-4127-allfail.discrepancies.bth.toml"
    disc_p.write_text(
        f"""[[discrepancy]]
id = "DISC-1"
topic = "Threshold rounding"
kind = "code_defect"
we_follow = "upstream-ref"
evidence = ["reproduction:run-repro-1", "our_test:run-test-1"]
normal_cell_ids = ["{ok_cid}"]
""",
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    register_discrepancies(
        disc_p, record_id="rec-4127-allfail", parity_store=store_dir, decl_path=decl_p
    )

    decl = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    cids = {
        pc["axis_value"]["pair"]: compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        for pc in decl["cell_plan"]
        if pc["use_id"] == "u-bit"
    }
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-repro-1",
        ts=LEDGER_CLOCK + timedelta(minutes=2),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-test-1",
        ts=LEDGER_CLOCK + timedelta(minutes=3),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-ev-1",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )

    o_arr = np.array([2.0, 3.0], dtype=np.float32)
    r_arr = np.array([1.0, 2.0], dtype=np.float32)
    for cid in cids.values():
        _seed_cell_ev(
            store_dir,
            record_id="rec-4127-allfail",
            cell_id=cid,
            run_id="run-ev-1",
            ours=o_arr,
            ref=r_arr,
            env_sha=env_sha,
        )
    _seed_cell_ev(
        store_dir,
        record_id="rec-4127-allfail",
        cell_id=ok_cid,
        run_id="run-ev-1",
        ours=r_arr,
        ref=r_arr,
        env_sha=env_sha,
    )
    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-ok-extra",
        ts=LEDGER_CLOCK + timedelta(minutes=6),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-allfail",
        use_id="u-ok",
        run_id="nc-ok-extra",
        actor=_ACTOR_NC,
        ours_arrays={"scores": o_arr},
        reference_arrays={"scores": r_arr},
        compared_calls=matching_both_sides({"scores": o_arr}, {"scores": r_arr}),
    )

    # Both u-bit cells become declared_deviation in G21 (zero passing cells -> D is empty under agreeing_only)
    # G23 must NOT skip! It must emit nc_empty_domain & nc_expect_includes_baseline_fail AND downgrade declared_deviation -> inconclusive!
    res = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_allfail.json",
    )
    ubit_cells = [c for c in res.result["cells"] if c["use_id"] == "u-bit"]
    assert len(ubit_cells) == 2
    for c in ubit_cells:
        assert c["verdict"] == "inconclusive", f"got cell={c}"
        assert "nc_empty_domain" in c["flags"]
        assert "nc_expect_includes_baseline_fail" in c["flags"]
        assert "use_not_discriminated" in c["flags"]


def test_nc_tighten_amendment_dual_display_portable_and_audit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4127-am.parity.bth.toml"
    # v1: legacy NC without expect_cells
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-am",
            pairs=("A-A", "A-N"),
            nc_block='negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail" }',
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    decl_v1 = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    cids = {
        pc["axis_value"]["pair"]: compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        for pc in decl_v1["cell_plan"]
    }

    _write_completed_run(
        cat_dir,
        decl_p,
        "run-ev-v1",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    for cid in cids.values():
        _seed_cell_ev(
            store_dir,
            record_id="rec-4127-am",
            cell_id=cid,
            run_id="run-ev-v1",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env_sha,
        )

    # NC v1 run
    nc1_ts = LEDGER_CLOCK + timedelta(minutes=6)
    _write_completed_run(cat_dir, decl_p, "nc-v1", ts=nc1_ts, env_sha=env_sha, git_hash=git_sha)
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-am",
        use_id="u-bit",
        run_id="nc-v1",
        actor=_ACTOR_NC,
        ours_arrays={"scores": diff_arr},
        reference_arrays={"scores": eq_arr},
        compared_calls=matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
    )

    res_p = tmp_path / "res_am.json"
    g1 = grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)
    assert all(c["verdict"] == "pass" for c in g1.result["cells"])

    # Amend v2: tighten NC by adding expect_cells (Route NC-Tighten)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=10))
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-obs-am",
        ts=LEDGER_CLOCK + timedelta(minutes=9),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _store_ref_only_loaded(store_dir, "run-obs-am")
    obs_am = create_observation(
        run_id="run-obs-am",
        text="NC tightening observation",
        bears_on="use:u-bit.negative_control",
        catalog_dir=cat_dir,
        project_root=repo,
    )
    append_judgement(
        store_dir,
        {
            "id": "jdg_4127000000000001",
            "step": "amend",
            "subject": "record:rec-4127-am/use:u-bit.negative_control",
            "choice": "Add expect_cells for A-N",
            "rationale": "Pin exact NC failing pair A-N after baseline.",
            "why_original_wrong": "Legacy NC checked aggregate failure only.",
            "alternatives": [{"option": "keep aggregate NC", "why_set_aside": "less diagnostic"}],
            "observed": [obs_am.id],
            "evidence": [{"observation_id": obs_am.id, "bears_on": ["use:u-bit.negative_control"]}],
            "actor": _ACTOR_JUDGE,
            "created_at": (LEDGER_CLOCK + timedelta(minutes=10)).isoformat(),
        },
    )
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-am",
            pairs=("A-A", "A-N"),
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-N" }] }] }'
            ),
            extra_top='[amendment]\nphase = "post_results"\njudgement_id = "jdg_4127000000000001"',
        ),
        encoding="utf-8",
    )
    amend_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir)

    # New evidence run under v2 + new NC re-run stamped >= amendment_ts
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-ev-v2",
        ts=LEDGER_CLOCK + timedelta(minutes=11),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    for cid in cids.values():
        _seed_cell_ev(
            store_dir,
            record_id="rec-4127-am",
            cell_id=cid,
            run_id="run-ev-v2",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env_sha,
        )

    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-v2",
        ts=LEDGER_CLOCK + timedelta(minutes=12),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-am",
        use_id="u-bit",
        run_id="nc-v2",
        actor=_ACTOR_NC,
        cell_arrays={
            cids["A-A"]: {"ours": eq_arr, "ref": eq_arr},
            cids["A-N"]: {"ours": diff_arr, "ref": eq_arr},
        },
        cell_specs=[
            {
                "cell_id": cids["A-A"],
                "compared_calls": matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
            },
            {
                "cell_id": cids["A-N"],
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            },
        ],
    )

    # Test dual_display_result uses immutable nc-v1 snapshot before superseding run-ev-v1
    g_dual = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_dual_check.json",
    )
    assert g_dual.result["grade_inputs"]["first_nc_run_ids_by_use"] == {"u-bit": ["nc-v1"]}
    assert g_dual.result["dual_display_result"] is not None
    assert g_dual.result["dual_display_result"]["cell_counts"]["passing"] == 2

    # Supersede run-ev-v1 -> run-ev-v2 cleanly for final grade, verify, portable, and audit
    supersede_parity_runs(
        decl_path=decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        project_root=repo,
        apply=True,
        from_runs=["run-ev-v1"],
        to_run="run-ev-v2",
        reason="Re-run evidence after NC tightening",
    )
    g2 = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=res_p,
    )
    assert g2.result["grade_inputs"]["nc_run_ids_by_use"] == {"u-bit": ["nc-v2"]}
    assert g2.result["grade_inputs"]["first_nc_run_ids_by_use"] == {"u-bit": ["nc-v1"]}
    assert g2.result["dual_display_result"] is not None
    nc_am = [a for a in g2.result["amendments"] if a["kind"] == "negative_control"]
    assert len(nc_am) == 1
    assert nc_am[0]["route"] == "NC-Tighten"
    assert nc_am[0]["status"] == "cleared"

    # Replay verify passes
    grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=res_p,
        verify=True,
    )

    # Portable export/import preserves both nc_run_ids_by_use & first_nc_run_ids_by_use and passes --verify
    rep_p = tmp_path / "rep_am.json"
    build_parity_report(
        res_p,
        decl_path=decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=rep_p,
    )
    tar_p = tmp_path / "rec-4127-am.tar"
    export_portable_record(
        rep_p,
        tar_p,
        result_path=res_p,
        decl_path=decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
    )
    imp = import_portable_record(
        tar_p, parity_store=tmp_path / "imp_store", out_dir=tmp_path / "imp_out"
    )
    assert imp["verified"] is True
    assert imp["result_verified"] is True

    # Audit passes even with an unrelated extra historical snapshot file in negative_controls/
    extra_hist = store_dir / "negative_controls" / "rec-4127-am" / "u-bit.nc-old-unrelated.json"
    extra_hist.write_text(
        '{"nc_run_id":"nc-old-unrelated","run_id":"nc-old-unrelated"}', encoding="utf-8"
    )
    known_dispatches = {"dsp_a1b2c3d4e5f60001", _ACTOR_JUDGE["dispatch_id"]}
    audit_res = audit_parity_record(
        "rec-4127-am",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        known_dispatch_ids=known_dispatches,
        track_run=False,
    )
    assert audit_res["ok"] is True, audit_res["breaks"]

    # Corrupting pinned first_nc_run_ids_by_use snapshot triggers NC_EVIDENCE_UNVERIFIED break
    snap_v1 = store_dir / "negative_controls" / "rec-4127-am" / "u-bit.nc-v1.json"
    original = snap_v1.read_bytes()
    snap_v1.chmod(0o644)
    snap_v1.write_bytes(original.replace(b'"actor"', b'"edited": 1, "actor"'))
    assert snap_v1.read_bytes() != original
    with pytest.raises(ParityVerifyError, match="u-bit.nc-v1.json is not the one"):
        grade_parity_record(
            decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p, verify=True
        )
    snap_v1.unlink()
    audit_bad = audit_parity_record(
        "rec-4127-am",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        known_dispatch_ids=known_dispatches,
        track_run=False,
    )
    assert audit_bad["ok"] is False
    assert any(b["code"] == "NC_EVIDENCE_UNVERIFIED" for b in audit_bad["breaks"])


def test_nc_weakening_classifies_route_p(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4127-rp.parity.bth.toml"
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-rp",
            pairs=("A-A", "A-N"),
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-N" }] }], expect_cells_mode = "exact" }'
            ),
            extra_top=(
                '[holdout]\npool = ["'
                + ("a" * 64)
                + '", "'
                + ("b" * 64)
                + '"]\npermutation = "perm-1"\nfloor = 1\n'
            ),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    decl_v1 = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    cids = {
        pc["axis_value"]["pair"]: compute_cell_id(
            pc["component_id"],
            pc["use_id"],
            pc["knob_setting"],
            pc["axis_value"],
            pc["data_tier"],
            pc["pairing"],
        )
        for pc in decl_v1["cell_plan"]
    }
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-ev-1",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    for cid in cids.values():
        _seed_cell_ev(
            store_dir,
            record_id="rec-4127-rp",
            cell_id=cid,
            run_id="run-ev-1",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env_sha,
        )
    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-v1",
        ts=LEDGER_CLOCK + timedelta(minutes=6),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-rp",
        use_id="u-bit",
        run_id="nc-v1",
        actor=_ACTOR_NC,
        cell_arrays={
            cids["A-A"]: {"ours": eq_arr, "ref": eq_arr},
            cids["A-N"]: {"ours": diff_arr, "ref": eq_arr},
        },
        cell_specs=[
            {
                "cell_id": cids["A-A"],
                "compared_calls": matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
            },
            {
                "cell_id": cids["A-N"],
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            },
        ],
    )
    res_p = tmp_path / "res_rp.json"
    grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)

    # Amend v2: mutate target cell A-N -> A-A (Route P!)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=10))
    _write_completed_run(
        cat_dir,
        decl_p,
        "run-obs-1",
        ts=LEDGER_CLOCK + timedelta(minutes=9),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _store_ref_only_loaded(store_dir, "run-obs-1")
    obs = create_observation(
        run_id="run-obs-1",
        text="Reference check for A-A",
        bears_on="use:u-bit.negative_control",
        catalog_dir=cat_dir,
        project_root=repo,
    )
    append_judgement(
        store_dir,
        {
            "id": "jdg_4127000000000002",
            "step": "amend",
            "subject": "record:rec-4127-rp/use:u-bit.negative_control",
            "choice": "Change NC target to A-A",
            "rationale": "Target pair updated after reference re-check.",
            "why_original_wrong": "A-N was unaffected by threshold shift.",
            "alternatives": [{"option": "keep A-N", "why_set_aside": "wrong pair"}],
            "observed": [obs.id],
            "evidence": [{"observation_id": obs.id, "bears_on": ["use:u-bit.negative_control"]}],
            "actor": _ACTOR_JUDGE,
            "created_at": (LEDGER_CLOCK + timedelta(minutes=10)).isoformat(),
        },
    )
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-rp",
            pairs=("A-A", "A-N"),
            nc_block=(
                'negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail", '
                'expect_cells = [{ use_id = "u-bit", axis_values = [{ pair = "A-A" }] }], expect_cells_mode = "exact" }'
            ),
            extra_top=(
                '[holdout]\npool = ["'
                + ("a" * 64)
                + '", "'
                + ("b" * 64)
                + '"]\npermutation = "perm-1"\nfloor = 1\n'
                '[amendment]\nphase = "post_results"\njudgement_id = "jdg_4127000000000002"'
            ),
        ),
        encoding="utf-8",
    )
    amend_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir)

    # Without Route P confirmation + NC re-run, Route P stays uncleared
    g_un = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p
    )
    nc_am = [a for a in g_un.result["amendments"] if a["kind"] == "negative_control"]
    assert len(nc_am) == 1
    assert nc_am[0]["route"] == "P"
    assert nc_am[0]["status"] == "uncleared"


def test_record_audit_rejects_truncated_nc_arrays_npz(tmp_path: Path) -> None:
    from bathos.parity.record_audit import audit_parity_record

    repo = tmp_path / "repo_nc_trunc"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store_nc_trunc"
    cat_dir = tmp_path / "cat_nc_trunc"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)
    decl_p = repo / "rec-4127-trunc.parity.bth.toml"
    decl_p.write_text(
        _multi_pair_decl_toml(
            "rec-4127-trunc",
            pairs=("A-A",),
            nc_block='negative_control = { kind = "threshold_shift", impl = "nc.py::m@abc", expect = "fail" }',
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cid = compute_cell_id("model", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")
    t_ev = LEDGER_CLOCK + timedelta(minutes=2)
    _write_completed_run(cat_dir, decl_p, "run-ev", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    st = ParityStore(store_dir)
    in_sha = put_input_bytes(st, b"in-aa").sha256
    write_cell_evidence(
        store=store_dir,
        record_id="rec-4127-trunc",
        cell_id=cid,
        run_id="run-ev",
        ours_arrays={"scores": eq_arr},
        reference_arrays={"scores": eq_arr},
        input_sha256={"ours": [in_sha], "reference": [in_sha]},
        compared_calls=matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    _write_completed_run(
        cat_dir,
        decl_p,
        "nc-run-1",
        ts=t_ev + timedelta(seconds=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4127-trunc",
        use_id="u-bit",
        run_id="nc-run-1",
        actor=_ACTOR_NC,
        cell_arrays={cid: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cid,
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )
    res_p = tmp_path / "res_trunc.json"
    grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)

    # Corrupt/truncate the .arrays.npz file — _decode_nc_npz returns None and audit MUST fail closed!
    npz_file = store_dir / "negative_controls" / "rec-4127-trunc" / "u-bit.arrays.npz"
    npz_file.write_bytes(b"PK\x03\x04truncated")
    aud = audit_parity_record(
        "rec-4127-trunc",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        known_dispatch_ids={_ACTOR_RUNNER["dispatch_id"], _ACTOR_NC["dispatch_id"]},
        track_run=False,
    )
    assert aud["ok"] is False
    assert any(b["code"] == "NC_EVIDENCE_UNVERIFIED" for b in aud["breaks"])
