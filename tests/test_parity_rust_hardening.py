"""Tests for Wave 2 Rust parity hardening (T3.2a, T3.2b, T3.2c) and Paper 1 compatibility."""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.resources
import json
import sys
import tokenize
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.linter import IssueSeverity, check_port_provenance
from bathos.parity.compared_call import compared_call, digest_value
from bathos.parity.corpus import (
    compare_per_input_refusal_codes,
    compare_per_input_statuses,
    is_typed_refusal_in_rejects_with,
    store_corpus_list,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import validate_cell_evidence, write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_env import (
    FLAG_CODE_KEY_MISMATCH,
    FLAG_RUNTIME_NOT_UNANIMOUS,
    FLAG_STATIC_ENV_NOT_UNANIMOUS,
    REASON_ENV_PARTIAL,
    REASON_REVISION_MISMATCH,
    _static_pool_critical_signature,
)
from bathos.parity.provenance import (
    detect_undeclared_port_cues,
    find_cleanroom_source_contradictions,
    parse_rust_provenance,
    scan_repo_provenance,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import complete_reference_env_blob, without_declared_frameworks
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import _anchored, _cell_id, _workspace
from tests.test_parity_wp59 import _base_decl_toml
from tests.test_parity_wp59 import _init_git_repo as _init_wp59_git


@pytest.fixture(autouse=True)
def _scaffold(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)


def _store_env_blob(store: Path, payload: dict[str, Any]) -> str:
    return ParityStore(store).put_bytes(json.dumps(payload, sort_keys=True).encode("utf-8"))


def _setup_live_ws(
    tmp_path: Path,
    *,
    pool_critical: list[str] | None = None,
) -> tuple[Path, Path, Path, dict[str, Any]]:
    import tomllib

    tmp_path.mkdir(parents=True, exist_ok=True)
    _repo, store, cat, decl_path, _decl = _workspace(tmp_path)
    text = without_declared_frameworks(decl_path.read_text(encoding="utf-8")).replace(
        'pairing = "fixture"', 'pairing = "live"'
    )
    if pool_critical is not None:
        text = text.replace(
            'pool_critical = ["platform"]',
            f"pool_critical = {json.dumps(pool_critical)}",
        )
    decl_path.write_text(text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    return store, cat, decl_path, tomllib.loads(text)


def _add_exe_run(
    store: Path,
    cat: Path,
    decl: dict[str, Any],
    decl_path: Path,
    run_id: str,
    *,
    calls: list[dict[str, Any]],
    env_blob_sha256: str,
    input_sha: str,
    scores: np.ndarray,
) -> None:
    run = _anchored(decl_path, run_id)
    run.env_blob_sha256 = env_blob_sha256
    write_run(run, cat)
    refs = decl.get("reference", [])
    ident = refs[0].get("identity", {}) if refs else {}
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl, 0),
        run_id=run_id,
        ours_arrays={"scores": scores},
        reference_arrays={"scores": scores},
        input_sha256={"ours": [input_sha], "reference": [input_sha]},
        compared_calls=calls,
        witnesses={
            "reference_checkout": {
                "commit": str(ident["commit"]),
                "dirty": False,
                "status": "ok",
            }
        },
        ref_env_blob_sha256=complete_reference_env_blob(store),
    )


# ---------------------------------------------------------------------------
# T3.2a: groups["plugins"] / pool_critical / runtime witnesses / record_executable code_key
# ---------------------------------------------------------------------------


def test_t32a_static_pool_critical_signature_plugins_rust_kernel_and_keys() -> None:
    blob_a = {
        "env_completeness": "complete",
        "groups": {
            "python": {"version": "3.13.1"},
            "plugins": {
                "status": "captured",
                "plugins": {
                    "rust_kernel": {
                        "status": "captured",
                        "fields": {
                            "rustc_version": {"status": "captured", "value": "1.100.1"},
                            "profile": {"status": "captured", "value": "release"},
                        },
                    }
                },
            },
            "rust_kernel": {"rustflags": "-Ctarget-feature=+avx,+fma", "binary_sha256": "a" * 64},
        },
    }
    blob_b = copy.deepcopy(blob_a)
    blob_b["groups"]["plugins"]["plugins"]["rust_kernel"]["fields"]["profile"]["value"] = "quick"
    sig_a = _static_pool_critical_signature(
        blob_a, pool_critical=["rustc_version", "profile", "rustflags", "binary_sha256"]
    )
    sig_b = _static_pool_critical_signature(
        blob_b, pool_critical=["rustc_version", "profile", "rustflags", "binary_sha256"]
    )
    assert sig_a is not None and sig_b is not None
    assert sig_a != sig_b

    # Direct env_capture shape (top-level groups without "groups" wrapper)
    top_level_blob = {
        "env_completeness": "complete",
        "plugins": {
            "status": "captured",
            "plugins": {"rust_kernel": {"status": "captured", "fields": {"profile": "release"}}},
        },
        "env": {"values": {"LOOK_NO_REALIZE_CACHE": "1"}},
    }
    sig_top1 = _static_pool_critical_signature(top_level_blob, pool_critical=["profile", "LOOK_NO_REALIZE_CACHE"])
    top_level_blob2 = copy.deepcopy(top_level_blob)
    top_level_blob2["env"]["values"]["LOOK_NO_REALIZE_CACHE"] = "0"
    sig_top2 = _static_pool_critical_signature(top_level_blob2, pool_critical=["profile", "LOOK_NO_REALIZE_CACHE"])
    assert sig_top1 is not None and sig_top2 is not None and sig_top1 != sig_top2


def test_t32a_record_executable_code_key_and_g06_g07_flags(tmp_path: Path) -> None:
    exe1 = tmp_path / "sweep_row_v1"
    exe2 = tmp_path / "sweep_row_v2"
    exe1.write_bytes(b"ELF-sweep-row-v1")
    exe2.write_bytes(b"ELF-sweep-row-v2")
    sha1 = hashlib.sha256(b"ELF-sweep-row-v1").hexdigest()
    sha2 = hashlib.sha256(b"ELF-sweep-row-v2").hexdigest()
    inp_sha = hashlib.sha256(b"inp-1").hexdigest()

    # Default code_key=None preserves Paper 1 absent pointer
    with compared_call(side="ours", frameworks=["other"]) as cc_default:
        cc_default.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256="1" * 64)
    assert cc_default.records[0]["code_key"] == {"status": "absent", "reason": "no_provider"}

    # Hook / binary_hash mode records executable code_key + runtime witness
    def _custom_hook(path: Path, file_sha: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "provider": "rust_elf_sha256",
            "code_digest": file_sha,
            "scope": "executable",
            "coverage": "binary_hash",
            "binary_name": path.name,
        }

    with compared_call(
        side="ours",
        frameworks=["other"],
        runtime_witness={"LOOK_SURVEY": "0", "LOOK_NO_REALIZE_CACHE": "1", "surface_tol": 1e-6},
    ) as cc_r1:
        cc_r1.record_executable(
            exe1,
            input_sha256=inp_sha,
            exit_status=0,
            output_sha256="1" * 64,
            code_key=_custom_hook,
        )
    assert cc_r1.records[0]["code_key"]["status"] == "ok"
    assert cc_r1.records[0]["code_key"]["code_digest"] == sha1
    assert cc_r1.records[0]["runtime_complete"] is True
    assert cc_r1.records[0]["runtime"]["rust_kernel"]["fields"]["LOOK_SURVEY"]["value"] == "0"

    # Exploding code_key hook never fails the call
    with compared_call(side="ours", frameworks=["other"]) as cc_err:
        cc_err.record_executable(
            exe1,
            input_sha256=inp_sha,
            exit_status=0,
            output_sha256="1" * 64,
            code_key=lambda _p, _s: (_ for _ in ()).throw(RuntimeError("boom")),
        )
    assert cc_err.records[0]["code_key"]["status"] == "absent"
    assert cc_err.records[0]["code_key"]["reason"] == "provider_error:RuntimeError"

    # Pooled grading: matching binaries + matching plugins/pool_critical/runtime -> PASS
    store_ok, cat_ok, decl_path_ok, decl_ok = _setup_live_ws(
        tmp_path / "ws_ok",
        pool_critical=["rustc_version", "profile", "rustflags", "binary_sha256"],
    )
    env_ok = _store_env_blob(
        store_ok,
        {
            "env_completeness": "complete",
            "groups": {
                "plugins": {
                    "status": "captured",
                    "plugins": {
                        "rust_kernel": {
                            "status": "captured",
                            "fields": {
                                "rustc_version": "1.100.1",
                                "profile": "release",
                                "rustflags": "-Ctarget-feature=+avx,+fma",
                                "binary_sha256": sha1,
                            },
                        }
                    },
                }
            },
        },
    )
    scores = np.array([1.0, 2.0], dtype=np.float32)
    scores_sha = digest_value(scores)
    ref_call = [
        dict(r, input_sha256=inp_sha)
        for r in matching_both_sides({"scores": scores}, {"scores": scores})
        if r["side"] == "reference"
    ]
    with compared_call(
        side="ours",
        frameworks=["other"],
        runtime_witness={"LOOK_SURVEY": "0", "surface_tol": 1e-6, "elf_sha256": sha1},
    ) as cc_ok1:
        cc_ok1.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=True)
    with compared_call(
        side="ours",
        frameworks=["other"],
        runtime_witness={"LOOK_SURVEY": "0", "surface_tol": 1e-6, "elf_sha256": sha1},
    ) as cc_ok2:
        cc_ok2.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key="binary_hash")
    _add_exe_run(
        store_ok,
        cat_ok,
        decl_ok,
        decl_path_ok,
        "run-ok-1",
        calls=cc_ok1.records + ref_call,
        env_blob_sha256=env_ok,
        input_sha=inp_sha,
        scores=scores,
    )
    _add_exe_run(
        store_ok,
        cat_ok,
        decl_ok,
        decl_path_ok,
        "run-ok-2",
        calls=cc_ok2.records + ref_call,
        env_blob_sha256=env_ok,
        input_sha=inp_sha,
        scores=scores,
    )
    seed_passing_nc(store_ok, cat_ok, "demo-record-v1", decl_ok["use"][0]["id"])
    res_ok = grade_parity_record(decl_path_ok, parity_store=store_ok, catalog_dir=cat_ok, track_run=False)
    assert res_ok.result["cells"][0]["verdict"] == "pass"

    # Pooled grading: mismatching profile/binary_sha256 + LOOK_SURVEY + exe code_key -> real flags
    store_bad, cat_bad, decl_path_bad, decl_bad = _setup_live_ws(
        tmp_path / "ws_bad",
        pool_critical=["rustc_version", "profile", "rustflags", "binary_sha256"],
    )
    env_rel = _store_env_blob(
        store_bad,
        {
            "env_completeness": "complete",
            "groups": {
                "plugins": {
                    "status": "captured",
                    "plugins": {
                        "rust_kernel": {
                            "status": "captured",
                            "fields": {
                                "rustc_version": "1.100.1",
                                "profile": "release",
                                "rustflags": "-Ctarget-feature=+avx,+fma",
                                "binary_sha256": sha1,
                            },
                        }
                    },
                }
            },
        },
    )
    env_quick = _store_env_blob(
        store_bad,
        {
            "env_completeness": "complete",
            "groups": {
                "plugins": {
                    "status": "captured",
                    "plugins": {
                        "rust_kernel": {
                            "status": "captured",
                            "fields": {
                                "rustc_version": "1.100.1",
                                "profile": "quick",
                                "rustflags": "",
                                "binary_sha256": sha2,
                            },
                        }
                    },
                }
            },
        },
    )
    with compared_call(
        side="ours",
        frameworks=["other"],
        runtime_witness={"LOOK_SURVEY": "0", "surface_tol": 1e-6, "elf_sha256": sha1},
    ) as cc_b1:
        cc_b1.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=True)
    with compared_call(
        side="ours",
        frameworks=["other"],
        runtime_witness={"LOOK_SURVEY": "1", "surface_tol": 1e-6, "elf_sha256": sha2},
    ) as cc_b2:
        cc_b2.record_executable(exe2, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=sha2)
    _add_exe_run(
        store_bad,
        cat_bad,
        decl_bad,
        decl_path_bad,
        "run-b1",
        calls=cc_b1.records + ref_call,
        env_blob_sha256=env_rel,
        input_sha=inp_sha,
        scores=scores,
    )
    _add_exe_run(
        store_bad,
        cat_bad,
        decl_bad,
        decl_path_bad,
        "run-b2",
        calls=cc_b2.records + ref_call,
        env_blob_sha256=env_quick,
        input_sha=inp_sha,
        scores=scores,
    )
    seed_passing_nc(store_bad, cat_bad, "demo-record-v1", decl_bad["use"][0]["id"])
    res_bad = grade_parity_record(decl_path_bad, parity_store=store_bad, catalog_dir=cat_bad, track_run=False)
    cell_bad = res_bad.result["cells"][0]
    assert cell_bad["verdict"] == "inconclusive"
    assert {
        FLAG_STATIC_ENV_NOT_UNANIMOUS,
        FLAG_RUNTIME_NOT_UNANIMOUS,
        REASON_ENV_PARTIAL,
        FLAG_CODE_KEY_MISMATCH,
        REASON_REVISION_MISMATCH,
    } <= set(cell_bad["flags"])


