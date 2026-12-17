"""Tests for Slice 4 (#7096): reference_settings guard, track_node_graph pins, stage outcomes, seed-scatter gate & parity_setting blast radius."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.blast_radius import assess_blast_radius, flag_blast_radius
from bathos.catalog import init_catalog, write_run
from bathos.errors import RESOLUTION_HINTS, BathosErrorCode
from bathos.linter import check_single_seed_contrast_scatter, lint_project
from bathos.parity.attribution import write_ablation_evidence
from bathos.parity.blast_radius_overlay import (
    install_blast_radius_overlay,
    uninstall_blast_radius_overlay,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import register_discrepancies
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.pins import assess_record_staleness, query_cell_blast_radius_flags
from bathos.parity.schema import compute_cell_id, validate_declaration
from bathos.parity.store import ParityStore
from bathos.runner import _evaluate_sidecar_outcome_with_metadata
from bathos.schema import Run
from bathos.sidecar import evaluate_outcome, parse_sidecar
from bathos.validate import validate_sidecar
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

_REF_COMMIT = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
_SPEC_SHA = hashlib.sha256(b"henikoff-1992-pnas").hexdigest()

_ACTOR_RUNNER: dict[str, Any] = {
    "kind": "agent",
    "name": "runner-7096",
    "model": "claude-model-x",
    "session_id": "sess-runner-7096",
    "dispatch_id": "dsp_7096000011112222",
    "agent_id": "agt-runner-7096",
}
_ACTOR_JUDGE: dict[str, Any] = {
    "kind": "agent",
    "name": "judge-7096",
    "model": "claude-model-x",
    "session_id": "sess-judge-7096",
    "dispatch_id": "dsp_7096999988887777",
    "agent_id": "agt-judge-7096",
}
_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-7096",
    "model": "claude-model-x",
    "session_id": "sess-nc-7096",
    "dispatch_id": "dsp_nc709600001111",
    "agent_id": "agt-nc-7096",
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
    _git(["init"], cwd=repo)
    _git(["config", "user.email", "test@example.com"], cwd=repo)
    _git(["config", "user.name", "Test"], cwd=repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "ours.py").write_text("def score(x):\n    return x\n", encoding="utf-8")
    (repo / "scripts").mkdir(exist_ok=True)
    for nm in ("ev.py", "nc.py", "arm1.py"):
        (repo / "scripts" / nm).write_text("pass\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "init"], cwd=repo)
    return _git(["rev-parse", "HEAD"], cwd=repo)


def _seed_auth(store_dir: Path, record_id: str, jid: str) -> str:
    append_judgement(
        store_dir,
        {
            "id": jid,
            "step": "select_authoritative_source",
            "subject": f"record:{record_id}/reference:ref-c",
            "choice": "ref-c",
            "rationale": "Comparator reference is authoritative.",
            "wrong_if": "upstream deviates",
            "alternatives": [{"option": "spec-p", "why_set_aside": "paper omits details"}],
            "actor": _ACTOR_RUNNER,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
    )
    return jid


def _write_run(
    cat_dir: Path,
    decl_p: Path,
    run_id: str,
    *,
    ts: Any,
    env_sha: str,
    git_hash: str,
    script_rel: str = "scripts/ev.py",
) -> None:
    decl_sha = hashlib.sha256(decl_p.read_bytes()).hexdigest()
    meta = {
        "env_blob_sha256": env_sha,
        "git_sha": git_hash,
        "dispatch_id": _ACTOR_RUNNER["dispatch_id"],
        "agent_id": _ACTOR_RUNNER["agent_id"],
        "session_id": _ACTOR_RUNNER["session_id"],
        "actor": _ACTOR_RUNNER,
    }
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command=f"bth run {script_rel}",
            argv=["bth", "run", script_rel],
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
            metadata=json.dumps(meta, sort_keys=True),
        ),
        cat_dir,
    )


def _base_decl_toml(
    record_id: str,
    *,
    auth_jid: str,
    extra_sections: str = "",
    comp_block: str = "",
    cell_comp: str = "model",
    extra_cell_lines: str = "",
) -> str:
    return without_declared_frameworks(
        f"""[parity]
schema_version = "1.0.0"
record_id = "{record_id}"
prong = "reimplementation"
layer_under_test = "kernel"
instrumentation = "black_box"
mode = "confirmatory"
strictness = "inconclusive_blocks"
badge_min_tier = "toy"
prior_runs = []
control = false

