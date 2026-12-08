"""Tests for WP16: supplementary-check extension contract (Spec 261123 §3.9, §12.2 WP16)."""

from __future__ import annotations

import copy
import hashlib
import importlib.resources
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import jsonschema
import numpy as np
import pytest

import bathos.parity.grader as grader_mod
from bathos.catalog import init_catalog, write_run
from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode
from bathos.parity.badge import render_t0, render_t1
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_core import GradeContext
from bathos.parity.schema import compute_cell_id, validate_declaration, validate_result_structure
from bathos.parity.supplementary import (
    ControlOutcome,
    SupplementaryCheckError,
    SupplementaryCheckHandlers,
    SupplementaryCheckRegistry,
    SupplementaryNoRelaxError,
    apply_supplementary_checks,
    assert_no_relax_invariant,
    evaluate_check_admissibility,
    install_supplementary_context_hook,
    make_supplementary_context_hook,
    parse_supplementary_checks,
    record_supplementary_results,
    resolve_impl_callable,
    uninstall_supplementary_context_hook,
    validate_supplementary_check,
)
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed, render_test_declaration


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    decl_path = repo / "demo.parity.bth.toml"
    raw = render_test_declaration("wp16-demo-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    decl_path.write_text(raw, encoding="utf-8")
    return repo, store, cat, decl_path, tomllib.loads(raw)


def _anchored(decl_path: Path, run_id: str) -> Run:
    return Run(
        project_slug="demo",
        command="bth run ev.py",
        argv=[],
        git_hash="0" * 40,
        git_branch="main",
        git_dirty=False,
        id=run_id,
        exit_code=0,
        status="completed",
        outcome="pass",
        epistemic_class="confirmatory",
        stage_name="validation",
        env_completeness="complete",
        declaration_blob_sha256=_sha_of(decl_path),
        timestamp=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )


def _sample_check(
    check_id: str = "sup-sym",
    *,
    targets: list[str] | None = None,
    impl: str = "tests/parity/sup.py::check_sym@1234abcd",
    pos_kind: str = "reference_self",
    pos_impl: str = "tests/parity/pos.py::pos_fixture@1234abcd",
    neg_impl: str = "tests/parity/mutants.py::defect@1234abcd",
    neg_expect: str = "fail",
) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": "supplementary",
        "kind": "invariant",
        "impl": impl,
        "targets": targets or ["cell:*"],
        "positive_control": {"kind": pos_kind, "impl": pos_impl},
        "negative_control": {"kind": "mutant", "impl": neg_impl, "expect": neg_expect},
        "proposed_by": "jdg_1122334455667788",
    }


def test_supplementary_errors_registered_in_errors_py() -> None:
    assert "SupplementaryCheckError" in EXCEPTION_TO_CODE
    assert "SupplementaryNoRelaxError" in EXCEPTION_TO_CODE
    assert (
        EXCEPTION_TO_CODE["SupplementaryCheckError"] == BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR
    )
    assert RESOLUTION_HINTS[BathosErrorCode.PARITY_SUPPLEMENTARY_ERROR].strip()


def test_check_registration_and_validation(tmp_path: Path) -> None:
    reg = SupplementaryCheckRegistry()
    chk = _sample_check()
    spec = reg.register(chk, evaluation_cell_ids={"deadbeef00000001"})
    assert spec.id == "sup-sym"
    assert spec.status == "supplementary"
    assert reg.get("sup-sym") == spec

    # Duplicate registration refused unless replace=True
    with pytest.raises(SupplementaryCheckError, match="already registered"):
        reg.register(chk)

    # Positive control cannot be an evaluation cell
    bad_pos_kind = _sample_check("sup-bad-pos", pos_kind="evaluation_cell")
    issues = validate_supplementary_check(bad_pos_kind)
    assert issues
    with pytest.raises(SupplementaryCheckError):
        reg.register(bad_pos_kind)

    bad_pos_target = _sample_check("sup-bad-pos2", pos_impl="deadbeef00000001")
    with pytest.raises(SupplementaryCheckError):
        reg.register(bad_pos_target, evaluation_cell_ids={"deadbeef00000001"})

    # Negative control must expect fail
    bad_neg = _sample_check("sup-bad-neg", neg_expect="pass")
    with pytest.raises(SupplementaryCheckError):
        reg.register(bad_neg)

    # Round-trip declaration schema validation with [[check]]
    _repo, _store, _cat, decl_path, decl = _workspace(tmp_path)
    decl["check"] = [chk]
    assert validate_declaration(decl) == []
    parsed = parse_supplementary_checks(decl)
    assert len(parsed) == 1 and parsed[0].id == "sup-sym"
    schema = json.loads(
        importlib.resources.files("bathos")
        .joinpath("schemas", "parity_declaration.v1.json")
        .read_text(encoding="utf-8")
    )
    jsonschema.validate(instance=decl, schema=schema)
    _ = decl_path


