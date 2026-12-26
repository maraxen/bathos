"""Tests for Slice 3 (#4126): [[attribution]], counterfactual algebra, PRTY-007, mixed category, R11 badge & BLOSUM62 fixture."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.claim import _evaluate_parity_record_for_claim, parse_claim
from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.linter import check_umbrella_discrepancy
from bathos.parity.attribution import (
    compute_counterfactual_partition,
    load_ablation_evidence_for_record,
    write_ablation_evidence,
)
from bathos.parity.badge import validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import (
    CodeDefectMissingLocationsError,
    load_discrepancies,
    register_attribution,
    register_discrepancies,
    validate_discrepancy_entry,
)
from bathos.parity.evidence import load_cell_evidence_for_record, write_cell_evidence
from bathos.parity.g21 import FLAG_ATTRIBUTION_UNVERIFIED
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.headline import headline_qualifier
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore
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

_REF_COMMIT = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
_SPEC_SHA = hashlib.sha256(b"henikoff-1992-pnas").hexdigest()

_ACTOR_RUNNER: dict[str, Any] = {
    "kind": "agent",
    "name": "runner-4126",
    "model": "claude-model-x",
    "session_id": "sess-runner-4126",
    "dispatch_id": "dsp_4126000011112222",
    "agent_id": "agt-runner-4126",
}
_ACTOR_JUDGE: dict[str, Any] = {
    "kind": "agent",
    "name": "judge-4126",
    "model": "claude-model-x",
    "session_id": "sess-judge-4126",
    "dispatch_id": "dsp_4126999988887777",
    "agent_id": "agt-judge-4126",
}
_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-4126",
    "model": "claude-model-x",
    "session_id": "sess-nc-4126",
    "dispatch_id": "dsp_nc412600001111",
    "agent_id": "agt-nc-4126",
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
    for sname in ("ev.py", "arm1.py", "arm2.py", "arm_all.py", "nc.py"):
        (repo / "scripts" / sname).write_text("pass\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "init"], cwd=repo)
    return _git(["rev-parse", "HEAD"], cwd=repo)


def _write_run(
    cat_dir: Path,
    decl_p: Path,
    run_id: str,
    *,
    ts: datetime,
    env_sha: str,
    git_hash: str,
    script_rel: str = "scripts/ev.py",
    git_dirty: bool = False,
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
            git_dirty=git_dirty,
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


def _seed_auth(store_dir: Path, record_id: str, jid: str) -> str:
    append_judgement(
        store_dir,
        {
            "id": jid,
            "step": "select_authoritative_source",
            "subject": f"record:{record_id}/reference:ref-c",
            "choice": "ref-c",
            "rationale": "Comparator reference defines baseline numerical behavior.",
            "wrong_if": "upstream deviates from specification formula",
            "alternatives": [{"option": "spec-p", "why_set_aside": "paper lacks binary cutoffs"}],
            "actor": _ACTOR_RUNNER,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
    )
    return jid


def _seed_resolve_judgement(store_dir: Path, did: str, jid: str) -> str:
    append_judgement(
        store_dir,
        {
            "id": jid,
            "step": "resolve_discrepancy",
            "subject": f"discrepancy:{did}",
            "choice": f"Accept {did}",
            "rationale": "Independent reviewer verified discrepancy scope and evidence.",
            "wrong_if": "underlying cause splits into independent sites",
            "alternatives": [
                {"option": "reject", "why_set_aside": "evidence confirms single choice"}
            ],
            "actor": _ACTOR_JUDGE,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
    )
    return jid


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


def _seed_arm_ev(
    store_dir: Path,
    *,
    record_id: str,
    arm_id: str,
    cell_id: str,
    run_id: str,
    ours: np.ndarray,
    ref: np.ndarray,
    env_sha: str,
    ours_ck: str = "code_key_ours",
    ref_ck: str = "code_key_ref",
) -> None:
    st = ParityStore(store_dir)
    in_sha = put_input_bytes(st, f"in-{cell_id}".encode()).sha256
    cc = matching_both_sides({"scores": ours}, {"scores": ref})
    cc[0]["code_key"] = ours_ck
    cc[1]["code_key"] = ref_ck
    write_ablation_evidence(
        store=store_dir,
        record_id=record_id,
        arm_id=arm_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": [in_sha], "reference": [in_sha]},
        compared_calls=cc,
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )


def _decl_toml(
    record_id: str,
    *,
    pairs: Sequence[str],
    auth_jid: str,
    cell_links: dict[str, list[str]] | None = None,
    incompat_by_pair: dict[str, str] | None = None,
    nc_block: str = 'negative_control = { kind = "threshold_shift", impl = "scripts/nc.py::nc@abc", expect = "fail" }',
) -> str:
    cells: list[str] = []
    for p in pairs:
        lines = [
            "[[cell_plan]]",
            'use_id = "u-bit"',
            'component_id = "model"',
            "knob_setting = {}",
            f'axis_value = {{ pair = "{p}" }}',
            'data_tier = "toy"',
            'pairing = "fixture"',
            'pooling_rule = "all_runs"',
        ]
        if cell_links and p in cell_links:
            dlist = cell_links[p]
            if len(dlist) == 1:
                lines.append(f'discrepancy_id = "{dlist[0]}"')
            else:
                lines.append(f"discrepancy_ids = {json.dumps(dlist)}")
        if incompat_by_pair and p in incompat_by_pair:
            lines.append(incompat_by_pair[p])
        cells.append("\n".join(lines) + "\n")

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

{"".join(cells)}

[environment]
pool_critical = ["x64_enabled", "xla_flags", "device_kind", "platform", "git_sha", "torch_deterministic_algorithms", "torch_tf32", "torch_default_dtype", "python_version", "jax_version", "jaxlib_version", "torch_version", "cuda_version", "cudnn_version", "driver_version"]
frameworks = {{ ours = ["jax"], reference = ["torch"] }}
"""
    )