[implementation]
name = "aminx"
repo = "https://github.com/bathos-tests/aminx"
licence = "MIT"
third_party = false

[[reference]]
id = "ref-c"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}" }}
licence = "MIT"

[[reference]]
id = "spec-p"
role = "specification"
kind = "paper"
identity = {{ citation = "Henikoff 1992 PNAS", doi = "10.1073/pnas.89.22.10915", sha256 = "{_SPEC_SHA}" }}
licence = "CC-BY-4.0"

[reference_set]
authoritative = "ref-c"
authority_judgement = "{auth_jid}"

[registry]
registry_id = "{TEST_REGISTRY_ID}"
drift_status_max_age_days = 30

{comp_block}

[[use]]
id = "u-bit"
purpose = "bitwise matrix entry"
output_type = "scores"
quantity = "scores"
parity_kind = "bitwise"
metric = {{ id = "bitwise", impl = "bathos.parity.metrics:compare_bitwise" }}
negative_control = {{ kind = "threshold_shift", impl = "scripts/nc.py::nc@abc", expect = "fail" }}
judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"
precedent = {{ followed = [], departure_reason = "first" }}

[[tolerance]]
id = "tol-0"
dtype = "float32"
applies_to = ["{cell_comp}"]
atol = 1e-5
rtol = 1e-5
basis = "owner_stated"
judgement_id = "{SCAFFOLD_TOLERANCE_JUDGEMENT}"

[[cell_plan]]
use_id = "u-bit"
component_id = "{cell_comp}"
knob_setting = {{}}
axis_value = {{ pair = "A-A" }}
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
{extra_cell_lines}

{extra_sections}