# ---------------------------------------------------------------------------
# T3.2b: Opt-in rejection_mismatch (in_scope_refused) & refusal_code comparison
# ---------------------------------------------------------------------------


def _setup_corpus_ws(
    tmp_path: Path,
    *,
    record_id: str,
    corpus: list[str],
    rejects_with: list[str | int],
    report_in_scope_refused: bool | None = None,
    compare_refusal_codes: bool | None = None,
) -> tuple[Path, Path, Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _init_wp59_git(repo)
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "cat"
    store = ParityStore(store_dir)
    csha = store_corpus_list(store, corpus)
    toml_text = _base_decl_toml(
        record_id=record_id,
        parity_kind="bitwise",
        pooling_rule="per_input",
        corpus_sha256=csha,
        min_n=1,
        rejects_with=rejects_with,
    )
    extra_lines: list[str] = []
    if report_in_scope_refused is not None:
        extra_lines.append(f"report_in_scope_refused = {'true' if report_in_scope_refused else 'false'}")
    if compare_refusal_codes is not None:
        extra_lines.append(f"compare_refusal_codes = {'true' if compare_refusal_codes else 'false'}")
    if extra_lines:
        toml_text = toml_text.replace(
            f'corpus_sha256 = "{csha}"\n',
            f'corpus_sha256 = "{csha}"\n' + "\n".join(extra_lines) + "\n",
        )
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(toml_text, encoding="utf-8")
    res = declare_parity_record(decl_path, parity_store=store_dir)
    cid = _cell_id(
        {
            "component": [{"id": "root"}],
            "use": [{"id": "u1"}],
            "cell_plan": [
                {
                    "component_id": "root",
                    "use_id": "u1",
                    "knob_setting": {"k": 1},
                    "axis_value": {"len": 4},
                    "data_tier": "smoke",
                    "pairing": "live",
                }
            ],
        },
        0,
    )
    write_run(
        Run(
            id=f"run-{record_id}",
            project_slug="repo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=res.declaration_sha256,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            timestamp=datetime.now(UTC) + timedelta(minutes=5),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    return store_dir, cat_dir, decl_path, csha, cid


def _make_accepted_side_call(side: str, inp_sha: str, arrays: dict[str, Any]) -> dict[str, Any]:
    for rec in matching_both_sides(arrays, arrays):
        if rec["side"] == side:
            out = dict(rec)
            out["input_sha256"] = inp_sha
            return out
    raise AssertionError(f"missing {side} record")


def _make_rejected_side_call(
    side: str,
    inp_sha: str,
    *,
    exception_name: str | None = None,
    exit_status: int | None = None,
) -> dict[str, Any]:
    if exit_status is not None:
        with compared_call(side=side, frameworks=["none"]) as cc:
            cc.record_executable("/bin/false", input_sha256=inp_sha, exit_status=exit_status)
        out = dict(cc.records[0])
        out["input_sha256"] = inp_sha
        return out
    exc_cls = type(str(exception_name or "RefusalError"), (Exception,), {})

    def _raise_refusal(x: Any) -> Any:
        raise exc_cls(x)

    with compared_call(side=side, frameworks=["none"]) as cc, pytest.raises(exc_cls):
        cc.call(_raise_refusal, inp_sha)
    out = dict(cc.records[0])
    out["input_sha256"] = inp_sha
    return out


def test_t32b_paper1_compat_default_and_opt_in_in_scope_refused_and_refusal_codes(tmp_path: Path) -> None:
    corpus = sorted(hashlib.sha256(f"cad-{i}".encode()).hexdigest() for i in range(4))
    arr_ok = np.array([1, 2], dtype=np.int64)
    arr_wrong = np.array([1, 9], dtype=np.int64)

    # Corpus helpers unit checks
    assert compare_per_input_statuses("rejected", "rejected") == (True, "both_rejected")
    assert compare_per_input_statuses("rejected", "accepted") == (False, "rejection_mismatch")
    assert is_typed_refusal_in_rejects_with(
        {"status": "rejected", "reason": "RefusalNotBuilt: R6", "refusal_code": "RefusalNotBuilt"},
        ["RefusalNotBuilt", "RefusalInconclusive"],
    )
    assert not is_typed_refusal_in_rejects_with(
        {"status": "rejected", "reason": "ValueError", "refusal_code": "ValueError"},
        ["RefusalNotBuilt"],
    )
    assert compare_per_input_refusal_codes(
        {"status": "rejected", "refusal_code": "RefusalNotBuilt"},
        {"status": "rejected", "refusal_code": "RefusalNotBuilt"},
    ) == (True, "RefusalNotBuilt", "RefusalNotBuilt")
    assert compare_per_input_refusal_codes(
        {"status": "rejected", "refusal_code": "RefusalNotBuilt"},
        {"status": "rejected", "refusal_code": "RefusalEmpty"},
    ) == (False, "RefusalNotBuilt", "RefusalEmpty")

    # 1. Default Paper 1 replay compatibility: no refusal_code, no in_scope_refused bucket
    store_p1, cat_p1, decl_p1, csha_p1, cid_p1 = _setup_corpus_ws(
        tmp_path / "p1",
        record_id="p1-compat-v1",
        corpus=corpus[:2],
        rejects_with=["RefusalNotBuilt", 2],
    )
    calls_p1 = [
        _make_rejected_side_call("ours", corpus[0], exception_name="RefusalNotBuilt"),
        _make_rejected_side_call("reference", corpus[0], exit_status=2),
        _make_rejected_side_call("ours", corpus[1], exception_name="RefusalNotBuilt"),
        _make_accepted_side_call("reference", corpus[1], {"x": arr_ok}),
    ]
    _, man_p1 = write_cell_evidence(
        store=store_p1,
        record_id="p1-compat-v1",
        cell_id=cid_p1,
        run_id="run-p1-compat-v1",
        per_input={
            corpus[0]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt: a"},
                "reference": {"accepted": False, "crashed": False, "reason": "exit_status=2: b"},
            },
            corpus[1]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt: ours refused"},
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            },
        },
        corpus_sha256=csha_p1,
        input_sha256={"ours": corpus[:2], "reference": corpus[:2]},
        compared_calls=calls_p1,
    )
    seed_passing_nc(store_p1, cat_p1, "p1-compat-v1", "u1")
    assert "refusal_code" not in man_p1["per_input"][corpus[0]]["ours"]
    ce_schema = json.loads(
        importlib.resources.files("bathos").joinpath("schemas", "cell_evidence.v1.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(instance=man_p1, schema=ce_schema)
    g_p1 = grade_parity_record(decl_p1, parity_store=store_p1, catalog_dir=cat_p1, track_run=False)
    cell_p1 = g_p1.result["cells"][0]
    assert cell_p1["input_counts"] == {
        "total": 2,
        "agreeing": 1,
        "failing": 1,
        "missing": 0,
        "crashed": 0,
        "both_rejected": 1,
    }
    assert cell_p1["per_input_results"][corpus[0]] == {"agreed": True, "status": "both_rejected"}
    assert cell_p1["per_input_results"][corpus[1]] == {"agreed": False, "status": "rejection_mismatch"}

    # 2. Opt-in report_in_scope_refused + compare_refusal_codes
    store_opt, cat_opt, decl_opt, csha_opt, cid_opt = _setup_corpus_ws(
        tmp_path / "opt",
        record_id="opt-refusal-v1",
        corpus=corpus,
        rejects_with=["RefusalNotBuilt", "RefusalInconclusive", "RefusalEmpty"],
        report_in_scope_refused=True,
        compare_refusal_codes=True,
    )
    calls_opt = [
        _make_rejected_side_call("ours", corpus[0], exception_name="RefusalNotBuilt"),
        _make_rejected_side_call("reference", corpus[0], exception_name="RefusalNotBuilt"),
        _make_rejected_side_call("ours", corpus[1], exception_name="RefusalNotBuilt"),
        _make_rejected_side_call("reference", corpus[1], exception_name="RefusalEmpty"),
        _make_rejected_side_call("ours", corpus[2], exception_name="RefusalInconclusive"),
        _make_accepted_side_call("reference", corpus[2], {"x": arr_ok}),
        _make_accepted_side_call("ours", corpus[3], {"x": arr_wrong}),
        _make_accepted_side_call("reference", corpus[3], {"x": arr_ok}),
    ]
    _, man_opt = write_cell_evidence(
        store=store_opt,
        record_id="opt-refusal-v1",
        cell_id=cid_opt,
        run_id="run-opt-refusal-v1",
        per_input={
            # 0: both_rejected with matching refusal_code -> agree
            corpus[0]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt", "refusal_code": "RefusalNotBuilt"},
                "reference": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt", "refusal_code": "RefusalNotBuilt"},
            },
            # 1: both_rejected with mismatching refusal_code -> fail (refusal_code_mismatch)
            corpus[1]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt", "refusal_code": "RefusalNotBuilt"},
                "reference": {"accepted": False, "crashed": False, "reason": "RefusalEmpty", "refusal_code": "RefusalEmpty"},
            },
            # 2: ours typed refusal in rejects_with while reference accepted -> in_scope_refused (not in failing!)
            corpus[2]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalInconclusive: R3", "refusal_code": "RefusalInconclusive"},
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            },
            # 3: wrong answer -> failing
            corpus[3]: {
                "ours": {"accepted": True, "arrays": {"x": arr_wrong}},
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            },
        },
        corpus_sha256=csha_opt,
        input_sha256={"ours": corpus, "reference": corpus},
        compared_calls=calls_opt,
    )
    seed_passing_nc(store_opt, cat_opt, "opt-refusal-v1", "u1")
    assert validate_cell_evidence(man_opt, store=ParityStore(store_opt), corpus_sha256=csha_opt) == []
    jsonschema.validate(instance=man_opt, schema=ce_schema)
    g_opt = grade_parity_record(decl_opt, parity_store=store_opt, catalog_dir=cat_opt, track_run=False)
    cell_opt = g_opt.result["cells"][0]
    assert cell_opt["verdict"] == "fail"
    assert cell_opt["input_counts"] == {
        "total": 4,
        "agreeing": 1,
        "failing": 2,
        "missing": 0,
        "crashed": 0,
        "both_rejected": 1,
        "in_scope_refused": 1,
    }
    assert cell_opt["per_input_results"][corpus[0]] == {
        "agreed": True,
        "status": "both_rejected",
        "refusal_code": "RefusalNotBuilt",
    }
    assert cell_opt["per_input_results"][corpus[1]] == {
        "agreed": False,
        "status": "refusal_code_mismatch",
        "ours_refusal_code": "RefusalNotBuilt",
        "reference_refusal_code": "RefusalEmpty",
    }
    assert cell_opt["per_input_results"][corpus[2]] == {
        "agreed": False,
        "status": "in_scope_refused",
        "refusal_code": "RefusalInconclusive",
    }
    assert cell_opt["per_input_results"][corpus[3]] == {"agreed": False, "status": "disagree"}