def test_admissibility_runner_accepts_clean_pos_pass_and_neg_fail() -> None:
    chk = _sample_check()
    handlers = SupplementaryCheckHandlers(
        check_fn=lambda payload: bool(payload.get("symmetric", False)),
        positive_control_fn=lambda: {"symmetric": True},
        negative_control_fn=lambda: {"symmetric": False},
    )
    adm = evaluate_check_admissibility(chk, handlers=handlers)
    assert adm.admissible is True
    assert adm.reason == "admitted"
    assert adm.positive_control_passed is True
    assert adm.negative_control_failed is True
    assert adm.n_crashed == 0


def test_nc1_planted_defect_does_not_fail_is_inadmissible_and_no_effect() -> None:
    chk = _sample_check()
    handlers = SupplementaryCheckHandlers(
        check_fn=lambda _payload: True,  # passes even on planted defect!
        positive_control_fn=lambda: {"x": 1.0},
        negative_control_fn=lambda: {"x": 2.0},
    )
    adm = evaluate_check_admissibility(chk, handlers=handlers)
    assert adm.admissible is False
    assert adm.positive_control_passed is True
    assert adm.negative_control_failed is False
    assert adm.n_crashed == 0
    assert "negative_control_did_not_fail" in adm.reason

    cells = [
        {
            "cell_id": "c1",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "pass",
            "flags": [],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": ["within_tolerance"],
            "declared_kind": "within_tolerance",
        }
    ]
    res = apply_supplementary_checks(cells, {"check": [chk]}, handlers_by_id={"sup-sym": handlers})
    assert cells[0]["verdict"] == "pass"
    assert res["checks_admissibility"][0]["admissible"] is False
    assert res["supplementary"][0]["verdict"] == "not_applied"


def test_nc2_detection_by_crash_is_inadmissible() -> None:
    chk_exc = _sample_check("sup-crash-exc")

    def _raise_defect() -> dict[str, Any]:
        raise RuntimeError("shape mismatch in planted mutant")

    adm_exc = evaluate_check_admissibility(
        chk_exc,
        handlers=SupplementaryCheckHandlers(
            check_fn=lambda p: bool(p["ok"]),
            positive_control_fn=lambda: {"ok": True},
            negative_control_fn=_raise_defect,
        ),
    )
    assert adm_exc.admissible is False
    assert adm_exc.n_crashed >= 1
    assert adm_exc.negative_control_failed is False
    assert "crash" in adm_exc.reason

    # NaN / Inf in planted defect output also counts as a crash (n_crashed > 0)
    chk_nan = _sample_check("sup-crash-nan")
    adm_nan = evaluate_check_admissibility(
        chk_nan,
        handlers=SupplementaryCheckHandlers(
            check_fn=lambda vals: {"passed": bool(np.all(np.isfinite(vals))), "values": vals},
            positive_control_fn=lambda: np.array([1.0, 2.0]),
            negative_control_fn=lambda: np.array([1.0, np.nan]),
        ),
    )
    assert adm_nan.admissible is False
    assert adm_nan.n_crashed >= 1
    assert adm_nan.negative_control_failed is False

    # Passing cell must remain unaffected
    cells = [
        {
            "cell_id": "c1",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "pass",
            "flags": [],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": ["within_tolerance"],
            "declared_kind": "within_tolerance",
        }
    ]
    apply_supplementary_checks(
        cells,
        {"check": [chk_exc]},
        handlers_by_id={
            "sup-crash-exc": SupplementaryCheckHandlers(
                check_fn=lambda _c: False,
                positive_control_fn=lambda: {"ok": True},
                negative_control_fn=_raise_defect,
            )
        },
    )
    assert cells[0]["verdict"] == "pass"