[environment]
pool_critical = ["x64_enabled", "xla_flags", "device_kind", "platform", "git_sha", "torch_deterministic_algorithms", "torch_tf32", "torch_default_dtype", "python_version", "jax_version", "jaxlib_version", "torch_version", "cuda_version", "cudnn_version", "driver_version"]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
"""
    )


def test_error_taxonomy_reference_settings_and_stochastic_use_schema() -> None:
    for code in (
        BathosErrorCode.SETTING_DEVIATION_UNDECLARED,
        BathosErrorCode.NODE_GRAPH_CHANGED,
        BathosErrorCode.GRAPH_KEY_UNAVAILABLE,
        BathosErrorCode.SINGLE_SEED_CONTRAST_UNSCATTERED,
    ):
        assert RESOLUTION_HINTS[code].strip()

    # Valid [reference_settings.*] passes validate_declaration
    ok_decl = tomllib.loads(
        _base_decl_toml(
            "rec-7096-schema",
            auth_jid="jdg_7096000000000001",
            extra_sections=(
                '[reference_settings.gap_penalty]\nformula = "affine"\n'
                "parameters = { open = -11, extend = -1 }\nclip = true\n"
            ),
        )
    )
    assert not [i for i in validate_declaration(ok_decl) if "reference_settings" in i.path]

    # Bad setting_sha256 fails
    bad_decl = json.loads(json.dumps(ok_decl))
    bad_decl["reference_settings"]["gap_penalty"]["setting_sha256"] = "not-hex"
    assert any("setting_sha256" in i.path for i in validate_declaration(bad_decl))

    # [[use]].stochastic = true requires interval or min_n >= 2
    st_decl = json.loads(json.dumps(ok_decl))
    st_decl["use"][0]["stochastic"] = True
    assert any("stochastic" in i.path for i in validate_declaration(st_decl))
    st_decl["use"][0]["min_n"] = 2
    assert not [i for i in validate_declaration(st_decl) if "stochastic" in i.path]


def test_p1_reference_settings_deviation_guard_g26_and_pins(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)
    auth_jid = _seed_auth(store_dir, "rec-7096-rs", "jdg_7096100000000001")

    decl_p = repo / "rec-7096-rs.parity.bth.toml"
    rs_base = (
        '[reference_settings.gap_penalty]\nformula = "affine"\n'
        "parameters = { open = -11, extend = -1 }\nclip = true\n"
    )
    decl_p.write_text(
        _base_decl_toml("rec-7096-rs", auth_jid=auth_jid, extra_sections=rs_base),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    decl_obj = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    cid_aa = compute_cell_id("model", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")

    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-1", ts=t1, env_sha=env_sha, git_hash=git_sha)
    st = ParityStore(store_dir)
    in_sha = put_input_bytes(st, b"in-aa").sha256
    write_cell_evidence(
        store=store_dir,
        record_id="rec-7096-rs",
        cell_id=cid_aa,
        run_id="run-1",
        ours_arrays={"scores": eq_arr},
        reference_arrays={"scores": eq_arr},
        input_sha256={"ours": [in_sha], "reference": [in_sha]},
        compared_calls=matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    _write_run(
        cat_dir,
        decl_p,
        "nc-1",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-7096-rs",
        use_id="u-bit",
        run_id="nc-1",
        actor=_ACTOR_NC,
        cell_arrays={cid_aa: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cid_aa,
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )

    res_p = tmp_path / "res_rs.json"
    g_base = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p
    )
    assert "gap_penalty" in g_base.result["pin_sets"]["reference_settings"]

    # Mutate [reference_settings.gap_penalty] WITHOUT linked [[discrepancy]] -> G26 & pins flag setting_deviation_undeclared!
    rs_mut = (
        '[reference_settings.gap_penalty]\nformula = "affine"\n'
        "parameters = { open = -10, extend = -1 }\nclip = true\n"
    )
    decl_p.write_text(
        _base_decl_toml("rec-7096-rs", auth_jid=auth_jid, extra_sections=rs_mut),
        encoding="utf-8",
    )
    set_ledger_clock(t1 + timedelta(minutes=1))
    declare_parity_record(decl_p, parity_store=store_dir)
    g_unlinked = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_rs_bad.json",
    )
    assert any(
        a["entry_id"] == "reference_settings.gap_penalty" and a["status"] == "uncleared"
        for a in g_unlinked.result["amendments"]
    )
    c_bad = g_unlinked.result["cells"][0]
    assert "setting_deviation_undeclared" in c_bad["flags"]
    assert c_bad["verdict"] == "fail"

    stale = assess_record_staleness(
        "rec-7096-rs",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        target_reference_settings={
            "gap_penalty": {
                "formula": "affine",
                "parameters": {"open": -10, "extend": -1},
                "clip": True,
            }
        },
        _declaration=decl_obj,
    )
    assert "setting_deviation_undeclared" in stale["reasons"]

    # Linking a [[discrepancy]] (kind = policy_difference, setting_id = gap_penalty) clears the setting guard!
    disc_p = repo / "rec-7096-rs.discrepancies.bth.toml"
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-GAP"
topic = "Gap open differs"
kind = "policy_difference"
we_follow = "neither"
reason = "Intentional -10 vs -11"
setting_id = "gap_penalty"
[discrepancy.format_citation]
source = "spec-p"
version = "1.0"
section = "3.1"
sha256 = "{_SPEC_SHA}"
""",
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    register_discrepancies(
        disc_p, record_id="rec-7096-rs", parity_store=store_dir, decl_path=decl_p
    )
    g_linked = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_rs_ok.json"
    )
    rs_ent = next(
        a
        for a in g_linked.result["amendments"]
        if a["entry_id"] == "reference_settings.gap_penalty"
    )
    assert rs_ent["status"] == "cleared"


