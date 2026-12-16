"""Tests for Slice 2 (#4128): predicted discrepancies, two-stage freeze, dual_display snapshot, clean-room redaction & audit."""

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
from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.attribution import write_ablation_evidence
from bathos.parity.cleanroom_audit import scan_spec_leaks
from bathos.parity.cleanroom_policy import CleanroomPolicy, GeneratedPolicy
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import (
    DiscrepancyCellLinkMismatchError,
    DiscrepancyError,
    check_redacted_discrepancy_leaks,
    load_discrepancies,
    redact_discrepancies_for_implementer,
    register_attribution,
    register_discrepancies,
)
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.g21 import FLAG_DISCREPANCY_BASIS_MISMATCH, FLAG_PREDICTION_REFUTED
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.input_store import put_input_bytes
from bathos.parity.judgement import append_judgement
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.provenance import project_implementer_view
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

_ACTOR_RUNNER: dict[str, Any] = {
    "kind": "agent",
    "name": "runner-4128",
    "model": "claude-model-x",
    "session_id": "sess-runner-4128",
    "dispatch_id": "dsp_4128000011112222",
    "agent_id": "agt-runner-4128",
}
_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "nc-4128",
    "model": "claude-model-x",
    "session_id": "sess-nc-4128",
    "dispatch_id": "dsp_nc11223344556677",
    "agent_id": "agt-nc-4128",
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
    (repo / "scripts" / "ev.py").write_text("pass\n", encoding="utf-8")
    (repo / "scripts" / "arm_fix.py").write_text("pass\n", encoding="utf-8")
    (repo / "scripts" / "nc.py").write_text("pass\n", encoding="utf-8")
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
    metadata_extra: dict[str, Any] | None = None,
) -> None:
    decl_sha = hashlib.sha256(decl_p.read_bytes()).hexdigest()
    meta: dict[str, Any] = {
        "env_blob_sha256": env_sha,
        "git_sha": git_hash,
        "dispatch_id": _ACTOR_RUNNER["dispatch_id"],
        "agent_id": _ACTOR_RUNNER["agent_id"],
        "session_id": _ACTOR_RUNNER["session_id"],
    }
    if metadata_extra:
        meta.update(metadata_extra)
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