# ---------------------------------------------------------------------------
# T3.2c: Dedicated Rust comment/header lexer (never Python ast.parse/tokenize)
# ---------------------------------------------------------------------------


def test_t32c_rust_lexer_never_calls_python_ast_or_tokenize_and_catches_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Python ast.parse/tokenize must never be called on .rs files")

    monkeypatch.setattr(ast, "parse", _forbid)
    monkeypatch.setattr(tokenize, "generate_tokens", _forbid)

    rust_clean_valid = (
        '//! @provenance upstream="https://arxiv.org/abs/1912.01106" relationship="clean_room" '
        'waiver_reason="published academic paper"\n'
        "// Normal math note with Rust lifetime and raw strings.\n"
        "pub fn orient<'a>(s: &'a str) -> i32 {\n"
        '    let _a = "// ported from upstream/foo.cpp:L12";\n'
        '    let _b = r#"/* copied from https://github.com/org/repo/blob/main/a.cpp */"#;\n'
        "    let _c = '/';\n"
        "    0\n"
        "}\n"
    )
    rec = parse_rust_provenance(rust_clean_valid, path="src/indirect.rs", module_name="indirect")
    assert rec is not None
    assert rec.relationship == "clean_room"
    assert rec.form == "header"
    assert rec.lineno == 1
    assert detect_undeclared_port_cues(rust_clean_valid, path="src/indirect.rs") == []
    assert find_cleanroom_source_contradictions(rust_clean_valid, path="src/indirect.rs") == []

    # Multi-line //! @provenance + nested block comment leak detection
    rust_leaky = (
        "//! @provenance\n"
        '//! upstream = "https://github.com/org/upstream"\n'
        '//! relationship = "clean_room"\n'
        '//! revision = "abc123"\n'
        '//! licence = "MIT"\n'
        "/* outer /* inner */\n"
        " * ported from kernel/predicates.cpp:L42\n"
        " */\n"
        "pub fn f() {}\n"
    )
    rec_leaky = parse_rust_provenance(rust_leaky, path="src/leaky.rs", module_name="leaky")
    assert rec_leaky is not None
    assert rec_leaky.revision == "abc123"
    assert rec_leaky.licence == "MIT"
    leaks = find_cleanroom_source_contradictions(rust_leaky, path="src/leaky.rs")
    assert len(leaks) >= 2
    assert any(ln == 7 for ln, _ in leaks)

    # Undeclared port cues in .rs comments
    rust_undeclared = "// Adapted from CGAL arrangement_2.h\npub fn g() {}\n"
    cues = detect_undeclared_port_cues(rust_undeclared, path="src/undeclared.rs")
    assert len(cues) == 1
    assert cues[0][0] == 1

    # Repo scan + linter: default extensions=(".py",) ignores .rs; extensions=(".py", ".rs") scans .rs
    pkg = tmp_path / "src"
    pkg.mkdir()
    (pkg / "clean.rs").write_text(rust_clean_valid, encoding="utf-8")
    (pkg / "leaky.rs").write_text(rust_leaky, encoding="utf-8")
    (pkg / "undeclared.rs").write_text(rust_undeclared, encoding="utf-8")

    # Default (.py only) -> 0 records, 0 issues (does not touch .rs)
    recs_py, errs_py = scan_repo_provenance(tmp_path)
    assert recs_py == [] and errs_py == []
    assert check_port_provenance(tmp_path) == []

    # With .rs enabled -> finds both provenance headers and lint issues without calling ast.parse/tokenize
    recs_rs, errs_rs = scan_repo_provenance(tmp_path, extensions=(".py", ".rs"))
    assert errs_rs == []
    assert {r.module_name for r in recs_rs} == {"clean", "leaky"}

    issues = check_port_provenance(tmp_path, extensions=(".py", ".rs"))
    by_pair = {(i.path.name, i.issue): i for i in issues}
    assert ("clean.rs", "port_provenance_undeclared") in by_pair
    assert ("leaky.rs", "clean_room_contradiction") in by_pair
    assert ("undeclared.rs", "port_provenance_missing") in by_pair
    assert by_pair[("leaky.rs", "clean_room_contradiction")].severity == IssueSeverity.ERROR