def test_p4_track_node_graph_pins_unavailable_and_drift_clearing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)
    auth_jid = _seed_auth(store_dir, "rec-7096-ng", "jdg_7096200000000001")

    comp_block = (
        '[[component]]\nid = "align"\nparent = ""\nkind = "model"\n'
        'track_node_graph = true\nseam = { adapter = "bathos.stdlib", locator = "ours:align", inputs = ["seqs"], outputs = ["scores"] }\n'
    )
    decl_p = repo / "rec-7096-ng.parity.bth.toml"
    decl_p.write_text(
        _base_decl_toml("rec-7096-ng", auth_jid=auth_jid, comp_block=comp_block, cell_comp="align"),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cid_aa = compute_cell_id("align", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")

    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-fh", ts=t1, env_sha=env_sha, git_hash=git_sha)
    st = ParityStore(store_dir)
    in_sha = put_input_bytes(st, b"in-aa").sha256

    # 1. Fallback file_hash without coverage='graph_key' -> GRAPH_KEY_UNAVAILABLE fails closed!
    cc_fallback = matching_both_sides({"scores": eq_arr}, {"scores": eq_arr})
    cc_fallback[0]["code_key"] = {
        "coverage": "file_hash",
        "provider": "file_hash",
        "code_digest": "a" * 64,
    }
    write_cell_evidence(
        store=store_dir,
        record_id="rec-7096-ng",
        cell_id=cid_aa,
        run_id="run-fh",
        ours_arrays={"scores": eq_arr},
        reference_arrays={"scores": eq_arr},
        input_sha256={"ours": [in_sha], "reference": [in_sha]},
        compared_calls=cc_fallback,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    _write_run(
        cat_dir,
        decl_p,
        "nc-1",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-7096-ng",
        use_id="u-bit",
        run_id="nc-1",
        actor=_ACTOR_NC,
        cell_arrays={cid_aa: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cid_aa,
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )
    g_unavail = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_unavail.json",
    )
    assert "graph_key_unavailable" in g_unavail.result["cells"][0]["flags"]
    assert g_unavail.result["cells"][0]["verdict"] == "fail"

    # 2. Valid coverage='graph_key' pins stored sorted in ParityResult.pin_sets
    store2 = tmp_path / "store2"
    cat2 = tmp_path / "cat2"
    init_catalog(cat2)
    seed_default_test_registry(store2)
    seed_scaffold_judgements(store2)
    env2 = complete_reference_env_blob(store2)
    auth2 = _seed_auth(store2, "rec-7096-ng2", "jdg_7096200000000002")
    decl2 = repo / "rec-7096-ng2.parity.bth.toml"
    decl2.write_text(
        _base_decl_toml("rec-7096-ng2", auth_jid=auth2, comp_block=comp_block, cell_comp="align"),
        encoding="utf-8",
    )
    declare_parity_record(decl2, parity_store=store2)
    cid2 = compute_cell_id("align", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")
    _write_run(cat2, decl2, "run-gk1", ts=t1, env_sha=env2, git_hash=git_sha)
    st2 = ParityStore(store2)
    in2 = put_input_bytes(st2, b"in-aa").sha256

    def _gk_calls(dig_a: str, dig_b: str) -> list[dict[str, Any]]:
        cc = matching_both_sides({"scores": eq_arr}, {"scores": eq_arr})
        base_entry = dict(cc[0]["entry"])
        c_second = dict(cc[0])
        c_second["entry"] = {**base_entry, "qualname": "ours.beta"}
        c_second["code_key"] = {
            "coverage": "graph_key",
            "provider": "jax_graph",
            "status": "ok",
            "scope": {"backend": "cpu"},
            "code_digest": dig_b,
            "constants_digest": "c" * 64,
        }
        cc[0]["entry"] = {**base_entry, "qualname": "ours.zeta"}
        cc[0]["code_key"] = {
            "coverage": "graph_key",
            "provider": "jax_graph",
            "status": "ok",
            "scope": {"backend": "cpu"},
            "code_digest": dig_a,
        }
        return [cc[0], c_second, cc[1]]

    write_cell_evidence(
        store=store2,
        record_id="rec-7096-ng2",
        cell_id=cid2,
        run_id="run-gk1",
        ours_arrays={"scores": eq_arr},
        reference_arrays={"scores": eq_arr},
        input_sha256={"ours": [in2], "reference": [in2]},
        compared_calls=_gk_calls("1" * 64, "2" * 64),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env2,
    )
    _write_run(
        cat2,
        decl2,
        "nc-2",
        ts=t1 + timedelta(seconds=10),
        env_sha=env2,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    write_negative_control_evidence(
        store=store2,
        record_id="rec-7096-ng2",
        use_id="u-bit",
        run_id="nc-2",
        actor=_ACTOR_NC,
        cell_arrays={cid2: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cid2,
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )
    res2 = tmp_path / "res_gk1.json"
    g1 = grade_parity_record(decl2, parity_store=store2, catalog_dir=cat2, output_path=res2)
    ng_pins = g1.result["pin_sets"]["component_node_graph_pins"]["align"]
    assert [p["qualname"] for p in ng_pins] == ["ours.beta", "ours.zeta"]
    assert ng_pins[0]["constants_digest"] == "c" * 64

    # Staleness detects drift
    stale_ng = assess_record_staleness(
        "rec-7096-ng2",
        decl_path=decl2,
        result_path=res2,
        parity_store=store2,
        catalog_dir=cat2,
        target_node_graph_pins={
            "align": [
                {"qualname": "ours.beta", "scope": {"backend": "cpu"}, "code_digest": "9" * 64}
            ]
        },
    )
    assert "node_graph_changed" in stale_ng["reasons"]

    # New run with drifted graph key against baseline res2 raises NODE_GRAPH_CHANGED in G26, then clears via clean-refactor amend judgement!
    (store2 / "results").mkdir(parents=True, exist_ok=True)
    (store2 / "results" / "rec-7096-ng2.json").write_text(
        json.dumps(g1.result, indent=2, sort_keys=True), encoding="utf-8"
    )
    # Remove run-gk1 evidence and write run-gk2 with drifted graph pin
    for jp in (store2 / "evidence" / "rec-7096-ng2").rglob("run-gk1.json"):
        jp.unlink()
    _write_run(cat2, decl2, "run-gk2", ts=t1 + timedelta(minutes=2), env_sha=env2, git_hash=git_sha)
    write_cell_evidence(
        store=store2,
        record_id="rec-7096-ng2",
        cell_id=cid2,
        run_id="run-gk2",
        ours_arrays={"scores": eq_arr},
        reference_arrays={"scores": eq_arr},
        input_sha256={"ours": [in2], "reference": [in2]},
        compared_calls=_gk_calls("9" * 64, "2" * 64),
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env2,
    )
    g_drift = grade_parity_record(
        decl2, parity_store=store2, catalog_dir=cat2, output_path=tmp_path / "res_gk_drift.json"
    )
    assert "node_graph_changed" in g_drift.result["cells"][0]["flags"]
    assert any(
        a["entry_id"] == "node_graph.align" and a["status"] == "uncleared"
        for a in g_drift.result["amendments"]
    )

    append_judgement(
        store2,
        {
            "id": "jdg_7096200000000099",
            "step": "amend",
            "subject": "component:align",
            "choice": "Clean refactor without semantic change",
            "rationale": "Extracted inner kernel helper with identical numerical output.",
            "why_original_wrong": "Monolithic graph could not share tiling helper.",
            "wrong_if": "any array output diverges",
            "observed": ["obs_clean_refactor"],
            "evidence": [
                {"observation_id": "obs_clean_refactor", "bears_on": ["node_graph.align"]}
            ],
            "alternatives": [{"option": "keep monolithic", "why_set_aside": "duplicated code"}],
            "actor": _ACTOR_JUDGE,
            "created_at": (LEDGER_CLOCK + timedelta(minutes=1)).isoformat(),
        },
    )
    g_cleared = grade_parity_record(
        decl2, parity_store=store2, catalog_dir=cat2, output_path=tmp_path / "res_gk_ok.json"
    )
    assert "node_graph_changed" not in g_cleared.result["cells"][0]["flags"]
    assert any(
        a["entry_id"] == "node_graph.align" and a["status"] == "cleared"
        for a in g_cleared.result["amendments"]
    )


def test_p2_intermediate_stage_outcomes_and_parity_g17_per_arm(tmp_path: Path) -> None:
    sc_path = tmp_path / "exp_stages.bth.toml"
    sc_path.write_text(
        """[experiment]
hypothesis = "Pipeline passes prep and model stages"
stage_name = "production"

[stages.prep]
result_schema = { n_rows = "int" }

[stages.prep.outcomes.pass]
condition = "n_rows >= 10"
decision = "proceed"
reasoning = "enough rows"

[stages.prep.outcomes.fail]
condition = "n_rows < 10"
decision = "abort"
reasoning = "too few rows"

[outcomes.pass]
condition = "acc >= 0.8"
decision = "ship"
reasoning = "high accuracy"
adversarial_check = "n_rows >= 10"

[outcomes.fail]
condition = "acc < 0.8"
decision = "reject"
reasoning = "low accuracy"
is_residual = true

[result_schema]
acc = "float"
n_rows = "int"
""",
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    assert validate_sidecar(sc, sc_path).ok

    out_fail, _, meta_fail = _evaluate_sidecar_outcome_with_metadata(
        sc, json.dumps({"acc": 0.95, "n_rows": 3}), "confirmatory"
    )
    assert out_fail == "fail"
    meta_parsed = json.loads(meta_fail)
    assert meta_parsed["failed_stage"] == "prep"
    assert meta_parsed["stage_outcomes"]["prep"] == "fail"

    # With allow_stage_fail = true, failed_stage is still recorded while top-level pass stands
    sc.allow_stage_fail = True
    out_rec, _, meta_rec = _evaluate_sidecar_outcome_with_metadata(
        sc, json.dumps({"acc": 0.95, "n_rows": 3}), "confirmatory"
    )
    assert out_rec == "pass"
    assert json.loads(meta_rec)["failed_stage"] == "prep"
    assert evaluate_outcome(sc, {"acc": 0.95, "n_rows": 3}) == "pass"

    # Invalid SQL against stage result_schema is caught by validate_sidecar
    bad_sc_p = tmp_path / "bad_stages.bth.toml"
    bad_sc_p.write_text(
        sc_path.read_text(encoding="utf-8").replace("n_rows < 10", "nonexistent_col < 10"),
        encoding="utf-8",
    )
    assert not validate_sidecar(parse_sidecar(bad_sc_p), bad_sc_p).ok

    # Parity [[attribution]] evaluates all [[component]] cells so G17 reports first diverging stage per arm
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)
    auth_jid = _seed_auth(store_dir, "rec-7096-g17", "jdg_7096300000000001")

    comp_tree = """[[component]]
id = "prep"
parent = ""
kind = "stage"
order = 0
seam = { adapter = "bathos.stdlib", locator = "ours:prep", inputs = ["raw"], outputs = ["feat"] }

[[component]]
id = "align"
parent = "prep"
kind = "stage"
order = 1
seam = { adapter = "bathos.stdlib", locator = "ours:align", inputs = ["feat"], outputs = ["scores"] }
"""
    extra_cell = """[[cell_plan]]
use_id = "u-bit"
component_id = "align"
knob_setting = {}
axis_value = { pair = "A-A" }
data_tier = "toy"
pairing = "fixture"
pooling_rule = "all_runs"
"""
    decl_p = repo / "rec-7096-g17.parity.bth.toml"
    decl_p.write_text(
        _base_decl_toml(
            "rec-7096-g17",
            auth_jid=auth_jid,
            comp_block=comp_tree,
            cell_comp="prep",
            extra_sections=extra_cell,
        ).replace('applies_to = ["prep"]', 'applies_to = ["prep", "align"]'),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cid_prep = compute_cell_id("prep", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")
    cid_align = compute_cell_id("align", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")

    disc_p = repo / "rec-7096-g17.discrepancies.bth.toml"
    disc_p.write_text(
        """
[[discrepancy]]
id = "D-ALIGN"
topic = "Align stage defect"
kind = "code_defect"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:20"
says = "align diff"

[[attribution]]
id = "attr-stage"
mode = "counterfactual"
causes = ["D-ALIGN"]
scope = [{ use_id = "u-bit" }]

[[attribution.arms]]
id = "baseline"
active_causes = ["D-ALIGN"]
run_ref = "run:baseline"

[[attribution.arms]]
id = "fix_prep_only"
active_causes = []
run_id = "run-arm-stage"
""",
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    register_discrepancies(
        disc_p, record_id="rec-7096-g17", parity_store=store_dir, decl_path=decl_p
    )

    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-base", ts=t1, env_sha=env_sha, git_hash=git_sha)
    st = ParityStore(store_dir)
    in_p = put_input_bytes(st, b"prep").sha256
    in_a = put_input_bytes(st, b"align").sha256
    for cid_x, in_x, r_x in ((cid_prep, in_p, diff_arr), (cid_align, in_a, diff_arr)):
        write_cell_evidence(
            store=store_dir,
            record_id="rec-7096-g17",
            cell_id=cid_x,
            run_id="run-base",
            ours_arrays={"scores": eq_arr},
            reference_arrays={"scores": r_x},
            input_sha256={"ours": [in_x], "reference": [in_x]},
            compared_calls=matching_both_sides({"scores": eq_arr}, {"scores": r_x}),
            witnesses={
                "reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-stage",
        ts=t1 + timedelta(minutes=1),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm1.py",
    )
    for cid_x, in_x, r_x in ((cid_prep, in_p, eq_arr), (cid_align, in_a, diff_arr)):
        write_ablation_evidence(
            store=store_dir,
            record_id="rec-7096-g17",
            arm_id="fix_prep_only",
            cell_id=cid_x,
            run_id="run-arm-stage",
            ours_arrays={"scores": eq_arr},
            reference_arrays={"scores": r_x},
            input_sha256={"ours": [in_x], "reference": [in_x]},
            compared_calls=matching_both_sides({"scores": eq_arr}, {"scores": r_x}),
            witnesses={
                "reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )
    _write_run(
        cat_dir,
        decl_p,
        "nc-g17",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-7096-g17",
        use_id="u-bit",
        run_id="nc-g17",
        actor=_ACTOR_NC,
        cell_arrays={cid_prep: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cid_prep,
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )
    g17 = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_g17.json"
    )
    assert (
        g17.result["attribution"]["suites"][0]["first_diverging_stage_by_arm"]["fix_prep_only"]
        == "align"
    )


def test_p3_seed_scatter_linter_and_p5_parity_setting_blast_radius(tmp_path: Path) -> None:
    # P3: check_single_seed_contrast_scatter
    proj = tmp_path / "proj"
    exp_dir = proj / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)

    unscattered = exp_dir / "noisy_contrast.bth.toml"
    unscattered.write_text(
        """[experiment]
hypothesis = "Stochastic contrast"
stochastic = true

[outcomes.pass]
condition = "delta_acc < 0.05"
decision = "accept"
reasoning = "small delta"

[outcomes.fail]
condition = "delta_acc >= 0.05"
decision = "reject"
reasoning = "large delta"
is_residual = true

[result_schema]
delta_acc = "float"
""",
        encoding="utf-8",
    )
    sc_issues = check_single_seed_contrast_scatter(proj)
    assert len(sc_issues) == 1
    assert sc_issues[0].issue == "single_seed_contrast_unscattered"
    assert any(i.issue == "single_seed_contrast_unscattered" for i in lint_project(proj))

    # Exempted by deterministic = true
    (exp_dir / "det_contrast.bth.toml").write_text(
        unscattered.read_text(encoding="utf-8").replace(
            "stochastic = true", "deterministic = true"
        ),
        encoding="utf-8",
    )
    # Satisfied by [provenance].n_seeds = 2
    (exp_dir / "multi_seed.bth.toml").write_text(
        unscattered.read_text(encoding="utf-8") + "\n[provenance]\nn_seeds = 2\n",
        encoding="utf-8",
    )
    # Satisfied by cited dispersion
    (exp_dir / "sigma_cited.bth.toml").write_text(
        unscattered.read_text(encoding="utf-8") + "\n[provenance]\nsigma_est = 0.02\n",
        encoding="utf-8",
    )
    assert len(check_single_seed_contrast_scatter(proj)) == 1

    # P5: parity_setting blast radius anchor over standalone parity records (zero bathos.db run rows!)
    repo = tmp_path / "repo_br"
    _init_repo(repo)
    store_dir = tmp_path / "store_br"
    cat_dir = tmp_path / "cat_br"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    auth_jid = _seed_auth(store_dir, "rec-7096-br", "jdg_7096400000000001")
    decl_p = repo / "rec-7096-br.parity.bth.toml"
    decl_p.write_text(
        _base_decl_toml(
            "rec-7096-br",
            auth_jid=auth_jid,
            extra_sections='[reference_settings.gap_penalty]\nformula = "affine"\nclip = true\n',
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)

    # Empty catalog (no bathos.db runs) -> standalone parity_record is still implicated and flagged!
    br_rep = assess_blast_radius(
        cat_dir,
        repo,
        parity_setting="rec-7096-br:gap_penalty",
        parity_store=store_dir,
    )
    assert br_rep.anchor_kind == "parity_setting"
    assert "rec-7096-br" in br_rep.affected_records
    written = flag_blast_radius(br_rep, cat_dir)
    assert any(r.entity_type == "parity_record" and r.entity_id == "rec-7096-br" for r in written)

    # query_cell_blast_radius_flags + blast_radius_overlay surfaces flag & inconclusive on standalone grade!
    class _Ctx:
        record_id = "rec-7096-br"

    cid_aa = compute_cell_id("model", "u-bit", {}, {"pair": "A-A"}, "toy", "fixture")
    matched_flags, saw_hidden = query_cell_blast_radius_flags(
        {"cell_id": cid_aa, "verdict": "pass", "evidence_run_ids": []},
        catalog_dir=cat_dir,
        validity_map={},
        context=_Ctx(),  # type: ignore[arg-type]
    )
    assert saw_hidden is True
    assert any(f.startswith("blast_radius:parity_setting:") for f in matched_flags)

    hook = install_blast_radius_overlay(cat_dir, as_context_hook=True)
    try:
        g_br = grade_parity_record(
            decl_p,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=tmp_path / "res_br.json",
        )
        c_br = g_br.result["cells"][0]
        assert any(f.startswith("blast_radius:parity_setting:") for f in c_br["flags"])
    finally:
        uninstall_blast_radius_overlay(hook)


def test_p5_parity_setting_ledger_payload_and_passing_cell_isolation(tmp_path: Path) -> None:
    from bathos.parity.pins import evaluate_g22_record

    repo = tmp_path / "repo_ps"
    _init_repo(repo)
    store_dir = tmp_path / "store_ps"
    cat_dir = tmp_path / "cat_ps"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    auth_jid = _seed_auth(store_dir, "rec-7096-ps", "jdg_7096500000000001")
    decl_p = repo / "rec-7096-ps.parity.bth.toml"
    decl_p.write_text(
        _base_decl_toml(
            "rec-7096-ps",
            auth_jid=auth_jid,
            extra_sections='[reference_settings.gap_penalty]\nformula = "affine"\nclip = true\n',
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    disc_p = repo / "rec-7096-ps.discrepancies.bth.toml"
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-GAP-LEDGER"
topic = "Gap clip setting"
kind = "policy_difference"
we_follow = "neither"
reason = "Setting clip differs"
setting_id = "gap_penalty"
[discrepancy.format_citation]
source = "spec-p"
version = "1.0"
section = "3.1"
sha256 = "{_SPEC_SHA}"
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_p, record_id="rec-7096-ps", parity_store=store_dir, decl_path=decl_p
    )

    # Match purely via KIND_DISCREPANCY JSON payload (`setting_id` + `discrepancy_id`) without results/<id>.json!
    br_by_did = assess_blast_radius(
        cat_dir,
        repo,
        parity_setting="D-GAP-LEDGER",
        parity_store=store_dir,
    )
    assert "rec-7096-ps" in br_by_did.affected_records

    br_scoped = assess_blast_radius(
        cat_dir,
        repo,
        parity_setting="rec-7096-ps:gap_penalty@D-GAP-LEDGER",
        parity_store=store_dir,
    )
    flag_blast_radius(br_scoped, cat_dir)

    class _Ctx:
        record_id = "rec-7096-ps"

    # Passing cell WITHOUT D-GAP-LEDGER (`discrepancy_ids = []`) MUST NOT be contaminated!
    flags_pass, saw_pass = query_cell_blast_radius_flags(
        {"cell_id": "cid-pass", "verdict": "pass", "evidence_run_ids": []},
        catalog_dir=cat_dir,
        validity_map={},
        context=_Ctx(),  # type: ignore[arg-type]
    )
    assert flags_pass == []
    assert saw_pass is False

    # Cell linked to D-GAP-LEDGER IS flagged!
    flags_hit, saw_hit = query_cell_blast_radius_flags(
        {
            "cell_id": "cid-hit",
            "verdict": "declared_deviation",
            "discrepancy_ids": ["D-GAP-LEDGER"],
            "evidence_run_ids": [],
        },
        catalog_dir=cat_dir,
        validity_map={},
        context=_Ctx(),  # type: ignore[arg-type]
    )
    assert saw_hit is True
    assert any(f.startswith("blast_radius:parity_setting:") for f in flags_hit)

    # G22 checks graph_key_unavailable even on inconclusive cells
    cell_inc = {
        "cell_id": "cid-inc",
        "verdict": "inconclusive",
        "flags": [],
        "overlays": [],
        "pin_set": {"graph_key_unavailable": True},
    }
    evaluate_g22_record(evaluated_cells=[cell_inc], declaration={}, store=ParityStore(store_dir))
    assert cell_inc["verdict"] == "fail"
    assert "graph_key_unavailable" in cell_inc["flags"]