def _cids(decl_p: Path) -> dict[str, str]:
    decl = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    return {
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


def test_error_taxonomy_and_umbrella_discrepancy_linter_prty007(tmp_path: Path) -> None:
    assert "CodeDefectMissingLocationsError" in EXCEPTION_TO_CODE
    assert (
        EXCEPTION_TO_CODE["CodeDefectMissingLocationsError"]
        == BathosErrorCode.CODE_DEFECT_NO_LOCATIONS
    )
    assert BathosErrorCode.FLAG_ATTRIBUTION_UNVERIFIED.value == "attribution_unverified" or (
        BathosErrorCode.FLAG_ATTRIBUTION_UNVERIFIED.value == "flag_attribution_unverified"
    )
    assert BathosErrorCode.PARITY_UMBRELLA_DISCREPANCY.value == "parity_umbrella_discrepancy"

    # validate_discrepancy_entry enforces >=1 location for code_defect
    issues = validate_discrepancy_entry(
        {"id": "D-NOLOC", "kind": "code_defect", "topic": "missing loc", "we_follow": "spec-p"}
    )
    assert any("CODE_DEFECT_NO_LOCATIONS" in i for i in issues)
    with pytest.raises(CodeDefectMissingLocationsError):
        validate_discrepancy_entry(
            {"id": "D-NOLOC", "kind": "code_defect", "topic": "missing loc", "we_follow": "spec-p"},
            raise_on_missing_locations=True,
        )

    # check_umbrella_discrepancy catches missing locations, distinct files, >10 line gap, prose refs
    proj = tmp_path / "proj"
    store_dir = tmp_path / "store"
    proj.mkdir()
    seed_scaffold_judgements(store_dir)
    jid = _seed_resolve_judgement(store_dir, "D-WAIVED", "jdg_4126000000000001")

    disc_p = proj / "demo.discrepancies.bth.toml"
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-EMPTY"
topic = "No loc"
kind = "code_defect"
we_follow = "spec-p"

[[discrepancy]]
id = "D-TWO-FILES"
topic = "Two files"
kind = "code_defect"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/a.c:10"
says = "site 1"
[[discrepancy.locations]]
source = "ref-c"
at = "src/b.c:20"
says = "site 2"

[[discrepancy]]
id = "D-GAP"
topic = "Gap > 10"
kind = "code_defect"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/a.c:10"
says = "top"
[[discrepancy.locations]]
source = "ref-c"
at = "src/a.c:50"
says = "bottom"

[[discrepancy]]
id = "D-PROSE"
topic = "Combines src/x.py:12 and src/y.py:44"
kind = "code_defect"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/x.py:12"
says = "single loc"

[[discrepancy]]
id = "D-WAIVED"
topic = "Coupled sites"
kind = "code_defect"
we_follow = "spec-p"
judgement_id = "{jid}"
[[discrepancy.locations]]
source = "ref-c"
at = "src/a.c:10"
says = "site 1"
[[discrepancy.locations]]
source = "ref-c"
at = "src/b.c:99"
says = "site 2"
""",
        encoding="utf-8",
    )
    lint_issues = check_umbrella_discrepancy(proj, parity_store=store_dir)
    details = "\n".join(str(x) for x in lint_issues)
    assert "D-EMPTY" in details and "CODE_DEFECT_NO_LOCATIONS" in details
    assert "D-TWO-FILES" in details and "PARITY_UMBRELLA_DISCREPANCY" in details
    assert "D-GAP" in details
    assert "D-PROSE" in details
    assert "D-WAIVED" not in details


def test_lift_multi_cause_mixed_category_bug_compatible_and_anti_cheat(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    auth_jid = _seed_auth(store_dir, "rec-4126-mix", "jdg_4126100000000001")
    pol_jid = _seed_resolve_judgement(store_dir, "D-POL", "jdg_4126100000000002")

    decl_p = repo / "rec-4126-mix.parity.bth.toml"
    disc_p = repo / "rec-4126-mix.discrepancies.bth.toml"
    decl_p.write_text(
        _decl_toml(
            "rec-4126-mix",
            pairs=("A-A", "A-N", "H-H"),
            auth_jid=auth_jid,
            cell_links={"A-N": ["D-DEF", "D-POL"], "H-H": ["D-DEF", "D-BUG"]},
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)

    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)

    # First WITHOUT [[attribution]]: len(cited_ids) > 1 MUST fail with FLAG_ATTRIBUTION_UNVERIFIED
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    _write_run(
        cat_dir,
        decl_p,
        "run-repro",
        ts=LEDGER_CLOCK + timedelta(minutes=2),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-test",
        ts=LEDGER_CLOCK + timedelta(minutes=3),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-DEF"
topic = "Defect cause"
kind = "code_defect"
we_follow = "spec-p"
reproduction_run_id = "run-repro"
our_test_run_id = "run-test"
normal_cell_ids = ["{cids["A-A"]}"]
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:10"
says = "defect"

[[discrepancy]]
id = "D-POL"
topic = "Policy cause"
kind = "policy_difference"
we_follow = "neither"
reason = "Spec ambiguous"
judgement_id = "{pol_jid}"
reproduction_run_id = "run-repro"
our_test_run_id = "run-test"
normal_cell_ids = ["{cids["A-A"]}"]
[discrepancy.format_citation]
source = "spec-p"
version = "1.0"
section = "2.1"
sha256 = "{_SPEC_SHA}"

[[discrepancy]]
id = "D-BUG"
topic = "Bug compatible cause"
kind = "code_defect"
behaviour = "bug_compatible"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:55"
says = "bug compatible"
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_p, record_id="rec-4126-mix", parity_store=store_dir, decl_path=decl_p
    )

    t_ev = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-base", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    _seed_cell_ev(
        store_dir,
        record_id="rec-4126-mix",
        cell_id=cids["A-A"],
        run_id="run-base",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_cell_ev(
        store_dir,
        record_id="rec-4126-mix",
        cell_id=cids["A-N"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_cell_ev(
        store_dir,
        record_id="rec-4126-mix",
        cell_id=cids["H-H"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )

    _write_run(
        cat_dir,
        decl_p,
        "nc-run",
        ts=t_ev + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-4126-mix",
        use_id="u-bit",
        run_id="nc-run",
        actor=_ACTOR_NC,
        cell_arrays={cids["A-A"]: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cids["A-A"],
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )

    g_no_attr = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_no_attr.json",
    )
    c_an_no = next(c for c in g_no_attr.result["cells"] if c["cell_id"] == cids["A-N"])
    assert c_an_no["verdict"] == "fail"
    assert FLAG_ATTRIBUTION_UNVERIFIED in c_an_no["flags"]

    # Now add valid [[attribution]] + isolated ablations/ -> A-N becomes declared_deviation(mixed), H-H stays fail(reproduces_defect)!
    # Note: register D-DEF/D-POL/D-BUG cleanly before results or test with pre_results clock:
    # Let's anchor a fresh record with pre_results + [[attribution]] and verified ablations/ manifests!
    repo2 = tmp_path / "repo2"
    git_sha2 = _init_repo(repo2)
    store2 = tmp_path / "store2"
    cat2 = tmp_path / "cat2"
    init_catalog(cat2)
    seed_default_test_registry(store2)
    seed_scaffold_judgements(store2)
    env2 = complete_reference_env_blob(store2)
    auth2 = _seed_auth(store2, "rec-4126-ok", "jdg_4126200000000001")
    pol2 = _seed_resolve_judgement(store2, "D-POL", "jdg_4126200000000002")

    decl2 = repo2 / "rec-4126-ok.parity.bth.toml"
    disc2 = repo2 / "rec-4126-ok.discrepancies.bth.toml"
    decl2.write_text(
        _decl_toml(
            "rec-4126-ok",
            pairs=("A-A", "A-N", "H-H"),
            auth_jid=auth2,
            cell_links={"A-N": ["D-DEF", "D-POL"], "H-H": ["D-DEF", "D-BUG"]},
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl2, parity_store=store2)
    cids2 = _cids(decl2)

    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    _write_run(
        cat2,
        decl2,
        "run-repro",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env2,
        git_hash=git_sha2,
    )
    _write_run(
        cat2,
        decl2,
        "run-test",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env2,
        git_hash=git_sha2,
    )
    _write_run(
        cat2,
        decl2,
        "run-fix-all",
        ts=LEDGER_CLOCK + timedelta(minutes=6),
        env_sha=env2,
        git_hash=git_sha2,
        script_rel="scripts/arm_all.py",
    )
    for cid_x in cids2.values():
        _seed_arm_ev(
            store2,
            record_id="rec-4126-ok",
            arm_id="fix_all",
            cell_id=cid_x,
            run_id="run-fix-all",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env2,
        )

    disc2.write_text(
        f"""
[[discrepancy]]
id = "D-DEF"
topic = "Defect cause"
kind = "code_defect"
we_follow = "spec-p"
reproduction_run_id = "run-repro"
our_test_run_id = "run-test"
normal_cell_ids = ["{cids2["A-A"]}"]
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:10"
says = "defect"

[[discrepancy]]
id = "D-POL"
topic = "Policy cause"
kind = "policy_difference"
we_follow = "neither"
reason = "Spec ambiguous"
judgement_id = "{pol2}"
reproduction_run_id = "run-repro"
our_test_run_id = "run-test"
normal_cell_ids = ["{cids2["A-A"]}"]
[discrepancy.format_citation]
source = "spec-p"
version = "1.0"
section = "2.1"
sha256 = "{_SPEC_SHA}"

[[discrepancy]]
id = "D-BUG"
topic = "Bug compatible cause"
kind = "code_defect"
behaviour = "bug_compatible"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:55"
says = "bug compatible"

[[attribution]]
id = "attr-mix"
mode = "single_cause"
causes = ["D-DEF", "D-POL", "D-BUG"]
scope = [{{ use_id = "u-bit" }}]

[[attribution.arms]]
id = "baseline"
active_causes = ["D-DEF", "D-POL", "D-BUG"]
run_ref = "run:baseline"

[[attribution.arms]]
id = "fix_all"
active_causes = []
run_id = "run-fix-all"
""",
        encoding="utf-8",
    )
    register_discrepancies(disc2, record_id="rec-4126-ok", parity_store=store2, decl_path=decl2)

    t_ev2 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat2, decl2, "run-base", ts=t_ev2, env_sha=env2, git_hash=git_sha2)
    _seed_cell_ev(
        store2,
        record_id="rec-4126-ok",
        cell_id=cids2["A-A"],
        run_id="run-base",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env2,
    )
    _seed_cell_ev(
        store2,
        record_id="rec-4126-ok",
        cell_id=cids2["A-N"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env2,
    )
    _seed_cell_ev(
        store2,
        record_id="rec-4126-ok",
        cell_id=cids2["H-H"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env2,
    )
    _write_run(
        cat2,
        decl2,
        "nc-run",
        ts=t_ev2 + timedelta(seconds=10),
        env_sha=env2,
        git_hash=git_sha2,
        script_rel="scripts/nc.py",
    )
    write_negative_control_evidence(
        store=store2,
        record_id="rec-4126-ok",
        use_id="u-bit",
        run_id="nc-run",
        actor=_ACTOR_NC,
        cell_arrays={cids2["A-A"]: {"ours": diff_arr, "ref": eq_arr}},
        cell_specs=[
            {
                "cell_id": cids2["A-A"],
                "compared_calls": matching_both_sides({"scores": diff_arr}, {"scores": eq_arr}),
            }
        ],
    )

    # Confirm ablations/ NEVER pollutes evidence/
    assert len(load_cell_evidence_for_record(ParityStore(store2), "rec-4126-ok")) == 3
    assert len(load_ablation_evidence_for_record(ParityStore(store2), "rec-4126-ok")) == 3

    res2 = tmp_path / "res2.json"
    rep2 = tmp_path / "rep2.json"
    g2 = grade_parity_record(decl2, parity_store=store2, catalog_dir=cat2, output_path=res2)
    c_an = next(c for c in g2.result["cells"] if c["cell_id"] == cids2["A-N"])
    c_hh = next(c for c in g2.result["cells"] if c["cell_id"] == cids2["H-H"])
    assert c_an["verdict"] == "declared_deviation", (
        f"c_an={c_an}, attr={g2.result.get('attribution')}"
    )
    assert c_an["deviation_category"] == "mixed"
    assert c_hh["verdict"] == "fail"
    assert c_hh["reproduces_defect"] == "D-BUG"
    assert g2.result["cell_counts"]["deviations_by_category"] == {
        "defect": 0,
        "policy": 0,
        "mixed": 1,
    }

    _, rep_obj = build_parity_report(
        res2, decl_path=decl2, parity_store=store2, catalog_dir=cat2, output_path=rep2
    )
    assert "mixed 1" in rep_obj["badge"]["t1"]
    assert not validate_badge(rep_obj["badge"]["t0"], rep_obj["badge"]["t1"], rep_obj)

    # G24 anti-cheat: if fix_all arm delegates to reference (code_keys equal!), G21 fails closed!
    _seed_arm_ev(
        store2,
        record_id="rec-4126-ok",
        arm_id="fix_all",
        cell_id=cids2["A-N"],
        run_id="run-fix-all",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env2,
        ours_ck="same_key_delegated",
        ref_ck="same_key_delegated",
    )
    g2_cheat = grade_parity_record(
        decl2, parity_store=store2, catalog_dir=cat2, output_path=tmp_path / "res2_cheat.json"
    )
    assert g2_cheat.result["attribution"]["verified"] is False
    c_an_cheat = next(c for c in g2_cheat.result["cells"] if c["cell_id"] == cids2["A-N"])
    assert FLAG_ATTRIBUTION_UNVERIFIED in c_an_cheat["flags"]


def test_k_ge_3_subset_gated_partition_algebra() -> None:
    causes = ["C1", "C2", "C3"]
    scope = ["c_undiff", "c_joint_12", "c_c1_only", "c_mask", "c_unexp"]
    base_fail = ["c_undiff", "c_joint_12", "c_c1_only", "c_mask", "c_unexp"]

    # 1. With only k+2 arms (single removals + fix_all), c_undiff and c_joint_12 BOTH fail all single removals -> joint_undifferentiated!
    arms_k2 = [
        {"id": "baseline", "active_causes": ["C1", "C2", "C3"]},
        {"id": "wo_1", "active_causes": ["C2", "C3"]},
        {"id": "wo_2", "active_causes": ["C1", "C3"]},
        {"id": "wo_3", "active_causes": ["C1", "C2"]},
        {"id": "fix_all", "active_causes": []},
    ]
    arm_fails_k2 = {
        "wo_1": {"c_undiff", "c_joint_12", "c_unexp"},
        "wo_2": {"c_undiff", "c_joint_12", "c_c1_only", "c_mask", "c_unexp"},
        "wo_3": {"c_undiff", "c_joint_12", "c_c1_only", "c_mask", "c_unexp"},
        "fix_all": {"c_mask", "c_unexp"},
    }
    p_no_sub = compute_counterfactual_partition(
        suite_id="s3",
        mode="counterfactual",
        causes=causes,
        scope_cell_ids=scope,
        baseline_failing_cell_ids=base_fail,
        arms=arms_k2,
        arm_failing_by_id=arm_fails_k2,
    )
    assert p_no_sub["cell_labels"]["c_undiff"] == "joint_undifferentiated(C1,C2,C3)"
    assert p_no_sub["cell_labels"]["c_joint_12"] == "joint_undifferentiated(C1,C2,C3)"
    assert p_no_sub["cell_labels"]["c_c1_only"] == "C1_alone"
    assert p_no_sub["cell_labels"]["c_mask"] == "masking_conflict_in_fix_all"
    assert p_no_sub["cell_labels"]["c_unexp"] == "ablation_unexplained"
    assert p_no_sub["ablation_unexplained_count"] == 2  # c_mask + c_unexp fail fix_all

    # 2. Adding explicit without_{C1,C2} promotes ONLY c_joint_12 to only_jointly(C1,C2)!
    arms_with_sub = [*arms_k2, {"id": "wo_12", "active_causes": ["C3"]}]
    arm_fails_sub = {**arm_fails_k2, "wo_12": {"c_undiff", "c_unexp"}}
    p_sub = compute_counterfactual_partition(
        suite_id="s3",
        mode="counterfactual",
        causes=causes,
        scope_cell_ids=scope,
        baseline_failing_cell_ids=base_fail,
        arms=arms_with_sub,
        arm_failing_by_id=arm_fails_sub,
    )
    assert p_sub["cell_labels"]["c_joint_12"] == "only_jointly(C1,C2)"
    assert p_sub["cell_labels"]["c_undiff"] == "joint_undifferentiated(C1,C2,C3)"


def test_blosum62_worked_fixture_30_210_counterfactual_badge_portable_audit_claim(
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

    aas = list("ARNDCQEGHILKMFPSTWYV")
    pairs = [f"{a}-{b}" for i, a in enumerate(aas) for b in aas[i:]]
    assert len(pairs) == 210

    fail_pairs = pairs[:30]
    pass_pairs = pairs[30:]
    # 4 D_TRUNC_alone, 15 D_ASYM_alone, 3 either_alone, 8 only_jointly({D_ASYM, D_TRUNC})
    p_trunc_alone = set(fail_pairs[0:4])
    p_asym_alone = set(fail_pairs[4:19])
    p_either = set(fail_pairs[19:22])
    p_joint = set(fail_pairs[22:30])
    # newly broken: 17 on fix_trunc, 14 on fix_asym; 5/180 NC agreeing cells
    broken_on_fix_trunc = set(pass_pairs[0:17])
    broken_on_fix_asym = set(pass_pairs[17:31])
    nc_expect_pairs = pass_pairs[0:5]

    auth_jid = _seed_auth(store_dir, "rec-blosum62", "jdg_4126300000000001")
    decl_p = repo / "rec-blosum62.parity.bth.toml"
    disc_p = repo / "rec-blosum62.discrepancies.bth.toml"

    ec_str = ", ".join(f'{{ pair = "{p}" }}' for p in nc_expect_pairs)
    nc_block = (
        f'negative_control = {{ kind = "threshold_shift", impl = "scripts/nc.py::nc@abc", '
        f'expect = "fail", expect_cells = [{{ use_id = "u-bit", axis_values = [{ec_str}] }}], '
        f'expect_cells_mode = "exact", domain_scope = "agreeing_only" }}'
    )
    incompat = {
        p: 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D_TRUNC" }'
        for p in p_trunc_alone
    }
    incompat.update(
        {
            p: 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D_ASYM" }'
            for p in p_asym_alone
        }
    )
    incompat.update(
        {
            p: 'discrepancy_ids = ["D_ASYM", "D_TRUNC"]\nincompatibility = { class = "reference_defect", behaviour = "bug_compatible" }'
            for p in (p_either | p_joint)
        }
    )
    decl_p.write_text(
        _decl_toml(
            "rec-blosum62",
            pairs=pairs,
            auth_jid=auth_jid,
            incompat_by_pair=incompat,
            nc_block=nc_block,
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)

    # Run baseline results at T1
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-base", ts=t1, env_sha=env_sha, git_hash=git_sha)
    for p in pairs:
        _seed_cell_ev(
            store_dir,
            record_id="rec-blosum62",
            cell_id=cids[p],
            run_id="run-base",
            ours=eq_arr,
            ref=(diff_arr if p in fail_pairs else eq_arr),
            env_sha=env_sha,
        )

    # 5/180 NC evidence
    _write_run(
        cat_dir,
        decl_p,
        "nc-b62",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/nc.py",
    )
    nc_arrays: dict[str, dict[str, np.ndarray]] = {}
    nc_specs: list[dict[str, Any]] = []
    for p in pairs:
        is_nc_fail = p in set(nc_expect_pairs)
        o_a = diff_arr if is_nc_fail else eq_arr
        nc_arrays[cids[p]] = {"ours": o_a, "ref": eq_arr}
        nc_specs.append(
            {
                "cell_id": cids[p],
                "compared_calls": matching_both_sides({"scores": o_a}, {"scores": eq_arr}),
            }
        )
    write_negative_control_evidence(
        store=store_dir,
        record_id="rec-blosum62",
        use_id="u-bit",
        run_id="nc-b62",
        actor=_ACTOR_NC,
        cell_arrays=nc_arrays,
        cell_specs=nc_specs,
    )

    # Stage-A freeze at T2 (between T1 baseline and T3 ablations!)
    t2 = LEDGER_CLOCK + timedelta(minutes=10)
    set_ledger_clock(t2)
    trunc_pred_vals = ", ".join(
        f'{{ pair = "{p}" }}' for p in sorted(p_trunc_alone | p_either | p_joint)
    )
    asym_pred_vals = ", ".join(
        f'{{ pair = "{p}" }}' for p in sorted(p_asym_alone | p_either | p_joint)
    )
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D_TRUNC"
topic = "Truncation in blosum.c"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_ablation"
[[discrepancy.locations]]
source = "ref-c"
at = "src/blosum.c:680"
says = "integer truncation"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{trunc_pred_vals}]

[[discrepancy]]
id = "D_ASYM"
topic = "Asymmetry in blosum.c"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_ablation"
[[discrepancy.locations]]
source = "ref-c"
at = "src/blosum.c:720"
says = "asymmetric rounding"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{asym_pred_vals}]

[[attribution]]
id = "blosum62-two-defects"
mode = "counterfactual"
causes = ["D_TRUNC", "D_ASYM"]
scope = [{{ use_id = "u-bit" }}]

[[attribution.arms]]
id = "baseline"
active_causes = ["D_TRUNC", "D_ASYM"]
run_ref = "run:baseline"

[[attribution.arms]]
id = "fix_trunc"
active_causes = ["D_ASYM"]

[[attribution.arms]]
id = "fix_asym"
active_causes = ["D_TRUNC"]

[[attribution.arms]]
id = "fix_all"
active_causes = []
""",
        encoding="utf-8",
    )
    reg_a = register_discrepancies(
        disc_p, record_id="rec-blosum62", parity_store=store_dir, decl_path=decl_p
    )

    # T3 ablation arm runs + isolated ablations/ arrays
    t3 = LEDGER_CLOCK + timedelta(minutes=15)
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-trunc",
        ts=t3,
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm1.py",
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-asym",
        ts=t3,
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm2.py",
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-all",
        ts=t3,
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm_all.py",
    )

    for p in pairs:
        # fix_trunc: fails on D_ASYM_alone (15), only_jointly (8), newly_broken (17); passes D_TRUNC_alone & either_alone
        ft_fail = (p in p_asym_alone) or (p in p_joint) or (p in broken_on_fix_trunc)
        _seed_arm_ev(
            store_dir,
            record_id="rec-blosum62",
            arm_id="fix_trunc",
            cell_id=cids[p],
            run_id="run-arm-trunc",
            ours=eq_arr,
            ref=(diff_arr if ft_fail else eq_arr),
            env_sha=env_sha,
        )
        # fix_asym: fails on D_TRUNC_alone (4), only_jointly (8), newly_broken (14); passes D_ASYM_alone & either_alone
        fa_fail = (p in p_trunc_alone) or (p in p_joint) or (p in broken_on_fix_asym)
        _seed_arm_ev(
            store_dir,
            record_id="rec-blosum62",
            arm_id="fix_asym",
            cell_id=cids[p],
            run_id="run-arm-asym",
            ours=eq_arr,
            ref=(diff_arr if fa_fail else eq_arr),
            env_sha=env_sha,
        )
        # fix_all: all 210 pass!
        _seed_arm_ev(
            store_dir,
            record_id="rec-blosum62",
            arm_id="fix_all",
            cell_id=cids[p],
            run_id="run-arm-all",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env_sha,
        )

    # T4 Stage-B attribution binding
    _, doc_b = load_discrepancies(disc_p)
    arm_rids = {"fix_trunc": "run-arm-trunc", "fix_asym": "run-arm-asym", "fix_all": "run-arm-all"}
    for arm in doc_b["attribution"][0]["arms"]:
        if arm["id"] in arm_rids:
            arm["run_id"] = arm_rids[arm["id"]]
    from bathos.parity.discrepancy import serialize_discrepancies_toml

    disc_p.write_bytes(serialize_discrepancies_toml(doc_b))
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=20))
    reg_b = register_attribution(
        disc_p, record_id="rec-blosum62", parity_store=store_dir, decl_path=decl_p
    )
    assert reg_b.created_by_id == reg_a.created_by_id

    res_p = tmp_path / "res_b62.json"
    rep_p = tmp_path / "rep_b62.json"
    g = grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)

    attr_suite = g.result["attribution"]["suites"][0]
    assert attr_suite["verified"] is True
    assert attr_suite["total_baseline_failing"] == 30
    assert attr_suite["explained_count"] == 30
    assert attr_suite["ablation_unexplained_count"] == 0
    assert attr_suite["part_counts"] == {
        "D_ASYM_alone": 15,
        "D_TRUNC_alone": 4,
        "either_alone": 3,
        "only_jointly(D_ASYM,D_TRUNC)": 8,
    }
    assert len(attr_suite["newly_broken_by"]["fix_trunc"]) == 17
    assert len(attr_suite["newly_broken_by"]["fix_asym"]) == 14
    assert len(attr_suite["newly_broken_by"]["fix_all"]) == 0
    assert g.result["discrepancy_adjudications"]["D_TRUNC"]["adjudication_status"] == "confirmed"
    assert g.result["discrepancy_adjudications"]["D_ASYM"]["adjudication_status"] == "confirmed"
    # Ablation arms are not cells: they are neither counted by the headline nor missing from it.
    assert g.result["headline_counts"]["counted_cells"] == [c["cell_id"] for c in g.result["cells"]]
    assert headline_qualifier(g.result) == ""

    # R11 badges + validation
    _, rep_obj = build_parity_report(
        res_p, decl_path=decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=rep_p
    )
    t0 = rep_obj["badge"]["t0"]
    t1_b = rep_obj["badge"]["t1"]
    assert "attribution: 30/30 (" in t1_b and "0 unexplained)" in t1_b
    assert "predictions: 2/2 (confirmed [pre_ablation])" in t1_b
    assert "attribution:" not in t0 and "predictions:" not in t0 and "unexplained:" not in t0
    assert not validate_badge(t0, t1_b, rep_obj)

    # Replay verify + portable export/import + audit
    grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p, verify=True
    )
    tar_p = tmp_path / "b62.tar"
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

    aud = audit_parity_record(
        "rec-blosum62",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        known_dispatch_ids={
            _ACTOR_RUNNER["dispatch_id"],
            _ACTOR_NC["dispatch_id"],
            "dsp_a1b2c3d4e5f60001",
        },
        track_run=False,
    )
    assert aud["ok"] is True, aud["breaks"]

    # claim.py readiness checks: unexplained > 0 or refuted blocks readiness unless bug_compatible acknowledged
    claim_p = repo / "claim.bth.toml"
    claim_p.write_text(
        """[claim]
headline = "BLOSUM62 kernel parity"
kill_condition = "Unexplained discrepancy remains"
regime = "production"

[[hypothesis]]
id = "h1"
label = "Counterfactual explains all 30"
""",
        encoding="utf-8",
    )
    decl_loaded = tomllib.loads(decl_p.read_text(encoding="utf-8"))
    bundle = {
        "ref": "rec-blosum62",
        "record_id": "rec-blosum62",
        "store": ParityStore(store_dir),
        "declaration": decl_loaded,
        "result": g.result,
        "report": rep_obj,
        "decl_path": decl_p,
        "has_registered_declaration": True,
    }
    res_mod = json.loads(json.dumps(g.result))
    res_mod["attribution"]["ablation_unexplained_count"] = 2
    claim_unack = parse_claim(claim_p)
    ev_unack = _evaluate_parity_record_for_claim({**bundle, "result": res_mod}, claim=claim_unack)
    assert any("reproduces_defect_acknowledged" in f for f in ev_unack["flag_reasons"])

    claim_p.write_text(
        claim_p.read_text(encoding="utf-8").replace(
            'regime = "production"',
            'regime = "production"\nreproduces_defect_acknowledged = true',
        ),
        encoding="utf-8",
    )
    claim_ack = parse_claim(claim_p)
    ev_ack = _evaluate_parity_record_for_claim({**bundle, "result": res_mod}, claim=claim_ack)
    assert not any("reproduces_defect_acknowledged" in f for f in ev_ack["flag_reasons"])