def _seed_ev(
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


def _seed_passing_nc(
    store_dir: Path,
    cat_dir: Path,
    decl_p: Path,
    *,
    record_id: str,
    run_id: str,
    ts: datetime,
    env_sha: str,
    git_hash: str,
    cell_id: str,
) -> None:
    _write_run(
        cat_dir,
        decl_p,
        run_id,
        ts=ts,
        env_sha=env_sha,
        git_hash=git_hash,
        script_rel="scripts/nc.py",
    )
    ours = np.array([9.0, 8.0], dtype=np.float32)
    ref = np.array([1.0, 2.0], dtype=np.float32)
    write_negative_control_evidence(
        store=store_dir,
        record_id=record_id,
        use_id="u-bit",
        run_id=run_id,
        actor=_ACTOR_NC,
        cell_arrays={cell_id: {"ours": ours, "ref": ref}},
        cell_specs=[
            {
                "cell_id": cell_id,
                "compared_calls": matching_both_sides({"scores": ours}, {"scores": ref}),
            }
        ],
    )


def _seed_auth_judgement(store_dir: Path, record_id: str, jid: str) -> str:
    append_judgement(
        store_dir,
        {
            "id": jid,
            "step": "select_authoritative_source",
            "subject": f"record:{record_id}/reference:ref-c",
            "choice": "ref-c",
            "rationale": "Comparator reference is authoritative for bitwise kernel fixture.",
            "wrong_if": "upstream reference differs from specification weights",
            "alternatives": [
                {"option": "spec-p", "why_set_aside": "paper spec lacks binary weights"}
            ],
            "actor": _ACTOR_RUNNER,
            "created_at": LEDGER_CLOCK.isoformat(),
        },
    )
    return jid


def _decl_toml(
    record_id: str,
    *,
    pairs: tuple[str, ...] = ("A-A", "A-N", "H-H"),
    cell_links: dict[str, str] | None = None,
    incompat_by_pair: dict[str, str] | None = None,
    mode: str = "confirmatory",
    extra_top: str = "",
    auth_jid: str = SCAFFOLD_USE_JUDGEMENT,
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
            lines.append(f'discrepancy_id = "{cell_links[p]}"')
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
id = "ref-c"
role = "comparator"
kind = "upstream_live"
identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_REF_COMMIT}" }}
licence = "MIT"

[[reference]]
id = "spec-p"
role = "specification"
kind = "paper"
identity = {{ citation = "Henikoff 1992 PNAS", doi = "10.1073/pnas.89.22.10915", sha256 = "{hashlib.sha256(b"henikoff-1992-pnas").hexdigest()}" }}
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
negative_control = {{ kind = "threshold_shift", impl = "scripts/nc.py::nc@abc", expect = "fail" }}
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


def test_error_taxonomy_registered_for_4128() -> None:
    assert "DiscrepancyCellLinkMismatchError" in EXCEPTION_TO_CODE
    assert EXCEPTION_TO_CODE["DiscrepancyCellLinkMismatchError"] == BathosErrorCode.SELECTOR_INVALID
    assert BathosErrorCode.DISCREPANCY_BASIS_MISMATCH.value == "discrepancy_basis_mismatch"
    assert BathosErrorCode.FLAG_PREDICTION_REFUTED.value == "flag_prediction_refuted"
    assert BathosErrorCode.DISCREPANCY_JUDGEMENT_INVALID.value == "discrepancy_judgement_invalid"


def test_two_stage_pre_ablation_freeze_clock_and_route_p_non_bypass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4128-two.parity.bth.toml"
    disc_p = repo / "rec-4128-two.discrepancies.bth.toml"
    auth_jid = _seed_auth_judgement(store_dir, "rec-4128-two", "jdg_4128000000000001")
    decl_p.write_text(
        _decl_toml(
            "rec-4128-two",
            pairs=("A-A", "A-N"),
            auth_jid=auth_jid,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D-TRUNC" }'
            },
        ),
        encoding="utf-8",
    )

    disc_p.write_text(
        """
[[discrepancy]]
id = "D-TRUNC"
topic = "Truncation mismatch on A-N"
kind = "code_defect"
we_follow = "spec-p"
reason = "Upstream truncates integer row weights"
prediction_basis = "pre_ablation"

[[discrepancy.locations]]
source = "ref-c"
at = "src/ref_impl.py:42"
says = "integer weight truncation"

[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-N" }]

[[attribution]]
id = "attr-trunc"
mode = "counterfactual"
causes = ["D-TRUNC"]
scope = [{ use_id = "u-bit" }]

[[attribution.arms]]
id = "baseline"
active_causes = ["D-TRUNC"]
run_ref = "run:baseline"

[[attribution.arms]]
id = "fix_trunc"
active_causes = []
""",
        encoding="utf-8",
    )

    # Mandatory declaration binding: fails closed without decl_path / unanchored KIND_DECLARATION
    with pytest.raises(DiscrepancyError, match="decl_path"):
        register_discrepancies(disc_p, record_id="rec-4128-two", parity_store=store_dir)
    with pytest.raises(DiscrepancyError, match="anchored"):
        register_discrepancies(
            disc_p, record_id="rec-4128-two", parity_store=store_dir, decl_path=decl_p
        )

    # Anchor declaration at T0, run baseline results at T1, freeze Stage-A hypothesis at T2
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)

    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-base", ts=t1, env_sha=env_sha, git_hash=git_sha)
    _seed_ev(
        store_dir,
        record_id="rec-4128-two",
        cell_id=cids["A-A"],
        run_id="run-base",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-two",
        cell_id=cids["A-N"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_p,
        record_id="rec-4128-two",
        run_id="nc-1",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )

    t2 = LEDGER_CLOCK + timedelta(minutes=10)
    set_ledger_clock(t2)
    reg_a = register_discrepancies(
        disc_p, record_id="rec-4128-two", parity_store=store_dir, decl_path=decl_p
    )
    t2_created = reg_a.created_by_id["D-TRUNC"]

    # Execute ablation arm AFTER T2 (t3 > t2), then Stage-B attribution at T4 keeping Stage-A created intact
    t3 = LEDGER_CLOCK + timedelta(minutes=15)
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-fix",
        ts=t3,
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm_fix.py",
    )
    st_two = ParityStore(store_dir)
    for pair_k, arr_o, arr_r in (("A-A", eq_arr, eq_arr), ("A-N", eq_arr, eq_arr)):
        cid_k = cids[pair_k]
        in_sha_k = put_input_bytes(st_two, f"in-{cid_k}".encode()).sha256
        write_ablation_evidence(
            store=store_dir,
            record_id="rec-4128-two",
            arm_id="fix_trunc",
            cell_id=cid_k,
            run_id="run-arm-fix",
            ours_arrays={"scores": arr_o},
            reference_arrays={"scores": arr_r},
            input_sha256={"ours": [in_sha_k], "reference": [in_sha_k]},
            compared_calls=matching_both_sides({"scores": arr_o}, {"scores": arr_r}),
            witnesses={
                "reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )

    _, doc = load_discrepancies(disc_p)
    assert doc["discrepancy"][0]["created"] == t2_created
    disc_p.write_text(
        disc_p.read_text(encoding="utf-8") + '\nrun_id = "run-arm-fix"\n',
        encoding="utf-8",
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=20))
    reg_b = register_attribution(
        disc_p, record_id="rec-4128-two", parity_store=store_dir, decl_path=decl_p
    )
    assert reg_b.created_by_id["D-TRUNC"] == t2_created

    # Grade diagnostic bug_compatible (reproduces_defect) with valid pre_ablation two-stage freeze
    res_p = tmp_path / "res_two.json"
    g_ok = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p
    )
    c_an = next(c for c in g_ok.result["cells"] if c["cell_id"] == cids["A-N"])
    assert c_an["verdict"] == "fail"
    assert c_an.get("reproduces_defect") == "D-TRUNC", (
        f"c_an={c_an}, auth={g_ok.result.get('gates')}"
    )
    assert FLAG_DISCREPANCY_BASIS_MISMATCH not in c_an["flags"]
    assert (
        g_ok.result["discrepancy_adjudications"]["D-TRUNC"]["adjudication_status"] == "confirmed"
    ), f"adj={g_ok.result.get('discrepancy_adjudications')}, attr={g_ok.result.get('attribution')}"
    assert not [a for a in g_ok.result["amendments"] if a["entry_id"] == "discrepancy:D-TRUNC"]
    assert g_ok.result["grade_inputs"]["registered_discrepancies_sha256"] is None

    # Replay verify + audit must pass cleanly
    grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p, verify=True
    )
    aud = audit_parity_record(
        "rec-4128-two",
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

    # Crucial Route-P Non-Bypass Invariant: switching bug_compatible -> corrected post-results in confirmatory mode
    # STILL requires Route P even when prediction_basis = "pre_ablation"!
    _write_run(
        cat_dir,
        decl_p,
        "run-repro-2",
        ts=t3 + timedelta(seconds=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-test-2",
        ts=t3 + timedelta(seconds=6),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    cur_txt = disc_p.read_text(encoding="utf-8")
    disc_p.write_text(
        cur_txt.replace(
            'prediction_basis = "pre_ablation"',
            f'prediction_basis = "pre_ablation"\nreproduction_run_id = "run-repro-2"\nour_test_run_id = "run-test-2"\nnormal_cell_ids = ["{cids["A-A"]}"]',
        ),
        encoding="utf-8",
    )
    register_attribution(disc_p, record_id="rec-4128-two", parity_store=store_dir, decl_path=decl_p)
    decl_p.write_text(
        _decl_toml(
            "rec-4128-two",
            pairs=("A-A", "A-N"),
            auth_jid=auth_jid,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "corrected", discrepancy_id = "D-TRUNC" }'
            },
        ),
        encoding="utf-8",
    )
    g_no_rp = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_no_rp.json"
    )
    c_an_corr = next(c for c in g_no_rp.result["cells"] if c["cell_id"] == cids["A-N"])
    assert c_an_corr["verdict"] == "fail"
    assert "deviation_declared_after_results" in c_an_corr["flags"]

    # Uncached run clock check: planting a prior cached arm run BEFORE T2 invalidates pre_ablation!
    decl_p.write_text(
        _decl_toml(
            "rec-4128-two",
            pairs=("A-A", "A-N"),
            auth_jid=auth_jid,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D-TRUNC" }'
            },
        ),
        encoding="utf-8",
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-arm-cached-old",
        ts=t1,  # <= T2!
        env_sha=env_sha,
        git_hash=git_sha,
        script_rel="scripts/arm_fix.py",
    )
    g_cached = grade_parity_record(
        decl_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_cached.json",
    )
    c_an_cached = next(c for c in g_cached.result["cells"] if c["cell_id"] == cids["A-N"])
    assert c_an_cached["verdict"] == "fail"
    assert FLAG_DISCREPANCY_BASIS_MISMATCH in c_an_cached["flags"]

    # Exploratory mode also rejects false pre_ablation/pre_results timestamps
    decl_p.write_text(
        _decl_toml(
            "rec-4128-two",
            pairs=("A-A", "A-N"),
            mode="exploratory",
            auth_jid=auth_jid,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D-TRUNC" }'
            },
        ),
        encoding="utf-8",
    )
    g_exp = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_exp.json"
    )
    c_an_exp = next(c for c in g_exp.result["cells"] if c["cell_id"] == cids["A-N"])
    assert FLAG_DISCREPANCY_BASIS_MISMATCH in c_an_exp["flags"]


