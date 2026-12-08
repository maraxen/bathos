"""Tests for WP05a / §3.3 / §9.3.2 ``chained_record``, ``upstream_live`` release form, and ``in_house``."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_env import FLAG_BASE_RESULT_MISMATCH, FLAG_BASE_RESULT_UNRESOLVED
from bathos.parity.report import build_parity_report
from bathos.parity.schema import ParityValidationError, validate_declaration
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import _anchored, _cell, _cell_id, _workspace
from tests.test_parity_schema import render_test_declaration


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


def test_schema_upstream_live_release_form_and_mixed_rejection() -> None:
    base = tomllib.loads(render_test_declaration("demo-rel-v1"))
    base["reference"][0]["kind"] = "upstream_live"
    base["reference"][0]["identity"] = {
        "package": "biopython",
        "version": "1.84",
        "artifact_sha256": "a" * 64,
    }
    assert validate_declaration(base, allow_draft=True) == []

    # Mixing commit form and release form is rejected
    mixed = tomllib.loads(render_test_declaration("demo-rel-mix"))
    mixed["reference"][0]["kind"] = "upstream_live"
    mixed["reference"][0]["identity"] = {
        "repo": "https://example.invalid/repo",
        "commit": "1" * 40,
        "package": "biopython",
        "version": "1.84",
        "artifact_sha256": "a" * 64,
    }
    codes = {i.code for i in validate_declaration(mixed, allow_draft=True)}
    assert "G01_CONFLICTING_IDENTITY" in codes

    # in_house forbidden on release-form upstream_live and chained_record
    mixed_ih = tomllib.loads(render_test_declaration("demo-rel-ih"))
    mixed_ih["reference"][0]["kind"] = "upstream_live"
    mixed_ih["reference"][0]["in_house"] = True
    mixed_ih["reference"][0]["identity"] = {
        "package": "biopython",
        "version": "1.84",
        "artifact_sha256": "a" * 64,
    }
    assert "G02_IN_HOUSE_FORBIDDEN" in {i.code for i in validate_declaration(mixed_ih, allow_draft=True)}


def test_schema_in_house_allowed_and_forbidden_kinds() -> None:
    good = tomllib.loads(render_test_declaration("demo-ih-ok"))
    good["reference"][0]["kind"] = "upstream_live"
    good["reference"][0]["in_house"] = True
    good["reference"][0]["identity"] = {"repo": "https://example.invalid/r", "commit": "1" * 40}
    assert validate_declaration(good, allow_draft=True) == []

    for bad_kind, bad_ident in (
        ("published_values", {"doi": "10.1/x", "locator": "Table 1", "transcription_run_id": "run_1"}),
        ("experimental_data", {"assay": "ic50", "accession": "EXP1"}),
        ("own_prior_version", {"repo": "https://example.invalid/r", "commit": "1" * 40}),
        (
            "chained_record",
            {
                "base_record": f"base-rec@{'a' * 12}",
                "base_result_sha256": "b" * 64,
                "repo": "https://example.invalid/r",
                "commit": "1" * 40,
            },
        ),
    ):
        decl = tomllib.loads(render_test_declaration("demo-ih-bad"))
        decl["reference"][0]["kind"] = bad_kind
        decl["reference"][0]["in_house"] = True
        decl["reference"][0]["identity"] = bad_ident
        if bad_kind in ("published_values", "experimental_data"):
            decl["cell_plan"] = [c for c in decl["cell_plan"] if c["pairing"] == "fixture"]
        codes = {i.code for i in validate_declaration(decl, allow_draft=True)}
        assert "G02_IN_HOUSE_FORBIDDEN" in codes, bad_kind


def test_declare_rejects_self_and_two_hop_chained_record_cycles(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"

    def _write_chained(rid: str, base_rec: str) -> Path:
        sha_seed = hashlib.sha256(f"base-res-{rid}".encode()).hexdigest()
        commit_seed = hashlib.sha256(f"base-commit-{rid}".encode()).hexdigest()[:40]
        raw = render_test_declaration(rid).replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "chained_record"\n'
            f'identity = {{ base_record = "{base_rec}", base_result_sha256 = "{sha_seed}", repo = "https://bathos-tests.invalid/base", commit = "{commit_seed}" }}',
        )
        p = repo / f"{rid}.parity.bth.toml"
        p.write_text(raw, encoding="utf-8")
        return p

    # Self-cycle: rec-a -> rec-a
    self_p = _write_chained("rec-a", f"rec-a@{hashlib.sha256(b'rec-a-decl').hexdigest()[:12]}")
    with pytest.raises(ParityValidationError) as exc_self:
        declare_parity_record(self_p, parity_store=store)
    assert any(i.code == "G02_CHAIN_CYCLE" for i in exc_self.value.issues)

    # 2-hop cycle: rec-b -> rec-c -> rec-b
    p_b = _write_chained("rec-b", f"rec-c@{hashlib.sha256(b'rec-c-decl').hexdigest()[:12]}")
    res_b = declare_parity_record(p_b, parity_store=store)
    p_c = _write_chained("rec-c", f"rec-b@{res_b.declaration_sha256[:12]}")
    with pytest.raises(ParityValidationError) as exc_2hop:
        declare_parity_record(p_c, parity_store=store)
    assert any(i.code == "G02_CHAIN_CYCLE" for i in exc_2hop.value.issues)


def test_chained_record_g06_floor_and_in_house_badge(tmp_path: Path) -> None:
    from bathos.parity.store import ParityStore

    # 1. Build and grade a base record on tmp_path/base
    base_ws = tmp_path / "base"
    base_ws.mkdir(parents=True, exist_ok=True)
    base_repo, store, cat, base_decl_path, base_decl = _workspace(base_ws)
    base_text = without_declared_frameworks(base_decl_path.read_text(encoding="utf-8"))
    base_text = base_text.replace('kind = "upstream_live"', 'kind = "upstream_live"\nin_house = true')
    base_decl_path.write_text(base_text, encoding="utf-8")
    base_decl = tomllib.loads(base_text)
    base_dec = declare_parity_record(base_decl_path, parity_store=store)

    base_run = _anchored(base_decl_path, "run-base-1")
    write_run(base_run, cat)
    _b_arr = np.array([1.0, 2.0], dtype=np.float32)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(base_decl, 0),
        run_id="run-base-1",
        ours_arrays={"scores": _b_arr},
        reference_arrays={"scores": _b_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "run-base-1", ours_arrays={"scores": _b_arr}, ref_arrays={"scores": _b_arr}),
        witnesses={"reference_checkout": {"commit": base_decl["reference"][0]["identity"]["commit"], "dirty": False, "status": "ok"}},
    )
    seed_passing_nc(store, cat, "demo-record-v1", str(base_decl["use"][0]["id"]))
    base_graded = grade_parity_record(base_decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    # In-house badge check on base report
    _, base_rep = build_parity_report(base_graded.result_path, decl_path=base_decl_path, parity_store=store, catalog_dir=cat)
    assert "in-house reference" in base_rep["badge"]["t0"]
    assert "in-house reference" in base_rep["badge"]["t1"]

    # Put base result bytes into content-addressed ParityStore and make a failing variant for floor test
    base_res_bytes = base_graded.result_path.read_bytes()
    base_res_sha = ParityStore(store).put_bytes(base_res_bytes)
    base_ref_str = f"demo-record-v1@{base_dec.declaration_sha256[:12]}"

    # 2. Chained record referencing missing base_result_sha256 -> inconclusive base_record_unresolved
    chain_repo = tmp_path / "chain_repo"
    chain_repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(chain_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(chain_repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(chain_repo), check=True)
    (chain_repo / "f.txt").write_text("y\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(chain_repo), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(chain_repo), check=True, capture_output=True)
    (chain_repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")

    chain_commit = hashlib.sha256(b"chain-commit-v1").hexdigest()[:40]
    missing_sha = hashlib.sha256(b"missing-base-result-v1").hexdigest()
    chain_raw = without_declared_frameworks(render_test_declaration("chain-rec-v1")).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "chained_record"\n'
        f'identity = {{ base_record = "{base_ref_str}", base_result_sha256 = "{missing_sha}", repo = "https://bathos-tests.invalid/base", commit = "{chain_commit}" }}',
    )
    chain_decl_path = chain_repo / "chain-rec-v1.parity.bth.toml"
    chain_decl_path.write_text(chain_raw, encoding="utf-8")
    declare_parity_record(chain_decl_path, parity_store=store)
    chain_decl = tomllib.loads(chain_raw)
    c_run = _anchored(chain_decl_path, "run-chain-1")
    write_run(c_run, cat)
    write_cell_evidence(
        store=store,
        record_id="chain-rec-v1",
        cell_id=_cell_id(chain_decl, 0),
        run_id="run-chain-1",
        ours_arrays={"scores": _b_arr},
        reference_arrays={"scores": _b_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "run-chain-1", ours_arrays={"scores": _b_arr}, ref_arrays={"scores": _b_arr}),
        witnesses={"reference_checkout": {"commit": chain_commit, "dirty": False, "status": "ok"}},
    )
    seed_passing_nc(store, cat, "chain-rec-v1", str(chain_decl["use"][0]["id"]))
    unres = grade_parity_record(chain_decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    assert _cell(unres, chain_decl)["verdict"] == "inconclusive"
    assert FLAG_BASE_RESULT_UNRESOLVED in _cell(unres, chain_decl)["flags"]

    # 3. Point to valid base_result_sha256 -> passes & renders chained record token
    good_raw = chain_raw.replace(missing_sha, base_res_sha)
    chain_decl_path.write_text(good_raw, encoding="utf-8")
    declare_parity_record(chain_decl_path, parity_store=store)
    c_run2 = _anchored(chain_decl_path, "run-chain-2")
    write_run(c_run2, cat)
    write_cell_evidence(
        store=store,
        record_id="chain-rec-v1",
        cell_id=_cell_id(chain_decl, 0),
        run_id="run-chain-2",
        ours_arrays={"scores": _b_arr},
        reference_arrays={"scores": _b_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "run-chain-2", ours_arrays={"scores": _b_arr}, ref_arrays={"scores": _b_arr}),
        witnesses={"reference_checkout": {"commit": chain_commit, "dirty": False, "status": "ok"}},
    )
    ok_grade = grade_parity_record(chain_decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert _cell(ok_grade.result, chain_decl)["verdict"] == "pass"
    _, ok_rep = build_parity_report(ok_grade.result_path, decl_path=chain_decl_path, parity_store=store, catalog_dir=cat)
    assert f"chained record {base_ref_str}" in ok_rep["badge"]["t0"]

    # 4. Base result with weaker (FAILS) axis floors chained record to FAILS + mismatch check
    weak_obj = json.loads(base_res_bytes.decode("utf-8"))
    weak_obj["clauses"][0]["axes"]["result"]["value"] = "FAILS"
    weak_obj["clauses"][0]["axes"]["freshness"]["value"] = "stale"
    weak_obj["clauses"][0]["axes"]["registration"]["value"] = "amended"
    weak_sha = ParityStore(store).put_bytes(json.dumps(weak_obj, sort_keys=True).encode("utf-8"))
    weak_raw = chain_raw.replace(missing_sha, weak_sha)
    chain_decl_path.write_text(weak_raw, encoding="utf-8")
    declare_parity_record(chain_decl_path, parity_store=store)
    c_run3 = _anchored(chain_decl_path, "run-chain-3")
    write_run(c_run3, cat)
    write_cell_evidence(
        store=store,
        record_id="chain-rec-v1",
        cell_id=_cell_id(chain_decl, 0),
        run_id="run-chain-3",
        ours_arrays={"scores": _b_arr},
        reference_arrays={"scores": _b_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "run-chain-3", ours_arrays={"scores": _b_arr}, ref_arrays={"scores": _b_arr}),
        witnesses={"reference_checkout": {"commit": chain_commit, "dirty": False, "status": "ok"}},
    )
    weak_grade = grade_parity_record(chain_decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    cl0 = weak_grade.result["clauses"][0]["axes"]
    assert cl0["result"]["value"] == "FAILS"
    assert cl0["freshness"]["value"] == "stale"
    assert cl0["registration"]["value"] == "amended"

    # 5. Mismatched record_id in stored base blob -> FLAG_BASE_RESULT_MISMATCH
    bad_obj = json.loads(base_res_bytes.decode("utf-8"))
    bad_obj["record_id"] = "wrong-record-id"
    bad_sha = ParityStore(store).put_bytes(json.dumps(bad_obj, sort_keys=True).encode("utf-8"))
    bad_raw = chain_raw.replace(missing_sha, bad_sha)
    chain_decl_path.write_text(bad_raw, encoding="utf-8")
    declare_parity_record(chain_decl_path, parity_store=store)
    c_run4 = _anchored(chain_decl_path, "run-chain-4")
    write_run(c_run4, cat)
    write_cell_evidence(
        store=store,
        record_id="chain-rec-v1",
        cell_id=_cell_id(chain_decl, 0),
        run_id="run-chain-4",
        ours_arrays={"scores": _b_arr},
        reference_arrays={"scores": _b_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, "run-chain-4", ours_arrays={"scores": _b_arr}, ref_arrays={"scores": _b_arr}),
        witnesses={"reference_checkout": {"commit": chain_commit, "dirty": False, "status": "ok"}},
    )
    bad_grade = grade_parity_record(chain_decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    assert _cell(bad_grade, chain_decl)["verdict"] == "inconclusive"
    assert FLAG_BASE_RESULT_MISMATCH in _cell(bad_grade, chain_decl)["flags"]