def test_k2_missing_arms_and_umbrella_waiver_not_actor_enforcement(tmp_path: Path) -> None:
    from bathos.parity.attribution import evaluate_attribution_suites

    # 1. k == 2 missing wo_b MUST yield joint_undifferentiated (NEVER only_jointly / *_alone)
    #    and missing clean_arm MUST yield ablation_unexplained (NEVER masking_conflict_in_fix_all).
    p_no_clean = compute_counterfactual_partition(
        suite_id="s-nc",
        mode="counterfactual",
        causes=["C1", "C2"],
        scope_cell_ids=["c1"],
        baseline_failing_cell_ids=["c1"],
        arms=[
            {"id": "baseline", "active_causes": ["C1", "C2"]},
            {"id": "wo_1", "active_causes": ["C2"]},
        ],
        arm_failing_by_id={"wo_1": set()},
    )
    assert p_no_clean["cell_labels"]["c1"] == "ablation_unexplained"
    assert p_no_clean["incomplete_arms"] is True

    p_no_b = compute_counterfactual_partition(
        suite_id="s-nb",
        mode="counterfactual",
        causes=["C1", "C2"],
        scope_cell_ids=["c1", "c2"],
        baseline_failing_cell_ids=["c1", "c2"],
        arms=[
            {"id": "baseline", "active_causes": ["C1", "C2"]},
            {"id": "wo_1", "active_causes": ["C2"]},
            {"id": "fix_all", "active_causes": []},
        ],
        arm_failing_by_id={"wo_1": {"c2"}, "fix_all": set()},
    )
    assert p_no_b["cell_labels"]["c1"] == "joint_undifferentiated(C1,C2)"
    assert p_no_b["cell_labels"]["c2"] == "joint_undifferentiated(C1,C2)"
    assert p_no_b["incomplete_arms"] is True

    # evaluate_attribution_suites marks k == 2 counterfactual suite missing a removal arm unverified
    ev_incomp = evaluate_attribution_suites(
        declaration={"cell_plan": [], "use": [{"id": "u1"}], "reference": []},
        discrepancy_doc={
            "attribution": [
                {
                    "id": "s-inc",
                    "mode": "counterfactual",
                    "causes": ["C1", "C2"],
                    "scope": [{"use_id": "u1"}],
                    "arms": [
                        {"id": "baseline", "active_causes": ["C1", "C2"]},
                        {"id": "fix_all", "active_causes": []},
                    ],
                }
            ]
        },
        evaluated_cells=[],
        store=ParityStore(tmp_path / "st_empty"),
        all_runs_by_id={},
        clock_runs_by_id={},
        baseline_manifests_by_cell={},
        effective_uses_by_cell_id={},
        uses_by_id={},
        tols_by_id={},
        expected_project_slug="demo",
        record_id="rec-x",
        parity_mode="confirmatory",
    )
    assert ev_incomp["verified"] is False
    assert any("missing" in err for err in ev_incomp["errors"])

    # 2. Umbrella code_defect waiver judgement with same actor as our_test_run_id is rejected
    repo = tmp_path / "repo_umb"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store_umb"
    cat_dir = tmp_path / "cat_umb"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    decl_p = repo / "rec-umb.parity.bth.toml"
    decl_p.write_text("[parity]\nrecord_id = 'rec-umb'\n", encoding="utf-8")
    env_sha = complete_reference_env_blob(store_dir)
    _write_run(
        cat_dir,
        decl_p,
        "run-umb-test",
        ts=LEDGER_CLOCK + timedelta(minutes=2),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    same_actor_jid = "jdg_4126900000000001"
    append_judgement(
        store_dir,
        {
            "id": same_actor_jid,
            "step": "resolve_discrepancy",
            "subject": "discrepancy:D-UMB",
            "choice": "Accept combined defect",
            "rationale": "Self-approved by runner actor.",
            "wrong_if": "sites separate",
            "alternatives": [{"option": "split", "why_set_aside": "convenient"}],
            "actor": _ACTOR_RUNNER,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
    )
    disc_p = repo / "rec-umb.discrepancies.bth.toml"
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-UMB"
topic = "Combined locations"
kind = "code_defect"
we_follow = "spec-p"
our_test_run_id = "run-umb-test"
judgement_id = "{same_actor_jid}"
[[discrepancy.locations]]
source = "ref-c"
at = "src/a.py:10"
says = "site a"
[[discrepancy.locations]]
source = "ref-c"
at = "src/b.py:50"
says = "site b"
""",
        encoding="utf-8",
    )
    issues = check_umbrella_discrepancy(repo, parity_store=store_dir, catalog_dir=cat_dir)
    assert any(i.issue == "parity_umbrella_discrepancy" for i in issues)