def test_adjudication_statuses_partial_refuted_incomplete_post_hoc_and_link_mismatch(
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

    # 1. [[cell_plan]] link reconciliation conflict fails cleanly
    decl_conflict_p = repo / "rec-4128-conflict.parity.bth.toml"
    disc_conflict_p = repo / "rec-4128-conflict.discrepancies.bth.toml"
    decl_conflict_p.write_text(
        _decl_toml(
            "rec-4128-conflict",
            pairs=("A-A", "A-N"),
            cell_links={"A-A": "D-CON"},
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-conflict", "jdg_4128000000000002"),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_conflict_p, parity_store=store_dir)
    disc_conflict_p.write_text(
        """
[[discrepancy]]
id = "D-CON"
topic = "Conflict"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-N" }]
""",
        encoding="utf-8",
    )
    with pytest.raises(DiscrepancyCellLinkMismatchError):
        register_discrepancies(
            disc_conflict_p,
            record_id="rec-4128-conflict",
            parity_store=store_dir,
            decl_path=decl_conflict_p,
        )

    # 2. Partial adjudication: P={A-N}, F_cause={A-N, H-H} -> precision=1.0, recall=0.5, unpredicted_failure on H-H
    decl_part_p = repo / "rec-4128-part.parity.bth.toml"
    disc_part_p = repo / "rec-4128-part.discrepancies.bth.toml"
    decl_part_p.write_text(
        _decl_toml(
            "rec-4128-part",
            pairs=("A-A", "A-N", "H-H"),
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-part", "jdg_4128000000000003"),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_part_p, parity_store=store_dir)
    part_cids = _cids(decl_part_p)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    disc_part_p.write_text(
        """
[[discrepancy]]
id = "D-PART"
topic = "Predicts A-N only, misses H-H"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-N" }]
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_part_p, record_id="rec-4128-part", parity_store=store_dir, decl_path=decl_part_p
    )

    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    t_ev = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_part_p, "run-part", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    _seed_ev(
        store_dir,
        record_id="rec-4128-part",
        cell_id=part_cids["A-A"],
        run_id="run-part",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-part",
        cell_id=part_cids["A-N"],
        run_id="run-part",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-part",
        cell_id=part_cids["H-H"],
        run_id="run-part",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_part_p,
        record_id="rec-4128-part",
        run_id="nc-part",
        ts=t_ev + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=part_cids["A-A"],
    )
    g_part = grade_parity_record(
        decl_part_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_part.json",
    )
    adj_part = g_part.result["discrepancy_adjudications"]["D-PART"]
    assert adj_part["adjudication_status"] == "partial"
    assert adj_part["precision"] == pytest.approx(1.0)
    assert adj_part["recall"] == pytest.approx(0.5)
    assert adj_part["unpredicted_failures"] == [part_cids["H-H"]]
    assert adj_part["overpredicted_cells"] == []
    c_hh = next(c for c in g_part.result["cells"] if c["cell_id"] == part_cids["H-H"])
    assert c_hh["verdict"] == "fail"
    assert "unpredicted_failure" in c_hh["flags"]

    # 3. Refuted + post_hoc
    decl_p = repo / "rec-4128-adj.parity.bth.toml"
    disc_p = repo / "rec-4128-adj.discrepancies.bth.toml"
    decl_p.write_text(
        _decl_toml(
            "rec-4128-adj",
            pairs=("A-A", "A-N", "H-H"),
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-adj", "jdg_4128000000000004"),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    disc_p.write_text(
        """
[[discrepancy]]
id = "D-REF"
topic = "Predicted A-A fails, actually passes"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:20"
says = "phantom bug"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-A" }]

[[discrepancy]]
id = "D-POST"
topic = "Post hoc note"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "post_hoc"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:30"
says = "later observation"
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_p, record_id="rec-4128-adj", parity_store=store_dir, decl_path=decl_p
    )
    _write_run(cat_dir, decl_p, "run-adj", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    for pair in ("A-A", "A-N", "H-H"):
        _seed_ev(
            store_dir,
            record_id="rec-4128-adj",
            cell_id=cids[pair],
            run_id="run-adj",
            ours=eq_arr,
            ref=eq_arr,
            env_sha=env_sha,
        )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_p,
        record_id="rec-4128-adj",
        run_id="nc-adj",
        ts=t_ev + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )
    g_adj = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=tmp_path / "res_adj.json"
    )
    adjs = g_adj.result["discrepancy_adjudications"]
    assert adjs["D-REF"]["adjudication_status"] == "refuted"
    assert FLAG_PREDICTION_REFUTED in adjs["D-REF"]["flags"]
    c_aa = next(c for c in g_adj.result["cells"] if c["cell_id"] == cids["A-A"])
    assert FLAG_PREDICTION_REFUTED in c_aa["flags"]
    assert adjs["D-POST"]["adjudication_status"] == "post_hoc"

    # 4. Incomplete when any predicted cell is not_run
    decl_inc_p = repo / "rec-4128-inc.parity.bth.toml"
    disc_inc_p = repo / "rec-4128-inc.discrepancies.bth.toml"
    decl_inc_p.write_text(
        _decl_toml(
            "rec-4128-inc",
            pairs=("A-A", "A-N"),
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-inc", "jdg_4128000000000005"),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_inc_p, parity_store=store_dir)
    inc_cids = _cids(decl_inc_p)
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    disc_inc_p.write_text(
        """
[[discrepancy]]
id = "D-INC"
topic = "Incomplete predicted cell"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-N" }]
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_inc_p, record_id="rec-4128-inc", parity_store=store_dir, decl_path=decl_inc_p
    )
    _write_run(cat_dir, decl_inc_p, "run-inc", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    _seed_ev(
        store_dir,
        record_id="rec-4128-inc",
        cell_id=inc_cids["A-A"],
        run_id="run-inc",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_inc_p,
        record_id="rec-4128-inc",
        run_id="nc-inc",
        ts=t_ev + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=inc_cids["A-A"],
    )
    g_inc = grade_parity_record(
        decl_inc_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=tmp_path / "res_inc.json",
    )
    assert g_inc.result["discrepancy_adjudications"]["D-INC"]["adjudication_status"] == "incomplete"


def test_dual_display_registered_discrepancies_snapshot_and_portable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4128-dual.parity.bth.toml"
    disc_p = repo / "rec-4128-dual.discrepancies.bth.toml"
    decl_p.write_text(
        _decl_toml(
            "rec-4128-dual",
            pairs=("A-A", "A-N"),
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-dual", "jdg_4128000000000006"),
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "corrected", discrepancy_id = "D-PRE" }'
            },
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)

    # Anchor D-PRE BEFORE results_start
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    disc_p.write_text(
        """
[[discrepancy]]
id = "D-PRE"
topic = "Pre-results discrepancy"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:5"
says = "early bug"
""",
        encoding="utf-8",
    )
    reg_pre = register_discrepancies(
        disc_p, record_id="rec-4128-dual", parity_store=store_dir, decl_path=decl_p
    )

    t_ev = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-d1", ts=t_ev, env_sha=env_sha, git_hash=git_sha)
    _write_run(
        cat_dir,
        decl_p,
        "run-repro",
        ts=t_ev + timedelta(seconds=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-test",
        ts=t_ev + timedelta(seconds=6),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    _seed_ev(
        store_dir,
        record_id="rec-4128-dual",
        cell_id=cids["A-A"],
        run_id="run-d1",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-dual",
        cell_id=cids["A-N"],
        run_id="run-d1",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_p,
        record_id="rec-4128-dual",
        run_id="nc-d1",
        ts=t_ev + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )

    # Register post-results addendum D-POST2 AFTER results_start so dual_display_result sees ONLY D-PRE snapshot!
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=10))
    disc_p.write_text(
        f"""
[[discrepancy]]
id = "D-PRE"
topic = "Pre-results discrepancy"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_results"
reproduction_run_id = "run-repro"
our_test_run_id = "run-test"
normal_cell_ids = ["{cids["A-A"]}"]
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:5"
says = "early bug"

[[discrepancy]]
id = "D-POST2"
topic = "Post results addition"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "post_hoc"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{{ pair = "A-A" }}]
""",
        encoding="utf-8",
    )
    reg_post = register_discrepancies(
        disc_p, record_id="rec-4128-dual", parity_store=store_dir, decl_path=decl_p
    )
    assert reg_post.discrepancies_sha256 != reg_pre.discrepancies_sha256

    res_p = tmp_path / "res_dual.json"
    g = grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)
    assert g.result["grade_inputs"]["discrepancies_sha256"] == reg_post.discrepancies_sha256
    assert (
        g.result["grade_inputs"]["registered_discrepancies_sha256"] == reg_pre.discrepancies_sha256
    )

    # Portable export/import preserves both blobs and snapshots.jsonl and passes --verify
    rep_p = tmp_path / "rep_dual.json"
    build_parity_report(
        res_p, decl_path=decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=rep_p
    )
    tar_p = tmp_path / "dual.tar"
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


def test_cleanroom_locator_quote_redaction_policy_view_and_audit_breaks(tmp_path: Path) -> None:
    # 1. CleanroomPolicy & redact_discrepancies_for_implementer + locator/quote normalization
    pol_default = CleanroomPolicy()
    assert pol_default.redact_predicted_cells is True
    gen_pol = GeneratedPolicy(policy=None, toml_text="", sha256="0" * 64)  # type: ignore[arg-type]
    assert gen_pol.redact_predicted_cells is True

    raw_doc: dict[str, Any] = {
        "discrepancy": [
            {
                "id": "D-CR",
                "topic": "Truncation difference",
                "kind": "code_defect",
                "we_follow": "spec-p",
                "setting_id": "s1",
                "setting": {"formula": "np.floor(x)"},
                "locations": [
                    {
                        "source": "ref-c",
                        "locator": "src/upstream/blosum.c:680",
                        "quote": "if (self.weight < 0) return",
                    }
                ],
                "predicted_cells": [{"use_id": "u-bit", "axis_values": [{"note": "weight leak"}]}],
            }
        ],
        "attribution": [
            {"id": "attr-1", "causes": ["D-CR"], "arms": [{"id": "a1", "code": "`np.sum(x)`"}]}
        ],
    }
    redacted = redact_discrepancies_for_implementer(raw_doc, comparator_sources={"ref-c"})
    red_entry = redacted.document["discrepancy"][0]
    assert "predicted_cells" not in red_entry
    assert "setting" not in red_entry
    assert "attribution" not in redacted.document
    assert "at" not in red_entry["locations"][0]
    assert "locator" not in red_entry["locations"][0]
    assert "[redacted code]" in red_entry["locations"][0]["says"]

    # CleanroomPolicy(redact_predicted_cells=False) retains predicted_cells when safe
    pol_open = CleanroomPolicy(redact_predicted_cells=False)
    red_open = redact_discrepancies_for_implementer(
        raw_doc, comparator_sources={"ref-c"}, policy=pol_open
    )
    assert (
        red_open.document["discrepancy"][0]["predicted_cells"]
        == raw_doc["discrepancy"][0]["predicted_cells"]
    )

    # Leak detector catches raw locator/quote/predicted_cells/setting/attribution
    leaks = check_redacted_discrepancy_leaks(
        raw_doc, comparator_sources={"ref-c"}, redact_predicted_cells=True
    )
    assert any("locator" in lk for lk in leaks)
    assert any("quote" in lk for lk in leaks)
    assert any("predicted_cells" in lk for lk in leaks)
    assert any("setting" in lk for lk in leaks)
    assert any("attribution" in lk for lk in leaks)

    # scan_spec_leaks also scans locator/quote/predicted_cells/setting/attribution
    spec_scan = scan_spec_leaks(
        spec_text="",
        discrepancy_doc=raw_doc,
        upstream_identifiers=["weight"],
    )
    hit_kinds = {f["source_kind"] for f in spec_scan["flags"]}
    assert "discrepancy_at" in hit_kinds
    assert "discrepancy_says" in hit_kinds
    assert "discrepancy_predicted_cells" in hit_kinds

    # project_implementer_view strips reference_settings and cell_plan discrepancy links for clean_room
    proj = project_implementer_view(
        {
            "provenance": {"clean_room": True},
            "reference_settings": {"s1": {"formula": "secret"}},
            "cell_plan": [
                {
                    "component_id": "model",
                    "discrepancy_id": "D-CR",
                    "discrepancy_ids": ["D-CR"],
                    "incompatibility": {"class": "reference_defect", "discrepancy_id": "D-CR"},
                }
            ],
        }
    )
    assert "reference_settings" not in proj
    assert "discrepancy_id" not in proj["cell_plan"][0]
    assert "discrepancy_ids" not in proj["cell_plan"][0]
    assert "incompatibility" not in proj["cell_plan"][0]

    # 2. record_audit catches missing policy_difference judgement_id
    repo = tmp_path / "repo_aud"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store_aud"
    cat_dir = tmp_path / "cat_aud"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)

    decl_p = repo / "rec-4128-aud.parity.bth.toml"
    disc_p = repo / "rec-4128-aud.discrepancies.bth.toml"
    decl_p.write_text(
        _decl_toml(
            "rec-4128-aud",
            pairs=("A-A", "A-N"),
            cell_links={"A-N": "D-POL"},
            auth_jid=_seed_auth_judgement(store_dir, "rec-4128-aud", "jdg_4128000000000007"),
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)

    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=1))
    disc_p.write_text(
        """
[[discrepancy]]
id = "D-POL"
topic = "Policy diff without judgement"
kind = "policy_difference"
we_follow = "neither"
reason = "Spec ambiguous"
prediction_basis = "pre_results"
[[discrepancy.format_citation]]
source = "spec-p"
section = "2.1"
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_p, record_id="rec-4128-aud", parity_store=store_dir, decl_path=decl_p
    )
    _write_run(
        cat_dir,
        decl_p,
        "run-aud",
        ts=LEDGER_CLOCK + timedelta(minutes=5),
        env_sha=env_sha,
        git_hash=git_sha,
    )
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    _seed_ev(
        store_dir,
        record_id="rec-4128-aud",
        cell_id=cids["A-A"],
        run_id="run-aud",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-aud",
        cell_id=cids["A-N"],
        run_id="run-aud",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_p,
        record_id="rec-4128-aud",
        run_id="nc-aud",
        ts=LEDGER_CLOCK + timedelta(minutes=6),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )
    res_p = tmp_path / "res_aud.json"
    grade_parity_record(decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_p)

    aud_bad = audit_parity_record(
        "rec-4128-aud",
        decl_path=decl_p,
        result_path=res_p,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        known_dispatch_ids={_ACTOR_RUNNER["dispatch_id"], _ACTOR_NC["dispatch_id"]},
        track_run=False,
    )
    assert aud_bad["ok"] is False
    assert any(b["code"] == "DISCREPANCY_JUDGEMENT_INVALID" for b in aud_bad["breaks"])


def test_audit_fixes_214_pre_ablation_arm_required_cleanroom_isolation_and_empty_comp_leaks(
    tmp_path: Path,
) -> None:
    # 1. Empty comparator_sources: non-file:line section locators preserved by redact MUST pass leak check
    doc_sec = {
        "discrepancy": [
            {
                "id": "D-SEC",
                "topic": "Paper formula note",
                "kind": "policy_difference",
                "we_follow": "neither",
                "reason": "Spec unclear",
                "locations": [
                    {"source": "spec-p", "at": "Section 3.2 Eq. 4", "says": "use log base 2"}
                ],
            }
        ]
    }
    red_sec = redact_discrepancies_for_implementer(doc_sec, comparator_sources=())
    assert red_sec.document["discrepancy"][0]["locations"][0]["at"] == "Section 3.2 Eq. 4"
    assert check_redacted_discrepancy_leaks(red_sec.document, comparator_sources=()) == []

    # File:line locators ARE still stripped and caught when comparator_sources is empty
    doc_fl = {
        "discrepancy": [
            {
                "id": "D-FL",
                "topic": "Line leak",
                "kind": "code_defect",
                "we_follow": "spec-p",
                "locations": [{"source": "ref-c", "at": "src/impl.py:42", "says": "line 42"}],
            }
        ]
    }
    red_fl = redact_discrepancies_for_implementer(doc_fl, comparator_sources=())
    assert "at" not in red_fl.document["discrepancy"][0]["locations"][0]
    assert check_redacted_discrepancy_leaks(doc_fl, comparator_sources=())

    # 2. pre_ablation discrepancy WITHOUT any pinned [[attribution.arms]].run_id MUST fail closed!
    repo = tmp_path / "repo_noarm"
    git_sha = _init_repo(repo)
    store_dir = tmp_path / "store_noarm"
    cat_dir = tmp_path / "cat_noarm"
    init_catalog(cat_dir)
    seed_default_test_registry(store_dir)
    seed_scaffold_judgements(store_dir)
    env_sha = complete_reference_env_blob(store_dir)
    auth_jid = _seed_auth_judgement(store_dir, "rec-4128-noarm", "jdg_4128900000000001")
    decl_p = repo / "rec-4128-noarm.parity.bth.toml"
    disc_p = repo / "rec-4128-noarm.discrepancies.bth.toml"
    decl_p.write_text(
        _decl_toml(
            "rec-4128-noarm",
            pairs=("A-A", "A-N"),
            auth_jid=auth_jid,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D-NOARM" }'
            },
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_p, parity_store=store_dir)
    cids = _cids(decl_p)
    eq_arr = np.array([1.0, 2.0], dtype=np.float32)
    diff_arr = np.array([5.0, 6.0], dtype=np.float32)
    t1 = LEDGER_CLOCK + timedelta(minutes=5)
    _write_run(cat_dir, decl_p, "run-base", ts=t1, env_sha=env_sha, git_hash=git_sha)
    _seed_ev(
        store_dir,
        record_id="rec-4128-noarm",
        cell_id=cids["A-A"],
        run_id="run-base",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_sha,
    )
    _seed_ev(
        store_dir,
        record_id="rec-4128-noarm",
        cell_id=cids["A-N"],
        run_id="run-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_sha,
    )
    _seed_passing_nc(
        store_dir,
        cat_dir,
        decl_p,
        record_id="rec-4128-noarm",
        run_id="nc-noarm",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=10))
    disc_p.write_text(
        """
[[discrepancy]]
id = "D-NOARM"
topic = "No pinned arm"
kind = "code_defect"
we_follow = "spec-p"
prediction_basis = "pre_ablation"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:42"
says = "truncation"
[[discrepancy.predicted_cells]]
use_id = "u-bit"
axis_values = [{ pair = "A-N" }]
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_p, record_id="rec-4128-noarm", parity_store=store_dir, decl_path=decl_p
    )
    res_noarm = tmp_path / "res_noarm.json"
    g_noarm = grade_parity_record(
        decl_p, parity_store=store_dir, catalog_dir=cat_dir, output_path=res_noarm
    )
    c_an = next(c for c in g_noarm.result["cells"] if c["cell_id"] == cids["A-N"])
    assert FLAG_DISCREPANCY_BASIS_MISMATCH in c_an["flags"]

    # 3. audit_parity_record enforces cleanroom session isolation on [[attribution.arms]].run_id
    from bathos.parity.cleanroom_audit import (
        CLEANROOM_AUDIT_SCHEMA_VERSION,
        _canonical_json,
        _sha256_canonical,
        cleanroom_audit_path,
    )
    from bathos.parity.cleanroom_policy import _append_deny_log_record

    repo_cr = tmp_path / "repo_cr_iso"
    git_cr = _init_repo(repo_cr)
    st_cr = tmp_path / "store_cr_iso"
    cat_cr = tmp_path / "cat_cr_iso"
    init_catalog(cat_cr)
    seed_default_test_registry(st_cr)
    seed_scaffold_judgements(st_cr)
    env_cr = complete_reference_env_blob(st_cr)
    auth_cr = _seed_auth_judgement(st_cr, "rec-4128-criso", "jdg_4128900000000002")
    decl_cr = repo_cr / "rec-4128-criso.parity.bth.toml"
    disc_cr = repo_cr / "rec-4128-criso.discrepancies.bth.toml"
    decl_cr.write_text(
        _decl_toml(
            "rec-4128-criso",
            pairs=("A-A", "A-N"),
            auth_jid=auth_cr,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = "bug_compatible", discrepancy_id = "D-CR" }'
            },
            extra_top='[provenance]\nclean_room = true\nclean_room_level = "L2-hook"\n',
        ),
        encoding="utf-8",
    )
    declare_parity_record(decl_cr, parity_store=st_cr)
    cids_cr = _cids(decl_cr)
    _write_run(cat_cr, decl_cr, "run-cr-base", ts=t1, env_sha=env_cr, git_hash=git_cr)
    _seed_ev(
        st_cr,
        record_id="rec-4128-criso",
        cell_id=cids_cr["A-A"],
        run_id="run-cr-base",
        ours=eq_arr,
        ref=eq_arr,
        env_sha=env_cr,
    )
    _seed_ev(
        st_cr,
        record_id="rec-4128-criso",
        cell_id=cids_cr["A-N"],
        run_id="run-cr-base",
        ours=eq_arr,
        ref=diff_arr,
        env_sha=env_cr,
    )
    _seed_passing_nc(
        st_cr,
        cat_cr,
        decl_cr,
        record_id="rec-4128-criso",
        run_id="nc-cr",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_cr,
        git_hash=git_cr,
        cell_id=cids_cr["A-A"],
    )
    # Arm run executed inside the clean-room implementer session!
    _write_run(
        cat_cr,
        decl_cr,
        "run-arm-in-imp",
        ts=t1 + timedelta(minutes=6),
        env_sha=env_cr,
        git_hash=git_cr,
        script_rel="scripts/arm_fix.py",
    )
    st_cr_obj = ParityStore(st_cr)
    for pair_k in ("A-A", "A-N"):
        cid_k = cids_cr[pair_k]
        in_k = put_input_bytes(st_cr_obj, f"in-{cid_k}".encode()).sha256
        write_ablation_evidence(
            store=st_cr,
            record_id="rec-4128-criso",
            arm_id="fix_all",
            cell_id=cid_k,
            run_id="run-arm-in-imp",
            ours_arrays={"scores": eq_arr},
            reference_arrays={"scores": eq_arr},
            input_sha256={"ours": [in_k], "reference": [in_k]},
            compared_calls=matching_both_sides({"scores": eq_arr}, {"scores": eq_arr}),
            witnesses={
                "reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_cr,
        )
    disc_cr.write_text(
        """
[[discrepancy]]
id = "D-CR"
topic = "Truncated"
kind = "code_defect"
we_follow = "spec-p"
[[discrepancy.locations]]
source = "ref-c"
at = "src/ref.py:12"
says = "trunc"
[[attribution]]
id = "attr-cr"
mode = "counterfactual"
causes = ["D-CR"]
scope = [{ use_id = "u-bit" }]
[[attribution.arms]]
id = "baseline"
active_causes = ["D-CR"]
run_ref = "run:baseline"
[[attribution.arms]]
id = "fix_all"
active_causes = []
run_id = "run-arm-in-imp"
""",
        encoding="utf-8",
    )
    register_discrepancies(
        disc_cr, record_id="rec-4128-criso", parity_store=st_cr, decl_path=decl_cr
    )
    _append_deny_log_record(
        st_cr_obj,
        {
            "record_id": "rec-4128-criso",
            "session_id": _ACTOR_RUNNER["session_id"],
            "rule_id": "CR-TEST",
            "tool": "Read",
            "target": "ref/x.py",
        },
    )
    cr_body = {
        "schema_version": CLEANROOM_AUDIT_SCHEMA_VERSION,
        "record_id": "rec-4128-criso",
        "sessions": [{"session_id": _ACTOR_RUNNER["session_id"], "role": "implementer"}],
        "level_achieved": "L2-hook",
        "l3": {"passed": True},
    }
    cr_sha = _sha256_canonical(cr_body)
    st_cr_obj.put_bytes((_canonical_json(cr_body) + "\n").encode("utf-8"))
    cr_idx_p = cleanroom_audit_path(st_cr_obj, "rec-4128-criso")
    cr_idx_p.parent.mkdir(parents=True, exist_ok=True)
    cr_idx_p.write_text(json.dumps({**cr_body, "sha256": cr_sha}, sort_keys=True), encoding="utf-8")
    res_cr = tmp_path / "res_cr.json"
    grade_parity_record(decl_cr, parity_store=st_cr, catalog_dir=cat_cr, output_path=res_cr)
    aud_cr = audit_parity_record(
        "rec-4128-criso",
        decl_path=decl_cr,
        result_path=res_cr,
        parity_store=st_cr,
        catalog_dir=cat_cr,
        known_dispatch_ids={_ACTOR_RUNNER["dispatch_id"], _ACTOR_NC["dispatch_id"]},
        track_run=False,
    )
    assert aud_cr["ok"] is False
    assert any(
        b["code"] == "DISCREPANCY_JUDGEMENT_INVALID" and "implementer session" in b["message"]
        for b in aud_cr["breaks"]
    )