def test_nc3_positive_control_fails_is_inadmissible() -> None:
    chk = _sample_check("sup-pos-fail")
    handlers = SupplementaryCheckHandlers(
        check_fn=lambda p: bool(p["ok"]),
        positive_control_fn=lambda: {"ok": False},
        negative_control_fn=lambda: {"ok": False},
    )
    adm = evaluate_check_admissibility(chk, handlers=handlers)
    assert adm.admissible is False
    assert adm.positive_control_passed is False
    assert "positive_control_failed" in adm.reason

    cells = [
        {
            "cell_id": "c1",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "pass",
            "flags": [],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": ["within_tolerance"],
            "declared_kind": "within_tolerance",
        }
    ]
    apply_supplementary_checks(cells, {"check": [chk]}, handlers_by_id={"sup-pos-fail": handlers})
    assert cells[0]["verdict"] == "pass"


def test_nc4_supplementary_pass_on_required_fail_stays_fail_and_no_relax_invariant() -> None:
    chk = _sample_check("sup-pass-on-fail")
    handlers = SupplementaryCheckHandlers(
        check_fn=lambda _cell: True,
        positive_control_fn=lambda: {"ok": True},
        negative_control_fn=lambda: {"ok": False},
    )

    def _check_with_control(payload: Any) -> bool:
        if isinstance(payload, dict) and "ok" in payload:
            return bool(payload["ok"])
        return True

    handlers = SupplementaryCheckHandlers(
        check_fn=_check_with_control,
        positive_control_fn=lambda: {"ok": True},
        negative_control_fn=lambda: {"ok": False},
    )
    cells = [
        {
            "cell_id": "c-fail",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "fail",
            "flags": ["kind_shortfall"],
            "metric_values": {"max_abs_diff": 0.5},
            "tolerance_ref": "t1",
            "achieved_kinds": [],
            "declared_kind": "within_tolerance",
        },
        {
            "cell_id": "c-inc",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "inconclusive",
            "flags": ["run_failed"],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": [],
            "declared_kind": "within_tolerance",
        },
        {
            "cell_id": "c-notrun",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "not_run",
            "flags": [],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": [],
            "declared_kind": "within_tolerance",
        },
    ]
    res = apply_supplementary_checks(
        cells, {"check": [chk]}, handlers_by_id={"sup-pass-on-fail": handlers}
    )
    assert res["checks_admissibility"][0]["admissible"] is True
    assert cells[0]["verdict"] == "fail"
    assert cells[1]["verdict"] == "inconclusive"
    assert cells[2]["verdict"] == "not_run"

    # Explicit no-relax assertion catches attempted relaxation
    before = copy.deepcopy(cells)
    bad_after = copy.deepcopy(cells)
    bad_after[0]["verdict"] = "pass"
    with pytest.raises(SupplementaryNoRelaxError):
        assert_no_relax_invariant(before, bad_after)


