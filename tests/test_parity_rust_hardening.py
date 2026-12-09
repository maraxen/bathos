"""Tests for Wave 2 Rust parity hardening (T3.2a, T3.2b, T3.2c) and Paper 1 compatibility."""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.resources
import json
import re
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
    FLAG_CODE_KEY_ABSENT,
    FLAG_CODE_KEY_MISMATCH,
    FLAG_ENV_INCOMPLETE,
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
        text, replaced = re.subn(
            r"^pool_critical\s*=.*$",
            f"pool_critical = {json.dumps(pool_critical)}",
            text,
            count=1,
            flags=re.MULTILINE,
        )
        assert replaced == 1, "expected pool_critical line in rendered test declaration"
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


def test_p1_multirun_pooling_preserves_in_scope_refused_and_bad_order(tmp_path: Path) -> None:
    corpus = sorted(hashlib.sha256(f"pool-cad-{i}".encode()).hexdigest() for i in range(3))
    arr_ok = np.array([1, 2], dtype=np.int64)
    arr_wrong = np.array([1, 9], dtype=np.int64)
    store_dir, cat_dir, decl_path, csha, cid = _setup_corpus_ws(
        tmp_path,
        record_id="opt-pooled-v1",
        corpus=corpus,
        rejects_with=["RefusalNotBuilt", "RefusalInconclusive", "RefusalEmpty"],
        report_in_scope_refused=True,
        compare_refusal_codes=True,
    )
    # Explicit None on cell_plan entry falls back to use_obj settings
    decl_text = decl_path.read_text(encoding="utf-8")
    assert decl_text
    write_run(
        Run(
            id="run-opt-pooled-v1-2",
            project_slug="repo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=declare_parity_record(decl_path, parity_store=store_dir).declaration_sha256,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            timestamp=datetime.now(UTC) + timedelta(minutes=6),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    # Run 1: all 3 inputs in_scope_refused
    calls_r1 = [
        _make_rejected_side_call("ours", corpus[0], exception_name="RefusalInconclusive"),
        _make_accepted_side_call("reference", corpus[0], {"x": arr_ok}),
        _make_rejected_side_call("ours", corpus[1], exception_name="RefusalInconclusive"),
        _make_accepted_side_call("reference", corpus[1], {"x": arr_ok}),
        _make_rejected_side_call("ours", corpus[2], exception_name="RefusalInconclusive"),
        _make_accepted_side_call("reference", corpus[2], {"x": arr_ok}),
    ]
    write_cell_evidence(
        store=store_dir,
        record_id="opt-pooled-v1",
        cell_id=cid,
        run_id="run-opt-pooled-v1",
        per_input={
            ik: {
                "ours": {
                    "accepted": False,
                    "crashed": False,
                    "reason": "RefusalInconclusive: r1",
                    "refusal_code": "RefusalInconclusive",
                },
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            }
            for ik in corpus
        },
        corpus_sha256=csha,
        input_sha256={"ours": corpus, "reference": corpus},
        compared_calls=calls_r1,
    )
    # Run 2: [0]=in_scope_refused, [1]=refusal_code_mismatch, [2]=disagree
    calls_r2 = [
        _make_rejected_side_call("ours", corpus[0], exception_name="RefusalInconclusive"),
        _make_accepted_side_call("reference", corpus[0], {"x": arr_ok}),
        _make_rejected_side_call("ours", corpus[1], exception_name="RefusalNotBuilt"),
        _make_rejected_side_call("reference", corpus[1], exception_name="RefusalEmpty"),
        _make_accepted_side_call("ours", corpus[2], {"x": arr_wrong}),
        _make_accepted_side_call("reference", corpus[2], {"x": arr_ok}),
    ]
    write_cell_evidence(
        store=store_dir,
        record_id="opt-pooled-v1",
        cell_id=cid,
        run_id="run-opt-pooled-v1-2",
        per_input={
            corpus[0]: {
                "ours": {
                    "accepted": False,
                    "crashed": False,
                    "reason": "RefusalInconclusive: r2",
                    "refusal_code": "RefusalInconclusive",
                },
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            },
            corpus[1]: {
                "ours": {"accepted": False, "crashed": False, "reason": "RefusalNotBuilt", "refusal_code": "RefusalNotBuilt"},
                "reference": {"accepted": False, "crashed": False, "reason": "RefusalEmpty", "refusal_code": "RefusalEmpty"},
            },
            corpus[2]: {
                "ours": {"accepted": True, "arrays": {"x": arr_wrong}},
                "reference": {"accepted": True, "arrays": {"x": arr_ok}},
            },
        },
        corpus_sha256=csha,
        input_sha256={"ours": corpus, "reference": corpus},
        compared_calls=calls_r2,
    )
    seed_passing_nc(store_dir, cat_dir, "opt-pooled-v1", "u1")
    graded = grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
    cell = graded.result["cells"][0]
    assert cell["input_counts"] == {
        "total": 3,
        "agreeing": 0,
        "failing": 2,
        "missing": 0,
        "crashed": 0,
        "both_rejected": 0,
        "in_scope_refused": 1,
    }
    assert cell["per_input_results"][corpus[0]]["status"] == "in_scope_refused"
    assert cell["per_input_results"][corpus[1]]["status"] == "refusal_code_mismatch"
    assert cell["per_input_results"][corpus[2]]["status"] == "disagree"


def test_p1_runtime_witness_protection_and_nested_secret_scrubbing() -> None:
    # Reserved framework blocks ('jax', 'torch', 'numpy') cannot be overwritten
    with compared_call(
        side="ours",
        frameworks=["numpy"],
        runtime_witness={"jax": {"x64_enabled": True}, "rust_kernel": {"profile": "release"}},
    ) as cc_reserved:
        cc_reserved.call(lambda x: x, 1)
    rec_res = cc_reserved.records[0]
    assert rec_res["runtime"]["jax"] == {"status": "not_applicable"}
    assert rec_res["runtime"]["rust_kernel"]["fields"]["profile"]["value"] == "release"
    assert rec_res["runtime"]["witness_collision"]["fields"]["jax"]["status"] == "failed:reserved_runtime_block"
    assert rec_res["runtime_complete"] is False

    # Nested list/dict secrets and secret field names are scrubbed fail-closed
    secret_val = "password=" + "synthetic_test_val"
    with compared_call(
        side="ours",
        frameworks=["none"],
        runtime_witness={
            "args": [f"--{secret_val}"],
            "nested": {"inner": secret_val},
            "api_token": "plainvalue",
        },
    ) as cc_sec:
        cc_sec.call(lambda x: x, 1)
    fields = cc_sec.records[0]["runtime"]["rust_kernel"]["fields"]
    assert fields["args"]["status"] == "failed:secret_in_args"
    assert fields["nested"]["status"] == "failed:secret_in_inner"
    assert fields["api_token"]["status"] == "failed:secret_in_api_token"
    assert cc_sec.records[0]["runtime_complete"] is False
    assert secret_val not in json.dumps(fields)


def test_p1_executable_code_key_binding_and_g06_forged_digest_rejected(tmp_path: Path) -> None:
    exe1 = tmp_path / "kernel_bin"
    exe1.write_bytes(b"ELF-kernel-v1")
    sha1 = hashlib.sha256(b"ELF-kernel-v1").hexdigest()
    sha2 = hashlib.sha256(b"ELF-kernel-v2").hexdigest()
    inp_sha = hashlib.sha256(b"inp-exe").hexdigest()

    # Missing binary cannot pass even with hex digest or dict
    missing_exe = tmp_path / "does_not_exist"
    with compared_call(side="ours", frameworks=["other"]) as cc_miss:
        cc_miss.record_executable(missing_exe, input_sha256=inp_sha, exit_status=0, output_sha256="1" * 64, code_key=sha1)
        cc_miss.record_executable(
            missing_exe,
            input_sha256=inp_sha,
            exit_status=0,
            output_sha256="1" * 64,
            code_key={"status": "ok", "code_digest": sha1},
        )
    assert cc_miss.records[0]["code_key"] == {"status": "absent", "reason": "failed:no_source_file"}
    assert cc_miss.records[1]["code_key"] == {"status": "absent", "reason": "failed:no_source_file"}

    # Mismatched hex, conflicting digest fields, and file_hash spoofing are refused
    with compared_call(side="ours", frameworks=["other"]) as cc_bad_ck:
        cc_bad_ck.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256="1" * 64, code_key=sha2)
        cc_bad_ck.record_executable(
            exe1,
            input_sha256=inp_sha,
            exit_status=0,
            output_sha256="1" * 64,
            code_key={"status": "ok", "code_digest": sha1, "executable_sha256": sha2},
        )
        cc_bad_ck.record_executable(
            exe1,
            input_sha256=inp_sha,
            exit_status=0,
            output_sha256="1" * 64,
            code_key={"status": "ok", "provider": "file_hash", "code_digest": sha1},
        )
    assert cc_bad_ck.records[0]["code_key"] == {"status": "absent", "reason": "executable_digest_mismatch"}
    assert cc_bad_ck.records[1]["code_key"] == {"status": "absent", "reason": "executable_digest_mismatch"}
    assert cc_bad_ck.records[2]["code_key"] == {"status": "absent", "reason": "invalid_code_key"}

    # Forged manifest row where code_digest != entry.file_sha256 fails G06
    store, cat, decl_path, decl = _setup_live_ws(tmp_path / "ws_forged", pool_critical=[])
    env_ok = _store_env_blob(store, {"env_completeness": "complete", "groups": {}})
    scores = np.array([1.0, 2.0], dtype=np.float32)
    scores_sha = digest_value(scores)
    ref_call = [
        dict(r, input_sha256=inp_sha)
        for r in matching_both_sides({"scores": scores}, {"scores": scores})
        if r["side"] == "reference"
    ]
    with compared_call(side="ours", frameworks=["other"]) as cc_forged:
        cc_forged.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=True)
    forged_ours = dict(cc_forged.records[0])
    forged_ck = dict(forged_ours["code_key"])
    forged_ck["code_digest"] = sha2
    forged_ck["executable_sha256"] = sha2
    forged_ours["code_key"] = forged_ck
    _add_exe_run(
        store,
        cat,
        decl,
        decl_path,
        "run-forged-1",
        calls=[forged_ours] + ref_call,
        env_blob_sha256=env_ok,
        input_sha=inp_sha,
        scores=scores,
    )
    seed_passing_nc(store, cat, "demo-record-v1", decl["use"][0]["id"])
    graded_forged = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    cell_forged = graded_forged.result["cells"][0]
    assert cell_forged["verdict"] == "inconclusive"
    assert FLAG_CODE_KEY_ABSENT in cell_forged["flags"]

    # Valid executable row includes provider in _evidence runs output
    store_p, cat_p, decl_path_p, decl_p = _setup_live_ws(tmp_path / "ws_prov", pool_critical=[])
    env_p = _store_env_blob(store_p, {"env_completeness": "complete", "groups": {}})
    with compared_call(side="ours", frameworks=["other"]) as cc_ok:
        cc_ok.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=True)
    _add_exe_run(
        store_p,
        cat_p,
        decl_p,
        decl_path_p,
        "run-prov-1",
        calls=cc_ok.records + ref_call,
        env_blob_sha256=env_p,
        input_sha=inp_sha,
        scores=scores,
    )
    seed_passing_nc(store_p, cat_p, "demo-record-v1", decl_p["use"][0]["id"])
    graded_p = grade_parity_record(decl_path_p, parity_store=store_p, catalog_dir=cat_p, track_run=False)
    cell_p = graded_p.result["cells"][0]
    assert cell_p["verdict"] == "pass"
    code_keys = cell_p["env_evidence"][0]["code_keys"]
    assert any(k.get("provider") == "executable_sha256" and k.get("scope") == "executable" for k in code_keys)


