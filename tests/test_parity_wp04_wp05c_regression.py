"""WP04 post-WP05c end-to-end regression tests (`bth parity register` + `bth parity amend`)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.errors import ParityAnchorShaMismatchError
from bathos.parity.axes import ACTIVE_G_CODES
from bathos.parity.compared_call import compared_call
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.judgement import append_judgement
from bathos.parity.register import read_registered_parity_record
from bathos.parity.schema import compute_cell_id, validate_declaration
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import (
    SCAFFOLD_USE_JUDGEMENT,
    install_declare_seed,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_default_test_registry

runner = CyclopticRunner()

_ACTOR_AMEND: dict[str, Any] = {
    "kind": "agent",
    "name": "wp04-reg-reviewer",
    "model": "claude-model-x",
    "session_id": "sess-reg-a",
    "dispatch_id": "dsp_0000000000000003",
    "agent_id": "agt-reg-a",
}
_ACTOR_NC: dict[str, Any] = {
    "kind": "agent",
    "name": "wp04-reg-nc",
    "model": "claude-model-x",
    "session_id": "sess-reg-nc",
    "dispatch_id": "dsp_0000000000000002",
    "agent_id": "agt-reg-nc",
}
_REF_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml", "f.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _write_matching_evidence(
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    *,
    ours: np.ndarray,
    ref: np.ndarray,
    env_sha: str,
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=datetime.now(UTC) + timedelta(minutes=1),
        ),
        cat,
    )
    rows = [{"module": "aminx", "sha256": "a" * 64}]
    store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    with compared_call(side="ours", frameworks=["none"]) as cco:
        cco.call(lambda x: x, ours)
    ro = dict(cco.records[0])
    ro["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
    with compared_call(side="reference", frameworks=["none"]) as ccr:
        ccr.call(lambda x: x, ref)
    rr = dict(ccr.records[0])
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=[ro, rr],
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )


def _write_nc_for_use(store: Path, cat: Path, decl_path: Path, record_id: str, use_id: str) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    nc_rid = f"nc-{record_id}-{use_id}"
    write_run(
        Run(
            id=nc_rid,
            project_slug="demo",
            command="bth run nc.py",
            argv=["bth", "run", "nc.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=datetime.now(UTC) + timedelta(minutes=2),
        ),
        cat,
    )
    oa = np.array([1.0, 2.0], dtype=np.float32)
    ra = np.array([10.0, 20.0], dtype=np.float32)
    with compared_call(side="ours", frameworks=["none"]) as cco:
        cco.call(lambda x: x, oa)
    with compared_call(side="reference", frameworks=["none"]) as ccr:
        ccr.call(lambda x: x, ra)
    write_negative_control_evidence(
        store=store,
        record_id=record_id,
        use_id=use_id,
        run_id=nc_rid,
        actor=_ACTOR_NC,
        ours_arrays={"scores": oa},
        reference_arrays={"scores": ra},
        compared_calls=[dict(cco.records[0]), dict(ccr.records[0])],
        n_crashed=0,
        defect_location="implementation",
    )


def test_wp04_pre_results_amend_register_compact_and_post_results_judgement_with_wp05c_active(
    tmp_path: Path,
) -> None:
    assert len(ACTIVE_G_CODES) == 26

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    env_sha = complete_reference_env_blob(store)

    src_sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    raw = without_declared_frameworks(render_test_declaration("wp04-wp05c-reg-v1", impl_name="aminx"))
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
    raw += (
        "\n[implementation.weights]\n"
        'source_checkpoint_status = "pending_conversion"\n'
        'attested_source_checkpoint = "checkpoints/source.pt"\n'
        f'attested_source_checkpoint_sha256 = "{src_sha}"\n'
    )
    decl_path = repo / "wp04-wp05c-reg-v1.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)

    # 1. Pre-results amend: pending_conversion -> rederived via CLI (`bth parity amend`)
    weights_file = repo / "data" / "weights" / "model.eqx.zst"
    weights_file.parent.mkdir(parents=True)
    wbytes = b"converted-equinox-weights-wp05c"
    weights_file.write_bytes(wbytes)
    wsha = hashlib.sha256(wbytes).hexdigest()
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace(
            'source_checkpoint_status = "pending_conversion"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{src_sha}"\n',
            'source_checkpoint_status = "rederived"\n'
            'artifact_path = "data/weights/model.eqx.zst"\n'
            f'artifact_sha256 = "{wsha}"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            f'attested_source_checkpoint_sha256 = "{src_sha}"\n',
        ),
        encoding="utf-8",
    )

    cli_am = runner.invoke(
        app,
        [
            "parity",
            "amend",
            str(decl_path),
            "--reason",
            "Converted weights before first run",
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_am.exit_code == 0, cli_am.output
    am_payload = json.loads(cli_am.output)
    assert am_payload["phase"] == "pre_results"
    assert am_payload["results_seen"] is False

    parsed_v2 = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    assert validate_declaration(parsed_v2) == []
    c0 = parsed_v2["cell_plan"][0]
    cid = compute_cell_id(c0["component_id"], c0["use_id"], c0["knob_setting"], c0["axis_value"], c0["data_tier"], c0["pairing"])

    # 2. Write evidence + NC, grade with all 26 checks active (24 applicable active / 0 pending), verify prospective!
    arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    _write_matching_evidence(store, cat, decl_path, "wp04-wp05c-reg-v1", cid, "r-v2-1", ours=arr, ref=arr, env_sha=env_sha)
    _write_nc_for_use(store, cat, decl_path, "wp04-wp05c-reg-v1", "score-main")

    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=True)
    assert graded.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
    assert graded.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"
    assert graded.result["clauses"][0]["axes"]["assurance"]["pending_count"] == 0

    # 3. Register via CLI (`bth parity register`) -> survives `bth compact --force-rebuild`
    cli_reg = runner.invoke(
        app,
        [
            "parity",
            "register",
            str(decl_path),
            "--result-path",
            str(graded.result_path),
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_reg.exit_code == 0, cli_reg.output
    reg_payload = json.loads(cli_reg.output)
    assert reg_payload["grade_run_id"] == graded.grade_run_id

    compact(cat, force_rebuild=True)
    read_back = read_registered_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert read_back.record_id == "wp04-wp05c-reg-v1"
    assert read_back.grade_run_id == graded.grade_run_id

    # 4. Post-results amend without judgement or with phase='pre_results' refused; valid amend judgement succeeds
    cli_no_jdg = runner.invoke(
        app,
        [
            "parity",
            "amend",
            str(decl_path),
            "--reason",
            "no judgement",
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_no_jdg.exit_code == 1

    append_judgement(
        store,
        {
            "id": "jdg_abcdef0000000001",
            "step": "amend",
            "subject": "record:wp04-wp05c-reg-v1",
            "choice": "post-results refinement",
            "rationale": "Observed post-results tolerance check",
            "alternatives": [{"option": "keep", "why_set_aside": "verified"}],
            "observed": ["obs_reg_001"],
            "evidence": [{"observation_id": "obs_reg_001", "bears_on": ["tolerance:f32-owner"]}],
            "why_original_wrong": "refinement needed",
            "actor": _ACTOR_AMEND,
            "created_at": "2026-11-30T11:00:00+00:00",
        },
        mirror=None,
    )
    cli_pre_after = runner.invoke(
        app,
        [
            "parity",
            "amend",
            str(decl_path),
            "--judgement-id",
            "jdg_abcdef0000000001",
            "--phase",
            "pre_results",
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_pre_after.exit_code == 1

    cli_post_ok = runner.invoke(
        app,
        [
            "parity",
            "amend",
            str(decl_path),
            "--judgement-id",
            "jdg_abcdef0000000001",
            "--parity-store",
            str(store),
            "--catalog-dir",
            str(cat),
            "--json",
        ],
    )
    assert cli_post_ok.exit_code == 0, cli_post_ok.output
    assert json.loads(cli_post_ok.output)["phase"] == "post_results"

    # Edited registered declaration detected on read (sha mismatch)
    with pytest.raises(ParityAnchorShaMismatchError):
        read_registered_parity_record(decl_path, parity_store=store, catalog_dir=cat)


def test_wp05c_pa_confounded_end_to_end_and_per_input_multi_run_pooling(tmp_path: Path) -> None:
    """Verify PA confounded dump fails closed end-to-end and multi-run per_input pooling aggregates all runs."""
    from bathos.parity.corpus import store_corpus_list
    from bathos.parity.sealed_dump_writer import sealed_dump_arm, write_sealed_dump
    from bathos.parity.store import ParityStore

    repo = tmp_path / "repo_pa"
    _init_repo(repo)
    store = tmp_path / "store_pa"
    cat = tmp_path / "cat_pa"
    init_catalog(cat)
    ps = ParityStore(store)

    script_p = tmp_path / "dump_pa.py"
    script_p.write_text("# ref\n", encoding="utf-8")
    x_32 = np.array([0.25, -0.5, 1.25], dtype=np.float32)
    x_64 = np.array([0.2505, -0.5, 1.25], dtype=np.float64)
    out_32 = np.array([1.004, 2.0, 3.0], dtype=np.float32)
    out_64 = np.array([1.0, 2.0, 3.0], dtype=np.float64)
    with sealed_dump_arm("f32", frameworks=["none"]) as a32, sealed_dump_arm("f64", frameworks=["none"]) as a64:
        pass
    unq_dump = write_sealed_dump(
        store=ps,
        upstream_repo="org/ref",
        upstream_commit=_REF_COMMIT,
        producer_script=script_p,
        producer_run_id="run-pa-unq",
        cases={"case1": {"f32_x": x_32, "f64_x": x_64, "f32_scores": out_32, "f64_scores": out_64}},
        arm_runtimes={"f32": a32, "f64": a64},
        input_quantization="unquantized_distinct",
        input_pairs=[{"case": "case1", "lower_key": "f32_x", "higher_key": "f64_x"}],
        out_dir=tmp_path / "dump_pa_dir",
    )
    raw = without_declared_frameworks(
        render_test_declaration("reg-pa-conf-v1", impl_name="aminx").replace(
            "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180",
            unq_dump.dump_sha256,
        )
    )
    pa_block = (
        "\n[use.precision_amplification]\n"
        "max_useful_tolerance = { float32 = { atol = 1e-3, rtol = 1e-2 } }\n"
        "[use.precision_amplification.fallback_use]\n"
        'id = "pa-fb"\npurpose = "fb"\noutput_type = "scores"\nquantity = "scores"\n'
        'parity_kind = "distributional"\ndelta = 0.5\nindependent_unit = "sample"\n'
        'procedure = "ci_within_margin"\nalpha = 0.05\nmultiplicity = "none"\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        'metric = { id = "ci_within_margin", impl = "bathos.parity.metrics:compare_ci_within_margin" }\n'
        'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
        'precedent = { followed = [], departure_reason = "pa" }\n'
    )
    raw = raw.replace("[[tolerance]]", pa_block + "\n[[tolerance]]").replace(
        'tolerance_id = "f32-owner"',
        'tolerance_id = "f32-owner"\nreference_members = { scores = "case1/f32_scores" }',
    )
    dp_pa = repo / "reg_pa.parity.bth.toml"
    dp_pa.write_text(raw, encoding="utf-8")
    declare_parity_record(dp_pa, parity_store=store)
    seed_default_test_registry(store)
    decl_pa = tomllib.loads(dp_pa.read_text(encoding="utf-8"))
    cid_pa = compute_cell_id(
        str(decl_pa["cell_plan"][0]["component_id"]),
        str(decl_pa["cell_plan"][0]["use_id"]),
        decl_pa["cell_plan"][0]["knob_setting"],
        decl_pa["cell_plan"][0]["axis_value"],
        str(decl_pa["cell_plan"][0]["data_tier"]),
        str(decl_pa["cell_plan"][0]["pairing"]),
    )
    decl_sha = hashlib.sha256(dp_pa.read_bytes()).hexdigest()
    t0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    write_run(
        Run(
            id="r-pa-conf",
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=t0,
        ),
        cat,
    )
    env_sha = complete_reference_env_blob(store)
    rows = [{"module": "aminx", "sha256": "a" * 64}]
    store_loaded_files(
        run_id="r-pa-conf",
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    with compared_call(side="ours", frameworks=["none"]) as cco:
        cco.call(lambda x: x, out_32)
    ro = dict(cco.records[0])
    ro["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
    write_cell_evidence(
        store=store,
        record_id="reg-pa-conf-v1",
        cell_id=cid_pa,
        run_id="r-pa-conf",
        ours_arrays={"scores": out_32},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        reference_dump_sha256=unq_dump.dump_sha256,
        reference_dump_keys={"scores": "case1/f32_scores"},
        compared_calls=[ro],
        witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
        ref_env_blob_sha256=env_sha,
    )
    _write_nc_for_use(store, cat, dp_pa, "reg-pa-conf-v1", "score-main")
    g_pa = grade_parity_record(dp_pa, parity_store=store, catalog_dir=cat, track_run=False)
    cell_pa = g_pa.result["cells"][0]
    assert cell_pa["declared_kind"] == "within_tolerance"
    assert cell_pa["verdict"] == "fail"
    assert set(cell_pa["flags"]) >= {"basis_insufficient", "input_quantization_confounded"}

    # Multi-run per_input pooling merges inputs across runs without letting later passing run hide earlier failure
    repo_pi = tmp_path / "repo_pi_pool"
    _init_repo(repo_pi)
    st_pi = tmp_path / "store_pi_pool"
    ct_pi = tmp_path / "cat_pi_pool"
    init_catalog(ct_pi)
    inps = sorted(["1" * 64, "2" * 64])
    csha_pi = store_corpus_list(ParityStore(st_pi), inps)
    raw_pi = without_declared_frameworks(render_test_declaration("reg-pi-pool-v1", impl_name="aminx"))
    raw_pi = (
        raw_pi.replace('kind = "sealed_dump"', 'kind = "upstream_live"')
        .replace(
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            f'identity = {{ repo = "https://github.com/org/ref", commit = "{_REF_COMMIT}" }}',
        )
        .replace('pairing = "fixture"', 'pairing = "live"')
        .replace('parity_kind = "within_tolerance"', 'parity_kind = "bitwise"\nmin_n = 1')
        .replace(
            'pooling_rule = "all_runs"',
            f'pooling_rule = "per_input"\ncorpus_sha256 = "{csha_pi}"',
        )
    )
    dp_pi = repo_pi / "reg_pi.parity.bth.toml"
    dp_pi.write_text(raw_pi, encoding="utf-8")
    declare_parity_record(dp_pi, parity_store=st_pi)
    seed_default_test_registry(st_pi)
    decl_pi = tomllib.loads(dp_pi.read_text(encoding="utf-8"))
    cid_pi = compute_cell_id(
        str(decl_pi["cell_plan"][0]["component_id"]),
        str(decl_pi["cell_plan"][0]["use_id"]),
        decl_pi["cell_plan"][0]["knob_setting"],
        decl_pi["cell_plan"][0]["axis_value"],
        str(decl_pi["cell_plan"][0]["data_tier"]),
        str(decl_pi["cell_plan"][0]["pairing"]),
    )
    decl_pi_sha = hashlib.sha256(dp_pi.read_bytes()).hexdigest()
    env_pi = complete_reference_env_blob(st_pi)
    a_ok = np.array([1.0, 2.0], dtype=np.float32)
    a_bad = np.array([9.0, 9.0], dtype=np.float32)

    for ridx, (rid, pi_map) in enumerate(
        [
            (
                "r-pi-1",
                {
                    inps[0]: {"ours": {"status": "accepted", "arrays": {"scores": a_ok}}, "reference": {"status": "accepted", "arrays": {"scores": a_bad}}},
                },
            ),
            (
                "r-pi-2",
                {
                    inps[0]: {"ours": {"status": "accepted", "arrays": {"scores": a_ok}}, "reference": {"status": "accepted", "arrays": {"scores": a_ok}}},
                    inps[1]: {"ours": {"status": "accepted", "arrays": {"scores": a_ok}}, "reference": {"status": "accepted", "arrays": {"scores": a_ok}}},
                },
            ),
        ]
    ):
        write_run(
            Run(
                id=rid,
                project_slug="demo",
                command="bth run ev.py",
                argv=["bth", "run", "ev.py"],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=decl_pi_sha,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                exit_code=0,
                status="completed",
                outcome="pass",
                timestamp=t0 + timedelta(seconds=ridx + 1),
            ),
            ct_pi,
        )
        store_loaded_files(
            run_id=rid,
            merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": file_hash_code_keys(rows, ["aminx"])},
            cwd=st_pi,
            environ={"BTH_PARITY_STORE": str(st_pi)},
        )
        pi_calls: list[dict[str, Any]] = []
        for isha, sides in pi_map.items():
            with compared_call(side="ours", frameworks=["none"]) as cco:
                cco.call(lambda x: x, sides["ours"]["arrays"]["scores"])
            ro1 = dict(cco.records[0])
            ro1["input_sha256"] = isha
            ro1["code_key"] = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}
            with compared_call(side="reference", frameworks=["none"]) as ccr:
                ccr.call(lambda x: x, sides["reference"]["arrays"]["scores"])
            rr1 = dict(ccr.records[0])
            rr1["input_sha256"] = isha
            pi_calls.extend([ro1, rr1])
        write_cell_evidence(
            store=st_pi,
            record_id="reg-pi-pool-v1",
            cell_id=cid_pi,
            run_id=rid,
            input_sha256={"ours": sorted(pi_map), "reference": sorted(pi_map)},
            per_input=pi_map,
            compared_calls=pi_calls,
            corpus_sha256=csha_pi,
            witnesses={"reference_checkout": {"commit": _REF_COMMIT, "dirty": False, "status": "ok"}},
            ref_env_blob_sha256=env_pi,
        )
    _write_nc_for_use(st_pi, ct_pi, dp_pi, "reg-pi-pool-v1", "score-main")
    g_pi = grade_parity_record(dp_pi, parity_store=st_pi, catalog_dir=ct_pi, track_run=False)
    cell_pi = g_pi.result["cells"][0]
    assert cell_pi["verdict"] == "fail"
    assert cell_pi["input_counts"]["total"] == 2
    assert cell_pi["input_counts"]["agreeing"] == 1
    assert cell_pi["input_counts"]["failing"] == 1
    assert cell_pi["per_input_results"][inps[0]]["agreed"] is False
    assert cell_pi["per_input_results"][inps[1]]["agreed"] is True