def test_admissible_failing_supplementary_check_marks_pass_cells_contested_and_file_impl_e2e(
    tmp_path: Path,
) -> None:
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    # Write real Python module on disk referenced by file::attr@sha
    sup_file = repo / "sup_impl.py"
    sup_file.write_text(
        "def check_sym(target):\n"
        "    if 'symmetric' in target:\n"
        "        return bool(target['symmetric'])\n"
        "    # Real cell fails supplementary invariant\n"
        "    return False\n\n"
        "def pos_ctrl():\n"
        "    return {'symmetric': True}\n\n"
        "def neg_ctrl():\n"
        "    return {'symmetric': False}\n",
        encoding="utf-8",
    )
    f_sha = hashlib.sha256(sup_file.read_bytes()).hexdigest()[:12]
    sup_toml = (
        "\n[[check]]\n"
        'id = "sup-sym-e2e"\n'
        'status = "supplementary"\n'
        'kind = "invariant"\n'
        f'impl = "{sup_file.as_posix()}::check_sym@{f_sha}"\n'
        'targets = ["cell:*"]\n'
        f'positive_control = {{ kind = "reference_self", impl = "{sup_file.as_posix()}::pos_ctrl@{f_sha}" }}\n'
        f'negative_control = {{ kind = "mutant", impl = "{sup_file.as_posix()}::neg_ctrl@{f_sha}", expect = "fail" }}\n'
        'proposed_by = "jdg_1122334455667788"\n'
    )
    decl_path.write_text(decl_path.read_text(encoding="utf-8") + sup_toml, encoding="utf-8")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, "wp16-demo-v1", decl_sha=_sha_of(decl_path))

    run = _anchored(decl_path, "run-supp-e2e")
    write_run(run, cat)
    ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    write_cell_evidence(
        store=store,
        record_id="wp16-demo-v1",
        cell_id=_cell_id(decl),
        run_id=run.id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides(ours_arr, ref_arr),
    )

    sink: dict[str, Any] = {}
    hook = make_supplementary_context_hook(base_dir=repo, results_out=sink)
    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        context_hooks=(hook,),
    )

    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell["verdict"] == "contested"
    assert "supplementary_failed:sup-sym-e2e" in cell["flags"]
    assert grade.result["clauses"][0]["axes"]["result"]["value"] == "CONTESTED"
    assert sink["checks_admissibility"][0]["admissible"] is True
    assert sink["supplementary"][0]["verdict"] == "fail"

    # Verify result schema and badge rendering for CONTESTED + contested (1)
    grade.result["checks_admissibility"] = sink["checks_admissibility"]
    grade.result["supplementary"] = sink["supplementary"]
    assert validate_result_structure(grade.result) == []
    report_body = {
        "record_id": grade.result["record_id"],
        "record_sha256": grade.result["record_sha256"],
        "tool": {
            "name": "demo",
            "repo": "https://github.com/bathos-tests/impl",
            "commit": "0" * 40,
        },
        "reference": decl["reference"][0],
        "parity_metadata": {
            "mode": decl["parity"]["mode"],
            "instrumentation": decl["parity"]["instrumentation"],
        },
        "cells": grade.result["cells"],
        "supplementary": grade.result["supplementary"],
        "checks_admissibility": grade.result["checks_admissibility"],
        "cell_counts": grade.result["cell_counts"],
        "clauses": grade.result["clauses"],
        "gates": grade.result["gates"],
        "prior_records_on_pair": grade.result["prior_records_on_pair"],
        "evidence_level": "self_reported",
    }
    t1 = render_t1(report_body, "0" * 64)
    t0 = render_t0(report_body, hashlib.sha256(t1.encode("utf-8")).hexdigest())
    assert "CONTESTED" in t0
    assert "contested (1)" in t1

    # Also test install_supplementary_context_hook + grade_parity_record(verify=True)
    orig_ctx_hooks = list(grader_mod._REGISTERED_CONTEXT_HOOKS)
    installed = None
    try:
        installed = install_supplementary_context_hook(base_dir=repo)
        g2 = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-12-01T12:30:00Z",
            track_run=False,
        )
        assert g2.result["cells"][0]["verdict"] == "contested"
        g2_verify = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            verify=True,
        )
        assert g2_verify.verified is True
    finally:
        if installed is not None:
            uninstall_supplementary_context_hook(installed)
        grader_mod._REGISTERED_CONTEXT_HOOKS[:] = orig_ctx_hooks
    _ = ControlOutcome(passed=True, n_crashed=0)


