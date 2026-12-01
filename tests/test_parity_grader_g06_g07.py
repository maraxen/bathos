"""WP05a part B: G06 (our code key) and G07 (environment, runtime, git state, pin snapshot).

These tests do NOT install the code-key seed: the key comes from the stored WP56 loaded-files row, found
through the deferred pointer in each run's compared-call records, exactly as grading reads it.

Not covered, because the inputs are not recorded by a run today: reference revisions (commit and release
forms), ``chained_record`` sub-rules, a dirty reference checkout, the stored-patch alternative to a pin
snapshot. See ``bathos.parity.grader_env``.
"""

from __future__ import annotations

import copy
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import both_sides
from tests._parity_env_seed import write_pin_copy
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import _anchored, _cell, _cell_id, _workspace

_SHA = "1" * 64
_POINTER = {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": "aminx"}


@pytest.fixture(autouse=True)
def _scaffold(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)


def _calls(pointer: dict[str, Any] | None = _POINTER, runtime: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Both sides' compared-call records, with *pointer* as our code key and *runtime* on every record."""
    records = copy.deepcopy(both_sides())
    for rec in records:
        if rec["side"] == "ours" and pointer is not None:
            rec["code_key"] = dict(pointer)
        if runtime is not None:
            rec["runtime"] = copy.deepcopy(runtime)
            rec["runtime_complete"] = True
    return records


def _store_key(store: Path, run_id: str, *, modules: list[tuple[str, str]], package: str = "aminx") -> list[dict[str, Any]]:
    """Store a WP56 loaded-files record for *run_id* the way the runner does. Returns the code key rows."""
    rows = [{"module": m, "sha256": s} for m, s in modules]
    code_keys = file_hash_code_keys(rows, [package])
    status = store_loaded_files(
        run_id=run_id,
        merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": code_keys},
        cwd=store,
        environ={"BTH_PARITY_STORE": str(store)},
    )
    assert status == "stored"
    return code_keys


def _add_run(
    store: Path,
    cat: Path,
    decl: dict[str, Any],
    decl_path: Path,
    run_id: str,
    *,
    calls: list[dict[str, Any]],
    ours: float = 2.0,
    **run_fields: Any,
) -> Run:
    run = _anchored(decl_path, run_id)
    for name, value in run_fields.items():
        setattr(run, name, value)
    write_run(run, cat)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run_id,
        ours_arrays={"scores": np.array([1.0, ours], dtype=np.float32)},
        reference_arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
        input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
        compared_calls=calls,
    )
    return run


@pytest.fixture
def ws(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    return store, cat, decl_path, decl


def _grade(ws: tuple[Path, Path, Path, dict[str, Any]]) -> dict[str, Any]:
    store, cat, decl_path, decl = ws
    result = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    return _cell(result, decl)


_MODULES = [("aminx", "a" * 64), ("aminx.model", "b" * 64)]


# --- G06 ----------------------------------------------------------------------------------------


def test_g06_run_with_no_code_key_is_inconclusive_revision_mismatch(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-nokey", calls=_calls(pointer=None))  # records say no_provider
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_absent" in cell["flags"]


def test_g06_pointer_with_no_stored_row_is_absent(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-nostore", calls=_calls())  # deferred pointer, nothing stored
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_absent" in cell["flags"]


def test_g06_failed_row_is_absent(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-failedrow", calls=_calls())
    assert _store_key(store, "run-failedrow", modules=[("aminx", "not-a-hash")])[0]["status"] == "failed:unhashed_file"
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"]


def test_g06_run_carrying_the_file_hash_key_passes(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-key", calls=_calls())
    _store_key(store, "run-key", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "revision_mismatch" not in cell["flags"]


def test_g06_pooled_runs_with_different_keys_are_inconclusive(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-k1", calls=_calls())
    _add_run(store, cat, decl, decl_path, "run-k2", calls=_calls())
    _store_key(store, "run-k1", modules=_MODULES)
    _store_key(store, "run-k2", modules=[("aminx", "a" * 64), ("aminx.model", "c" * 64)])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_mismatch" in cell["flags"]


def test_g06_later_commit_with_an_unchanged_key_has_no_effect(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-c1", calls=_calls(), git_hash="1" * 40)
    _add_run(store, cat, decl, decl_path, "run-c2", calls=_calls(), git_hash="2" * 40)
    _store_key(store, "run-c1", modules=_MODULES)
    _store_key(store, "run-c2", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "revision_mismatch" not in cell["flags"]


def test_g06_main_script_only_key_does_not_satisfy_it_provisional(ws) -> None:
    """PROVISIONAL (owner has not ruled): a key that covers only the run script fails closed."""
    store, cat, decl_path, decl = ws
    pointer = {**_POINTER, "package": "__main__"}
    _add_run(store, cat, decl, decl_path, "run-main", calls=_calls(pointer=pointer))
    _store_key(store, "run-main", modules=[("__main__", "a" * 64)], package="__main__")
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_script_scope" in cell["flags"]


def test_g06_failing_cell_keeps_its_verdict_and_gains_the_flag(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-fail", calls=_calls(pointer=None), ours=9.0)
    cell = _grade(ws)
    assert cell["verdict"] == "fail"
    assert "revision_mismatch" in cell["flags"]


# --- G07 ----------------------------------------------------------------------------------------


def _good_run(ws, run_id: str = "run-g07", **run_fields: Any) -> Run:
    store, cat, decl_path, decl = ws
    run = _add_run(store, cat, decl, decl_path, run_id, calls=_calls(), **run_fields)
    _store_key(store, run_id, modules=_MODULES)
    return run


def test_g07_good_run_passes(ws) -> None:
    _good_run(ws)
    cell = _grade(ws)
    assert cell["verdict"] == "pass" and "env_partial" not in cell["flags"]


@pytest.mark.parametrize("completeness", ["partial", "off", None])
def test_g07_environment_not_complete_is_env_partial(ws, completeness: str | None) -> None:
    _good_run(ws, env_completeness=completeness)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "env_incomplete" in cell["flags"]


def test_g07_declared_framework_never_loaded_is_env_partial(ws) -> None:
    """A real compared_call with a declared torch that this process never loaded: runtime is absent."""
    from bathos.parity.compared_call import compared_call

    assert "torch" not in sys.modules
    store, cat, decl_path, decl = ws
    records: list[dict[str, Any]] = []
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["torch"]) as cc:
            cc.call(lambda x: x, 0)
        records.extend(cc.records)
    for rec in records:
        if rec["side"] == "ours":
            rec["code_key"] = dict(_POINTER)
    _add_run(store, cat, decl, decl_path, "run-torch", calls=records)
    _store_key(store, "run-torch", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "runtime_partial" in cell["flags"]


def test_g07_undeclared_framework_absent_is_not_applicable(ws) -> None:
    """The default fixture declares no framework: torch and jax are not_applicable and the cell passes."""
    store, cat, decl_path, decl = ws
    calls = _calls()
    assert all(rec["runtime"]["torch"] == {"status": "not_applicable"} for rec in calls)
    _good_run(ws)
    assert _grade(ws)["verdict"] == "pass"


def test_g07_pooled_runs_must_agree_on_the_runtime_block(ws) -> None:
    store, cat, decl_path, decl = ws
    jax_on = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "captured", "value": True}}}}
    jax_off = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "captured", "value": False}}}}
    for run_id, runtime in (("run-x64on", jax_on), ("run-x64off", jax_off)):
        _add_run(store, cat, decl, decl_path, run_id, calls=_calls(runtime=runtime))
        _store_key(store, run_id, modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "runtime_not_unanimous" in cell["flags"]


def test_g07_unknown_git_hash_is_env_partial_and_counted(ws) -> None:
    store, cat, decl_path, decl = ws
    _good_run(ws, git_hash="unknown")
    result = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    cell = _cell(result, decl)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "git_state_unusable" in cell["flags"]
    assert result["cell_counts"]["dirty_runs"] == 1


def test_g07_dirty_run_with_no_pin_copy_is_env_partial(ws) -> None:
    _good_run(ws, git_dirty=True)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "dirty_no_pin_copy" in cell["flags"]


def test_g07_dirty_run_with_a_full_pin_snapshot_passes_counted_and_names_the_commit(ws) -> None:
    store, cat, decl_path, decl = ws
    _good_run(ws, git_dirty=True)
    assert write_pin_copy(store, "run-g07") == "stored"
    result = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    cell = _cell(result, decl)
    assert cell["verdict"] == "pass"
    assert "env_partial" not in cell["flags"]
    assert cell["snapshot_commits"] == [{"run_id": "run-g07", "wip_commit": "d" * 40}]
    assert result["cell_counts"]["dirty_runs"] == 1


_EACH_FAILING_ALONE = [
    ("dirty", {"dirty": False}),
    ("snapshot_mode", {"snapshot_mode": "metadata_only"}),
    ("snapshot_mode", {"snapshot_mode": "none"}),
    ("wip_ref_ok", {"wip_ref_ok": False}),
    ("run_ref_ok", {"run_ref_ok": False}),
    ("wip_commit", {"wip_commit": ""}),
    ("skipped_paths", {"skipped_paths": ["big.bin"]}),
    ("ignored_declared_paths", {"ignored_declared_paths": ["out.npy"]}),
    ("unpinned_reason", {"unpinned_reason": "too_large"}),
]


@pytest.mark.parametrize(("field", "override"), _EACH_FAILING_ALONE, ids=lambda v: str(v))
def test_g07_each_pin_condition_failing_alone_is_env_partial(ws, field: str, override: dict[str, Any]) -> None:
    store, *_ = ws
    _good_run(ws, git_dirty=True)
    assert write_pin_copy(store, "run-g07", **override) == "stored"
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"]
    assert f"pin_snapshot_{field}" in cell["flags"]
    assert "snapshot_commits" not in cell


def test_declaration_is_parsed_confirmatory(ws) -> None:
    """Guard: the G06/G07 checks apply to confirmatory records, which is what the workspace declares."""
    _store, _cat, decl_path, _decl = ws
    assert tomllib.loads(decl_path.read_text(encoding="utf-8"))["parity"]["mode"] == "confirmatory"