def test_p1_plugins_status_empty_missing_pool_critical_and_p2_rust_fixes(tmp_path: Path) -> None:
    # _static_pool_critical_signature preserves plugins status/probe_error when plugins == {}
    sig_failed = _static_pool_critical_signature(
        {"groups": {"plugins": {"status": "failed:probe_incomplete", "plugins": {}}}}
    )
    sig_ok = _static_pool_critical_signature(
        {"groups": {"plugins": {"status": "captured", "plugins": {}}}}
    )
    assert sig_failed is not None and sig_ok is not None and sig_failed != sig_ok

    # _lookup_dotted_in_mapping resolves env.<VAR>
    sig_env1 = _static_pool_critical_signature(
        {"groups": {"env": {"values": {"LOOK_SURVEY": "1"}}}},
        pool_critical=["env.LOOK_SURVEY"],
    )
    sig_env2 = _static_pool_critical_signature(
        {"groups": {"env": {"values": {"LOOK_SURVEY": "0"}}}},
        pool_critical=["env.LOOK_SURVEY"],
    )
    assert sig_env1 is not None and sig_env2 is not None and sig_env1 != sig_env2

    # Single run omitting declared custom pool_critical OR with failed plugins -> FLAG_ENV_INCOMPLETE
    scores = np.array([1.0, 2.0], dtype=np.float32)
    scores_sha = digest_value(scores)
    inp_sha = hashlib.sha256(b"inp-pc").hexdigest()
    exe1 = tmp_path / "pc_exe"
    exe1.write_bytes(b"ELF-pc")
    ref_call = [
        dict(r, input_sha256=inp_sha)
        for r in matching_both_sides({"scores": scores}, {"scores": scores})
        if r["side"] == "reference"
    ]
    for case_name, pc_keys, blob_payload in (
        ("missing_custom_pc", ["rustc_version"], {"env_completeness": "complete", "groups": {}}),
        (
            "failed_plugin_status",
            ["rustc_version"],
            {
                "env_completeness": "complete",
                "groups": {
                    "plugins": {
                        "status": "failed:probe_incomplete",
                        "plugins": {"rust_kernel": {"status": "captured", "fields": {"rustc_version": "1.100"}}},
                    }
                },
            },
        ),
    ):
        store, cat, decl_path, decl = _setup_live_ws(tmp_path / case_name, pool_critical=pc_keys)
        env_sha = _store_env_blob(store, blob_payload)
        with compared_call(side="ours", frameworks=["other"]) as cc:
            cc.record_executable(exe1, input_sha256=inp_sha, exit_status=0, output_sha256=scores_sha, code_key=True)
        _add_exe_run(
            store,
            cat,
            decl,
            decl_path,
            f"run-{case_name}",
            calls=cc.records + ref_call,
            env_blob_sha256=env_sha,
            input_sha=inp_sha,
            scores=scores,
        )
        seed_passing_nc(store, cat, "demo-record-v1", decl["use"][0]["id"])
        res = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        cell = res.result["cells"][0]
        assert cell["verdict"] == "inconclusive"
        assert FLAG_ENV_INCOMPLETE in cell["flags"]

    # P2: anchored exit_status in is_typed_refusal_in_rejects_with
    assert not is_typed_refusal_in_rejects_with({"status": "rejected", "reason": "note: exit_status=2"}, [2])
    assert is_typed_refusal_in_rejects_with({"status": "rejected", "reason": "exit_status=2: refused"}, [2])

    # P2: /*! \n * @provenance ... \n */ parsed while /* \n * @provenance ... \n */ ignored
    inner_block = (
        "/*!\n"
        ' * @provenance upstream="https://github.com/org/up"\n'
        ' * relationship="clean_room"\n'
        ' * waiver_reason="published paper"\n'
        " */\n"
        "pub fn ok() {}\n"
    )
    rec_inner = parse_rust_provenance(inner_block, path="src/inner_block.rs", module_name="inner_block")
    assert rec_inner is not None
    assert rec_inner.lineno == 2
    assert rec_inner.relationship == "clean_room"

    outer_block = (
        "/*\n"
        ' * @provenance upstream="https://github.com/org/up"\n'
        ' * relationship="clean_room"\n'
        ' * waiver_reason="published paper"\n'
        " */\n"
        "pub fn ignored() {}\n"
    )
    assert parse_rust_provenance(outer_block, path="src/outer_block.rs", module_name="outer_block") is None

    # P2: Cargo target/ directory excluded from provenance scan
    cargo_root = tmp_path / "cargo_proj"
    (cargo_root / "src").mkdir(parents=True)
    (cargo_root / "target").mkdir(parents=True)
    (cargo_root / "src" / "lib.rs").write_text(inner_block, encoding="utf-8")
    (cargo_root / "target" / "gen.rs").write_text("// Adapted from upstream foo.cpp\n", encoding="utf-8")
    recs_c, errs_c = scan_repo_provenance(cargo_root, extensions=(".py", ".rs"))
    assert errs_c == []
    assert [r.module_name for r in recs_c] == ["lib"]
    assert check_port_provenance(cargo_root, extensions=(".py", ".rs")) == [
        issue for issue in check_port_provenance(cargo_root, extensions=(".py", ".rs")) if "target" not in issue.path.parts
    ]
    assert not any("target" in issue.path.parts for issue in check_port_provenance(cargo_root, extensions=(".py", ".rs")))