def test_resolve_impl_callable_sha_pin_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-4: fail closed on malformed @sha pins and enforce @sha on dotted module imports."""
    mod_file = tmp_path / "wp16_pin_probe_mod.py"
    mod_file.write_text("def check_fn(x):\n    return True\n", encoding="utf-8")
    good_sha = hashlib.sha256(mod_file.read_bytes()).hexdigest()

    # Valid file pin works
    fn = resolve_impl_callable(f"{mod_file.as_posix()}::check_fn@{good_sha[:12]}")
    assert fn({}) is True

    # Malformed pins on file imports MUST fail closed with SupplementaryCheckError
    for bad_tag in ("", "12345", "nothex", "12345z", "a" * 65):
        with pytest.raises(SupplementaryCheckError):
            resolve_impl_callable(f"{mod_file.as_posix()}::check_fn@{bad_tag}")

    # Dotted module import MUST enforce @sha against inspect.getsourcefile(module)
    monkeypatch.syspath_prepend(str(tmp_path))
    fn_mod = resolve_impl_callable(f"wp16_pin_probe_mod:check_fn@{good_sha[:10]}")
    assert fn_mod({}) is True

    wrong_sha = ("0" if good_sha[0] != "0" else "1") + good_sha[1:12]
    with pytest.raises(SupplementaryCheckError, match="sha pin mismatch"):
        resolve_impl_callable(f"wp16_pin_probe_mod:check_fn@{wrong_sha}")

    for bad_tag in ("", "abcde", "zzzzzz"):
        with pytest.raises(SupplementaryCheckError):
            resolve_impl_callable(f"wp16_pin_probe_mod:check_fn@{bad_tag}")


def test_assert_no_relax_invariant_flags_and_frozen_fields() -> None:
    """P1-3: dropping pre-existing flags or mutating n/nondegeneracy/run_verdicts/input_counts raises."""
    base_cell = {
        "cell_id": "c1",
        "component_id": "model",
        "use_id": "u1",
        "verdict": "fail",
        "flags": ["kind_shortfall"],
        "metric_values": {"max_abs_diff": 0.5},
        "tolerance_ref": "t1",
        "achieved_kinds": [],
        "declared_kind": "within_tolerance",
        "n": 4,
        "nondegeneracy": {"status": "passed"},
        "run_verdicts": [{"run_id": "r1", "verdict": "fail"}],
        "input_counts": {"ours": 4, "reference": 4},
    }
    # Adding a flag on contested/fail is fine
    ok_after = copy.deepcopy(base_cell)
    ok_after["flags"].append("supplementary_failed:sup-1")
    assert_no_relax_invariant([base_cell], [ok_after])

    # Dropping a pre-existing flag (e.g. kind_shortfall) MUST raise
    dropped_flag = copy.deepcopy(base_cell)
    dropped_flag["flags"] = []
    with pytest.raises(SupplementaryNoRelaxError, match="dropped"):
        assert_no_relax_invariant([base_cell], [dropped_flag])

    # Mutating any frozen field MUST raise
    mutations: dict[str, Any] = {
        "n": 99,
        "nondegeneracy": {"status": "failed"},
        "run_verdicts": [{"run_id": "r1", "verdict": "pass"}],
        "input_counts": {"ours": 1, "reference": 1},
    }
    for key, bad_val in mutations.items():
        mutated = copy.deepcopy(base_cell)
        mutated[key] = bad_val
        with pytest.raises(SupplementaryNoRelaxError, match=key):
            assert_no_relax_invariant([base_cell], [mutated])


def test_untrusted_check_fn_receives_readonly_declaration_and_context() -> None:
    """P1-3: untrusted check_fn cannot mutate declaration or context accumulators."""
    seen_types: list[type[Any]] = []

    def _tampering_check(target: Any, decl: Any, ctx: Any) -> bool:
        if isinstance(target, dict) and "ok" in target:
            return bool(target["ok"])
        seen_types.append(type(decl))
        # Attempt in-place mutations on declaration & context; must raise TypeError
        with pytest.raises(TypeError):
            decl["check"][0]["status"] = "required"
        with pytest.raises(TypeError):
            decl["extra"] = "tampered"
        if ctx is not None:
            with pytest.raises((TypeError, AttributeError)):
                ctx.supplementary_results["checks_admissibility"] = []
        return True

    decl: dict[str, Any] = {
        "check": [_sample_check("sup-ro")],
        "use": [{"id": "u1"}],
    }
    ctx = SimpleNamespace(supplementary_results={})
    cells = [
        {
            "cell_id": "c1",
            "component_id": "model",
            "use_id": "u1",
            "verdict": "pass",
            "flags": [],
            "metric_values": {},
            "tolerance_ref": "t1",
            "achieved_kinds": ["within_tolerance"],
            "declared_kind": "within_tolerance",
            "n": 1,
            "nondegeneracy": {"status": "ok"},
            "run_verdicts": [],
            "input_counts": {},
        }
    ]
    res = apply_supplementary_checks(
        cells,
        decl,
        handlers_by_id={
            "sup-ro": SupplementaryCheckHandlers(
                check_fn=_tampering_check,
                positive_control_fn=lambda: {"ok": True},
                negative_control_fn=lambda: {"ok": False},
            )
        },
        context=ctx,  # type: ignore[arg-type]
    )
    assert seen_types == [MappingProxyType]
    assert decl["check"][0]["status"] == "supplementary"
    assert "extra" not in decl
    assert res["supplementary"][0]["verdict"] == "pass"


def test_hook_extracts_evaluation_cell_ids_and_accumulates_to_context(tmp_path: Path) -> None:
    """P0-4: hook rejects positive_control referencing cell_plan cell_id and writes to context."""
    _repo, store, _cat, _decl_path, decl = _workspace(tmp_path)
    planned_cid = _cell_id(decl)
    bad_decl = copy.deepcopy(decl)
    bad_decl["check"] = [_sample_check("sup-bad-eval-ref", pos_impl=f"cell:{planned_cid}")]

    hook = make_supplementary_context_hook(
        handlers_by_id={
            "sup-bad-eval-ref": SupplementaryCheckHandlers(
                check_fn=lambda _c: True,
                positive_control_fn=lambda: True,
                negative_control_fn=lambda: False,
            )
        }
    )
    ctx_with_acc = SimpleNamespace(
        record_id="wp16-demo-v1",
        store_root=store,
        ledger_high_water_mark=None,
        ledger_entries=(),
        runs_by_id={},
        supplementary_results={},
        checks_admissibility=[],
        supplementary=[],
    )
    with pytest.raises(SupplementaryCheckError, match="evaluation cell"):
        hook({"cell_id": planned_cid, "verdict": "pass", "flags": []}, bad_decl, ctx_with_acc)  # type: ignore[arg-type]

    # Valid check accumulates structured records onto context AND works with plain GradeContext
    good_decl = copy.deepcopy(decl)
    good_decl["check"] = [_sample_check("sup-acc")]
    handlers = {
        "sup-acc": SupplementaryCheckHandlers(
            check_fn=lambda p: bool(p["ok"]) if isinstance(p, dict) and "ok" in p else False,
            positive_control_fn=lambda: {"ok": True},
            negative_control_fn=lambda: {"ok": False},
        )
    }
    good_hook = make_supplementary_context_hook(handlers_by_id=handlers)
    cell = {
        "cell_id": planned_cid,
        "component_id": "model",
        "use_id": "score-main",
        "verdict": "pass",
        "flags": [],
        "metric_values": {},
        "tolerance_ref": "t1",
        "achieved_kinds": ["within_tolerance"],
        "declared_kind": "within_tolerance",
        "n": 1,
        "nondegeneracy": {},
        "run_verdicts": [],
        "input_counts": {},
    }
    good_hook(cell, good_decl, ctx_with_acc)  # type: ignore[arg-type]
    assert cell["verdict"] == "contested"
    assert ctx_with_acc.supplementary_results["checks_admissibility"][0]["admissible"] is True
    assert ctx_with_acc.supplementary_results["supplementary"][0]["verdict"] == "fail"
    assert ctx_with_acc.checks_admissibility[0]["check_id"] == "sup-acc"
    assert ctx_with_acc.supplementary[0]["failing_cell_ids"] == [planned_cid]

    # Older GradeContext stub without optional accumulator attributes remains compatible
    plain_ctx = GradeContext(
        record_id="wp16-demo-v1",
        store_root=store,
        ledger_high_water_mark=None,
        ledger_entries=(),
    )
    cell2 = copy.deepcopy(cell)
    cell2["verdict"] = "pass"
    cell2["flags"] = []
    good_hook(cell2, good_decl, plain_ctx)
    assert cell2["verdict"] == "contested"

    # Direct record_supplementary_results check
    sink: dict[str, Any] = {}
    record_supplementary_results(
        plain_ctx,
        checks_admissibility=ctx_with_acc.checks_admissibility,
        supplementary=ctx_with_acc.supplementary,
        results_out=sink,
    )
    assert sink["checks_admissibility"][0]["check_id"] == "sup-acc"
