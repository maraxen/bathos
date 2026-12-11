"""WP05a part B: G06 (our code key) and G07 (environment, runtime, git state, pin snapshot).

These tests do NOT install the code-key seed: the key comes from the stored WP56 loaded-files row, found
through the deferred pointer in each run's compared-call records, exactly as grading reads it.

Not covered, because the inputs are not recorded by a run today: reference revisions (commit and release
forms), ``chained_record`` sub-rules, a dirty reference checkout, the stored-patch alternative to a pin
snapshot. See ``bathos.parity.grader_env``.
"""

from __future__ import annotations

import copy
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.errors import ParityVerifyError
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import both_sides, matching_both_sides, seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    without_declared_frameworks,
    write_pin_copy,
)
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


_UNSET = object()


def _add_run(
    store: Path,
    cat: Path,
    decl: dict[str, Any],
    decl_path: Path,
    run_id: str,
    *,
    calls: list[dict[str, Any]],
    ours: float = 2.0,
    ref_env: str | None | bool = True,
    cell_index: int = 0,
    witnesses: Any = _UNSET,
    **run_fields: Any,
) -> Run:
    """Write one run and its evidence. ``ref_env`` True stores a complete reference env blob (the workspace's
    reference is a live upstream, which runs code); None or a sha leaves it absent or names that blob."""
    run = _anchored(decl_path, run_id)
    for name, value in run_fields.items():
        setattr(run, name, value)
    write_run(run, cat)
    eff_witnesses: dict[str, Any] | None
    if witnesses is _UNSET:
        refs = decl.get("reference", [])
        ident = refs[0].get("identity", {}) if refs else {}
        if isinstance(ident, dict) and ident.get("commit"):
            eff_witnesses = {
                "reference_checkout": {
                    "commit": str(ident["commit"]),
                    "dirty": False,
                    "status": "ok",
                }
            }
        else:
            eff_witnesses = None
    else:
        eff_witnesses = witnesses
    ours_arr = np.array([1.0, ours], dtype=np.float32)
    ref_arr = np.array([1.0, 2.0], dtype=np.float32)
    m_calls = matching_both_sides({"scores": ours_arr}, {"scores": ref_arr})
    digest_by_side = {str(r.get("side")): r.get("output_sha256") for r in m_calls}
    eff_calls = []
    for rec in calls:
        r_copy = copy.deepcopy(rec)
        side = str(r_copy.get("side", ""))
        if side in digest_by_side and digest_by_side[side]:
            r_copy["output_sha256"] = digest_by_side[side]
        eff_calls.append(r_copy)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl, cell_index),
        run_id=run_id,
        ours_arrays={"scores": ours_arr},
        reference_arrays={"scores": ref_arr},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=eff_calls,
        witnesses=eff_witnesses,
        ref_env_blob_sha256=complete_reference_env_blob(store) if ref_env is True else (ref_env or None),
    )
    use_id_0 = str(decl["use"][0]["id"]) if decl.get("use") else "score-main"
    seed_passing_nc(store, cat, str(decl["parity"]["record_id"]), use_id_0)
    return run


@pytest.fixture
def ws(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
    """A declared workspace: no runtime framework named for either side, a live upstream reference, live pairing."""
    return _declared_workspace(tmp_path, pairing="live")


def _declared_workspace(tmp_path: Path, *, pairing: str) -> tuple[Path, Path, Path, dict[str, Any]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    _repo, store, cat, decl_path, _decl = _workspace(tmp_path)
    text = without_declared_frameworks(decl_path.read_text(encoding="utf-8"))
    assert 'pairing = "fixture"' in text
    text = text.replace('pairing = "fixture"', f'pairing = "{pairing}"')
    decl_path.write_text(text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    return store, cat, decl_path, tomllib.loads(text)


def _redeclare_frameworks(ws: tuple[Path, Path, Path, dict[str, Any]], ours: str, reference: str) -> None:
    """Amend the declaration to name *ours* / *reference* frameworks (before any run cites it)."""
    store, _cat, decl_path, _decl = ws
    text = decl_path.read_text(encoding="utf-8").replace(
        'frameworks = { ours = ["none"], reference = ["none"] }',
        f'frameworks = {{ ours = ["{ours}"], reference = ["{reference}"] }}',
    )
    decl_path.write_text(text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)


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
    _add_run(store, cat, decl, decl_path, "run-c2", calls=_calls(), git_hash="2" * 40)
    _store_key(store, "run-c2", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "revision_mismatch" not in cell["flags"]
    assert "env_partial" not in cell["flags"]

    # Pooling two commits with the same code key triggers no G06 mismatch, while G07 blocks cross-commit pooling (§6.4).
    _add_run(store, cat, decl, decl_path, "run-c1", calls=_calls(), git_hash="1" * 40)
    _store_key(store, "run-c1", modules=_MODULES)
    cell2 = _grade(ws)
    assert cell2["verdict"] == "inconclusive"
    assert "revision_mismatch" not in cell2["flags"]
    assert "code_key_mismatch" not in cell2["flags"]
    assert {"env_partial", "git_sha_not_unanimous"} <= set(cell2["flags"])


def test_g06_main_script_only_key_alone_fails_closed(ws) -> None:
    """D-S: a key that covers only the run script, with no package row beside it, fails closed."""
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


def test_g07_declared_framework_never_loaded_is_env_partial(
    ws, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real compared_call with a declared torch that this process never loaded: runtime is absent."""
    from bathos.parity.compared_call import compared_call

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    assert "torch" not in sys.modules
    _redeclare_frameworks(ws, "torch", "torch")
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


def test_g07_declaration_names_torch_but_the_script_declared_nothing_is_env_partial(ws) -> None:
    """The frameworks come from the DECLARATION: a script that passes frameworks=["none"] cannot hide torch."""
    _redeclare_frameworks(ws, "torch", "none")
    _good_run(ws)  # compared calls were made with frameworks=["none"]
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "runtime_partial" in cell["flags"]
    assert "framework_declaration_mismatch" in cell["flags"]


def test_g07_script_declaring_more_than_the_declaration_is_flagged_without_a_verdict_change(ws) -> None:
    """The declaration names none; the script declared numpy (loaded): informational flag only."""
    from bathos.parity.compared_call import compared_call

    store, cat, decl_path, decl = ws
    records: list[dict[str, Any]] = []
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["numpy"]) as cc:
            cc.call(lambda x: x, 0)
        records.extend(cc.records)
    for rec in records:
        if rec["side"] == "ours":
            rec["code_key"] = dict(_POINTER)
    _add_run(store, cat, decl, decl_path, "run-extra", calls=records)
    _store_key(store, "run-extra", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "framework_declaration_mismatch" in cell["flags"] and "env_partial" not in cell["flags"]


def test_g07_declaration_naming_none_is_not_applicable(ws) -> None:
    _good_run(ws)
    cell = _grade(ws)
    assert cell["verdict"] == "pass" and "runtime_partial" not in cell["flags"]


def test_g07_live_reference_without_a_reference_env_is_env_partial(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-noref", calls=_calls(), ref_env=None)
    _store_key(store, "run-noref", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "reference_env_incomplete" in cell["flags"]


def test_g07_live_reference_with_a_partial_reference_env_is_env_partial(ws) -> None:
    from bathos.parity.store import ParityStore

    store, cat, decl_path, decl = ws
    sha = ParityStore(store).put_bytes(b'{"env_completeness":"partial"}')
    _add_run(store, cat, decl, decl_path, "run-partialref", calls=_calls(), ref_env=sha)
    _store_key(store, "run-partialref", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive" and "reference_env_incomplete" in cell["flags"]


@pytest.mark.parametrize(
    ("kind", "applies"),
    [
        ("sealed_dump", False),
        ("published_values", False),
        ("experimental_data", False),
        ("chained_record", True),  # in schema.LIVE_PAIRING_ALLOWED_REFS (WP05a)
        ("upstream_live", True),
        ("own_prior_version", True),
        ("reference_implementation", True),
    ],
)
def test_g07_reference_side_applies_only_to_a_reference_that_runs_code(tmp_path: Path, kind: str, applies: bool) -> None:
    """With no pairing on the cell, the kinds that can be live (schema.LIVE_PAIRING_ALLOWED_REFS) run code."""
    from bathos.parity.grader_env import check_cell

    store = tmp_path / "store"
    record = {"side": "ours", "runtime": {"numpy": {"status": "not_applicable"}}, "runtime_complete": True}
    manifest = {"run_id": "r", "compared_calls": [record]}  # no reference records, no reference env
    run = Run(project_slug="d", command="c", argv=[], git_hash="0" * 40, git_branch="m", git_dirty=False, id="r")
    run.env_completeness = "complete"
    findings = check_cell(
        usable_manifests=[manifest], runs_by_id={"r": run}, store_root=store, declaration={}, ref_kind=kind
    )
    assert ("reference_env_incomplete" in findings.g07_flags) is applies
    # A reference record with no runtime block is partial only where the reference runs code.
    bad = {"run_id": "r", "compared_calls": [record, {"side": "reference", "runtime_complete": True}]}
    flags = check_cell(
        usable_manifests=[bad], runs_by_id={"r": run}, store_root=store, declaration={}, ref_kind=kind
    ).g07_flags
    assert ("runtime_partial" in flags) is applies


def _unit_run(run_id: str = "r", **fields: Any) -> Run:
    run = Run(project_slug="d", command="c", argv=[], git_hash="0" * 40, git_branch="m", git_dirty=False, id=run_id)
    run.env_completeness = "complete"
    for name, value in fields.items():
        setattr(run, name, value)
    return run


def _unit(
    manifests: list[dict[str, Any]],
    *,
    declared: dict[str, list[str]] | None = None,
    pairing: str = "fixture",
    ref_kind: str = "sealed_dump",
    store: Path | None = None,
    runs: dict[str, Run] | None = None,
    cache: dict[Any, Any] | None = None,
):
    from bathos.parity.grader_env import check_cell

    declaration = {"environment": {"frameworks": declared}} if declared is not None else {}
    return check_cell(
        usable_manifests=manifests,
        runs_by_id=runs if runs is not None else {"r": _unit_run()},
        store_root=store or Path("/nonexistent-store"),
        declaration=declaration,
        ref_kind=ref_kind,
        pairing=pairing,
        cache=cache,
    )


def _ours(runtime: Any, complete: Any = True) -> dict[str, Any]:
    return {"run_id": "r", "compared_calls": [{"side": "ours", "runtime": runtime, "runtime_complete": complete}]}


_NA = {"numpy": {"status": "not_applicable"}}


@pytest.mark.parametrize(
    "jax_entry",
    [
        {"status": "weird"},
        {"status": "absent", "fields": {}},
        {"status": "not_applicable"},
        {"fields": {}},
        "captured",
        None,
    ],
    ids=["unknown_status", "absent", "not_applicable", "no_status", "non_mapping", "none"],
)
def test_g07_a_declared_framework_must_read_captured(jax_entry: Any) -> None:
    findings = _unit([_ours({"jax": jax_entry, **_NA})], declared={"ours": ["jax"], "reference": []})
    assert "runtime_partial" in findings.g07_flags and "env_partial" in findings.reasons


def test_g07_a_declared_framework_that_reads_captured_is_complete() -> None:
    runtime = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "captured", "value": True}}}}
    findings = _unit([_ours(runtime)], declared={"ours": ["jax"], "reference": []})
    assert findings.g07_flags == []


@pytest.mark.parametrize("name", ["pytorch", "Torch", "jax "])
def test_g07_an_unknown_declared_framework_name_is_env_partial(name: str) -> None:
    findings = _unit([_ours(_NA)], declared={"ours": [name], "reference": []})
    assert "unknown_declared_framework" in findings.g07_flags and "env_partial" in findings.reasons


@pytest.mark.parametrize("name", ["none", "other", "numpy"])
def test_g07_declarable_names_that_have_no_loaded_check_are_not_unknown(name: str) -> None:
    findings = _unit([_ours({"numpy": {"status": "captured", "fields": {}}})], declared={"ours": [name], "reference": []})
    assert "unknown_declared_framework" not in findings.g07_flags


@pytest.mark.parametrize(
    "runtime",
    [
        {"jax": "x"},
        {"jax": {"status": "captured", "fields": {"a": "b"}}},
        {"jax": {"status": "captured", "fields": "oops"}},
        {"jax": ["captured"]},
        ["not", "a", "mapping"],
        "text",
        5,
    ],
    ids=["entry_str", "field_str", "fields_str", "entry_list", "runtime_list", "runtime_str", "runtime_int"],
)
def test_g07_a_malformed_runtime_block_is_partial_and_never_raises(runtime: Any) -> None:
    findings = _unit([_ours(runtime)], declared={"ours": [], "reference": []})
    assert "runtime_partial" in findings.g07_flags and "env_partial" in findings.reasons


def test_g07_runtime_complete_false_alone_is_partial() -> None:
    findings = _unit([_ours(_NA, complete=False)])
    assert findings.g07_flags == ["runtime_partial"]


@pytest.mark.parametrize("flag", ["yes", 1, None])
def test_g07_runtime_complete_must_be_exactly_true(flag: Any) -> None:
    assert _unit([_ours(_NA, complete=flag)]).g07_flags == ["runtime_partial"]


def test_g07_a_block_that_contradicts_runtime_complete_true_is_partial() -> None:
    """The record says complete; the block it carries has an absent framework: recomputation wins."""
    findings = _unit([_ours({"jax": {"status": "absent", "fields": {}}})], declared={"ours": [], "reference": []})
    assert "runtime_partial" in findings.g07_flags
    failed = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "failed:AttributeError"}}}}
    assert "runtime_partial" in _unit([_ours(failed)], declared={"ours": [], "reference": []}).g07_flags


def _both(ours_runtime: Any, reference_runtime: Any) -> dict[str, Any]:
    return {
        "run_id": "r",
        "compared_calls": [
            {"side": "ours", "runtime": ours_runtime, "runtime_complete": True},
            {"side": "reference", "runtime": reference_runtime, "runtime_complete": True},
        ],
        "ref_env_blob_sha256": None,
    }


def test_g07_the_reference_side_declared_framework_must_be_loaded_when_the_reference_runs() -> None:
    manifest = _both(_NA, _NA)
    live = _unit([manifest], declared={"ours": [], "reference": ["torch"]}, pairing="live", ref_kind="upstream_live")
    assert "runtime_partial" in live.g07_flags
    fixture = _unit([manifest], declared={"ours": [], "reference": ["torch"]}, pairing="fixture", ref_kind="upstream_live")
    assert "runtime_partial" not in fixture.g07_flags


def test_g07_pooled_runs_must_agree_on_the_reference_runtime_block() -> None:
    torch_a = {"torch": {"status": "captured", "fields": {"tf32_matmul": {"status": "captured", "value": True}}}}
    torch_b = {"torch": {"status": "captured", "fields": {"tf32_matmul": {"status": "captured", "value": False}}}}
    m1, m2 = _both(_NA, torch_a), _both(_NA, torch_b)
    m2["run_id"] = "r2"
    findings = _unit(
        [m1, m2],
        declared={"ours": [], "reference": ["torch"]},
        pairing="live",
        ref_kind="upstream_live",
        runs={"r": _unit_run("r"), "r2": _unit_run("r2")},
    )
    assert "runtime_not_unanimous" in findings.g07_flags
    same = _unit(
        [m1, {**m1, "run_id": "r2"}],
        declared={"ours": [], "reference": ["torch"]},
        pairing="live",
        ref_kind="upstream_live",
        runs={"r": _unit_run("r"), "r2": _unit_run("r2")},
    )
    assert "runtime_not_unanimous" not in same.g07_flags


def test_g07_a_pooled_ours_runtime_difference_is_flagged_without_the_reference_side_too() -> None:
    a = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "captured", "value": True}}}}
    b = {"jax": {"status": "captured", "fields": {"x64_enabled": {"status": "captured", "value": False}}}}
    m1, m2 = _ours(a), {**_ours(b), "run_id": "r2"}
    findings = _unit([m1, m2], runs={"r": _unit_run("r"), "r2": _unit_run("r2")})
    assert "runtime_not_unanimous" in findings.g07_flags


def test_g07_jax_xla_flags_unset_passes_when_unanimous_and_flags_when_different() -> None:
    def _jax_rt(xla_value: Any) -> dict[str, Any]:
        return {
            "jax": {
                "status": "captured",
                "fields": {
                    "x64_enabled": {"status": "captured", "value": True},
                    "default_matmul_precision": {"status": "captured", "value": None},
                    "xla_flags": {"status": "captured", "value": xla_value},
                    "platform": {"status": "captured", "value": "cpu"},
                    "device_kind": {"status": "captured", "value": "cpu"},
                },
            }
        }

    m_unset1 = _ours(_jax_rt(None))
    m_unset2 = {**_ours(_jax_rt(None)), "run_id": "r2"}
    same = _unit(
        [m_unset1, m_unset2],
        declared={"ours": ["jax"], "reference": []},
        runs={"r": _unit_run("r"), "r2": _unit_run("r2")},
    )
    assert same.g07_flags == []

    m_set = {**_ours(_jax_rt("--xla_gpu_deterministic_ops=true")), "run_id": "r2"}
    diff = _unit(
        [m_unset1, m_set],
        declared={"ours": ["jax"], "reference": []},
        runs={"r": _unit_run("r"), "r2": _unit_run("r2")},
    )
    assert diff.g07_flags == ["runtime_not_unanimous"]

    m_empty = {**_ours(_jax_rt("")), "run_id": "r2"}
    diff_empty = _unit(
        [m_unset1, m_empty],
        declared={"ours": ["jax"], "reference": []},
        runs={"r": _unit_run("r"), "r2": _unit_run("r2")},
    )
    assert diff_empty.g07_flags == ["runtime_not_unanimous"]


def _pids(ours: int | None, reference: int | None) -> list[dict[str, Any]]:
    """The default records with the given pid on each side; None removes the pid."""
    calls = _calls()
    for rec in calls:
        pid = ours if rec["side"] == "ours" else reference
        if pid is None:
            rec.pop("pid", None)
        else:
            rec["pid"] = pid
    return calls


def _pid_run(ws, run_id: str, ours: int | None, reference: int | None, *, same_blob: bool, ref_env: Any = True):
    store, cat, decl_path, decl = ws
    blob = complete_reference_env_blob(store)
    own = {"env_blob_sha256": blob} if same_blob else {"env_blob_sha256": "5" * 64}
    _add_run(
        store, cat, decl, decl_path, run_id, calls=_pids(ours, reference),
        ref_env=blob if ref_env is True else ref_env, **own,
    )
    _store_key(store, run_id, modules=_MODULES)
    return _grade(ws)


def test_g07_same_process_may_share_one_env_blob(ws) -> None:
    cell = _pid_run(ws, "run-same", 7, 7, same_blob=True)
    assert cell["verdict"] == "pass"
    assert "reference_env_is_ours" not in cell["flags"] and "reference_env_incomplete" not in cell["flags"]
    assert cell["env_evidence"][0]["reference_env"] == "same_process"


def test_g07_same_process_still_needs_the_reference_blob(ws) -> None:
    cell = _pid_run(ws, "run-same-missing", 7, 7, same_blob=True, ref_env=None)
    assert cell["verdict"] == "inconclusive" and "reference_env_incomplete" in cell["flags"]
    assert "reference_env_is_ours" not in cell["flags"]


def test_g07_a_separate_process_must_not_share_our_env_blob(ws) -> None:
    cell = _pid_run(ws, "run-sep-same", 7, 8, same_blob=True)
    assert cell["verdict"] == "inconclusive"
    assert "reference_env_incomplete" in cell["flags"] and "reference_env_is_ours" in cell["flags"]
    assert cell["env_evidence"][0]["reference_env"] == "separate_process"


def test_g07_a_separate_process_with_its_own_complete_blob_passes(ws) -> None:
    cell = _pid_run(ws, "run-sep-own", 7, 8, same_blob=False)
    assert cell["verdict"] == "pass" and "reference_env_is_ours" not in cell["flags"]
    assert cell["env_evidence"][0]["reference_env"] == "separate_process"


@pytest.mark.parametrize(("ours", "reference"), [(7, None), (None, 7), (None, None)], ids=["ref_no_pid", "ours_no_pid", "no_pids"])
def test_g07_a_missing_pid_reads_as_a_separate_process(tmp_path: Path, ours: int | None, reference: int | None) -> None:
    """The evidence writer refuses a record with no pid, so this is a hand-built (malformed) manifest."""
    shared = complete_reference_env_blob(tmp_path / "store")
    records = []
    for side, pid in (("ours", ours), ("reference", reference)):
        rec: dict[str, Any] = {"side": side, "runtime": _NA, "runtime_complete": True}
        if pid is not None:
            rec["pid"] = pid
        records.append(rec)
    manifest = {"run_id": "r", "compared_calls": records, "ref_env_blob_sha256": shared}
    findings = _unit(
        [manifest],
        pairing="live",
        ref_kind="upstream_live",
        store=tmp_path / "store",
        runs={"r": _unit_run(env_blob_sha256=shared)},
    )
    assert "reference_env_is_ours" in findings.g07_flags and "env_partial" in findings.reasons
    assert findings.evidence[0]["reference_env"] == "separate_process"


def test_g07_the_result_records_the_reference_env_blob_each_run_named(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-refrec", calls=_calls())
    _store_key(store, "run-refrec", modules=_MODULES)
    (evidence,) = _grade(ws)["env_evidence"]
    assert evidence["ref_env_blob_sha256"] == [complete_reference_env_blob(store)]


def test_g07_a_fixture_paired_upstream_live_cell_has_no_reference_side(tmp_path: Path) -> None:
    """Spec §3.15.3: a fixture-paired cell's reference is covered by the producer key, not by a reference env."""
    store, cat, decl_path, decl = _declared_workspace(tmp_path, pairing="fixture")
    _add_run(store, cat, decl, decl_path, "run-fixture", calls=_calls(), ref_env=None)
    _store_key(store, "run-fixture", modules=_MODULES)
    cell = _cell(
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result, decl
    )
    assert cell["verdict"] == "pass" and "reference_env_incomplete" not in cell["flags"]
    assert "ref_env_blob_sha256" not in cell["env_evidence"][0]


def test_g07_a_live_upstream_live_cell_needs_the_reference_env(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-live", calls=_calls(), ref_env=None)
    _store_key(store, "run-live", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive" and "reference_env_incomplete" in cell["flags"]


def test_g07_git_provenance_source_none_is_env_partial(ws) -> None:
    _good_run(ws, git_provenance_source="none")
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "git_state_unusable" in cell["flags"]


@pytest.mark.parametrize("scope", [None, "weird", ""])
def test_g06_a_missing_or_unknown_scope_is_absent(ws, scope: str | None) -> None:
    store, cat, decl_path, decl = ws
    row = {k: v for k, v in _OK_ROW.items() if k != "scope"}
    if scope is not None:
        row["scope"] = scope
    _add_run(store, cat, decl, decl_path, "run-scope", calls=_calls())
    _store_rows(store, "run-scope", [row])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive" and "code_key_absent" in cell["flags"]


def test_g06_script_scope_by_the_scope_field_alone(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-s1", calls=_calls())
    _store_rows(store, "run-s1", [{**_OK_ROW, "scope": "main_script_only"}])
    cell = _grade(ws)
    assert "code_key_script_scope" in cell["flags"] and "code_key_absent" not in cell["flags"]


def test_g06_script_scope_by_the_package_name_alone(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-s2", calls=_calls(pointer={**_POINTER, "package": "__main__"}))
    _store_rows(store, "run-s2", [{**_OK_ROW, "package": "__main__", "scope": "package"}])
    cell = _grade(ws)
    assert "code_key_script_scope" in cell["flags"] and "code_key_absent" not in cell["flags"]


def test_the_pin_copy_in_the_evidence_is_a_copy_of_the_cached_one(tmp_path: Path) -> None:
    store = tmp_path / "store"
    from tests._parity_env_seed import write_pin_copy as _write

    assert _write(store, "r") == "stored"
    cache: dict[Any, Any] = {}
    run = _unit_run("r", git_dirty=True)
    findings = _unit([_ours(_NA)], store=store, runs={"r": run}, cache=cache)
    findings.evidence[0]["pin_copy"]["snapshot_mode"] = "tampered"
    assert cache[("pin", "r")]["snapshot_mode"] == "full"


def test_verify_reproduces_the_bytes_of_an_inconclusive_cell(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-incon", calls=_calls(pointer=None))
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    assert _cell(graded.result, decl)["verdict"] == "inconclusive"
    assert grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True).verified is True


def test_verify_fails_when_the_loaded_files_record_was_deleted_since(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-del1", calls=_calls())
    _store_key(store, "run-del1", modules=_MODULES)
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False)
    (store / "loaded" / "run-del1.json").unlink()
    with pytest.raises(ParityVerifyError, match=r"run run-del1 field"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_verify_fails_when_the_pin_copy_was_deleted_since(ws) -> None:
    store, cat, decl_path, decl = ws
    _good_run(ws, git_dirty=True)
    write_pin_copy(store, "run-g07")
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False)
    (store / "pins" / "run-g07.json").unlink()
    with pytest.raises(ParityVerifyError, match=r"run run-g07 field"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_a_dual_display_grade_reads_each_run_once_and_the_two_passes_share_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first-declared view and the graded view pool different runs (G03: a run is evidence only for the
    version it cites), so they cannot share a run; each run is still read once for the whole grade."""
    import bathos.parity.grader_env as grader_env
    from tests._parity_clock import LEDGER_CLOCK, set_ledger_clock

    _repo, store, cat, decl_path, _decl = _workspace(tmp_path)
    decl_path.write_text(without_declared_frameworks(decl_path.read_text(encoding="utf-8")), encoding="utf-8")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    from datetime import timedelta

    declare_parity_record(decl_path, parity_store=store)  # v1
    run1 = _add_run(store, cat, decl, decl_path, "run-v1", calls=_calls(), timestamp=LEDGER_CLOCK + timedelta(minutes=1))
    assert run1.declaration_blob_sha256
    _store_key(store, "run-v1", modules=_MODULES)

    set_ledger_clock(LEDGER_CLOCK + timedelta(hours=1))
    decl_path.write_text(decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1e-2"), encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)  # v2 (widened tolerance -> M non-empty)
    _add_run(store, cat, decl, decl_path, "run-v2", calls=_calls(), timestamp=LEDGER_CLOCK + timedelta(hours=2))
    _store_key(store, "run-v2", modules=_MODULES)
    calls = {"n": 0}
    real = grader_env.code_key_for

    def _count(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(grader_env, "code_key_for", _count)
    result = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    assert result["dual_display_result"] is not None  # both passes ran
    assert calls["n"] == 2  # one read per run, not one per cell per pass


@pytest.mark.parametrize("runtime", [None, {}])
def test_g07_record_with_no_or_empty_runtime_block_is_env_partial(ws, runtime) -> None:
    store, cat, decl_path, decl = ws
    calls = _calls()
    for rec in calls:
        rec["runtime_complete"] = True
        if runtime is None:
            rec.pop("runtime", None)
        else:
            rec["runtime"] = runtime
    _add_run(store, cat, decl, decl_path, "run-noruntime", calls=calls)
    _store_key(store, "run-noruntime", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"] and "runtime_partial" in cell["flags"]


def _store_rows(store: Path, run_id: str, rows: list[dict[str, Any]]) -> None:
    assert (
        store_loaded_files(
            run_id=run_id,
            merged={"schema": MERGED_SCHEMA, "code_keys": rows},
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        == "stored"
    )


_OK_ROW = {"package": "aminx", "status": "ok", "code_digest": "e" * 64, "scope": "package", "coverage": "exit_hook_only"}


@pytest.mark.parametrize(
    "row",
    [
        {**_OK_ROW, "coverage": "something_new"},
        {k: v for k, v in _OK_ROW.items() if k != "coverage"},
        {k: v for k, v in _OK_ROW.items() if k != "code_digest"},
        {**_OK_ROW, "code_digest": "not-hex"},
    ],
    ids=["unknown_coverage", "missing_coverage", "missing_code_digest", "non_hex_code_digest"],
)
def test_g06_row_shape_is_checked_so_an_unknown_value_cannot_pass(ws, row: dict[str, Any]) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-shape", calls=_calls())
    _store_rows(store, "run-shape", [row])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_absent" in cell["flags"]


def test_g06_well_formed_row_passes(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-wellformed", calls=_calls())
    _store_rows(store, "run-wellformed", [_OK_ROW])
    assert _grade(ws)["verdict"] == "pass"


# --- G06, D-S: a script-scope key counts beside a valid package key of the same run -------------

_SCRIPT_KEY = "f" * 64
_SCRIPT_ROW = {**_OK_ROW, "package": "__main__", "code_digest": _SCRIPT_KEY, "scope": "main_script_only"}


def _calls_with_script_pointer() -> list[dict[str, Any]]:
    """Both sides as ``_calls()``, plus a second ours record whose pointer names the run script. ``our_code_keys``
    reads one row per distinct pointer package, so a run carrying both rows needs two ours pointers."""
    records = _calls()
    ours = next(r for r in records if r["side"] == "ours")
    script = copy.deepcopy(ours)
    script["code_key"] = {**_POINTER, "package": "__main__"}
    return [*records, script]


def test_g06_script_row_beside_a_valid_package_row_counts(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-pair", calls=_calls_with_script_pointer())
    _store_rows(store, "run-pair", [_OK_ROW, _SCRIPT_ROW])
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "revision_mismatch" not in cell["flags"] and "code_key_script_scope" not in cell["flags"]


def test_g06_script_row_never_rescues_an_invalid_package_row(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-badpkg", calls=_calls_with_script_pointer())
    _store_rows(store, "run-badpkg", [{**_OK_ROW, "code_digest": "not-hex"}, _SCRIPT_ROW])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "revision_mismatch" in cell["flags"] and "code_key_absent" in cell["flags"]
    assert "code_key_script_scope" in cell["flags"]


def test_g06_pooled_runs_with_different_script_keys_are_inconclusive(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-sk1", calls=_calls_with_script_pointer())
    _add_run(store, cat, decl, decl_path, "run-sk2", calls=_calls_with_script_pointer())
    _store_rows(store, "run-sk1", [_OK_ROW, _SCRIPT_ROW])
    _store_rows(store, "run-sk2", [_OK_ROW, {**_SCRIPT_ROW, "code_digest": "a" * 64}])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "code_key_mismatch" in cell["flags"] and "code_key_script_scope" not in cell["flags"]


def test_g06_pooled_runs_with_identical_package_and_script_keys_pass(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-same1", calls=_calls_with_script_pointer())
    _add_run(store, cat, decl, decl_path, "run-same2", calls=_calls_with_script_pointer())
    _store_rows(store, "run-same1", [_OK_ROW, _SCRIPT_ROW])
    _store_rows(store, "run-same2", [_OK_ROW, _SCRIPT_ROW])
    cell = _grade(ws)
    assert cell["verdict"] == "pass"
    assert "code_key_mismatch" not in cell["flags"] and "revision_mismatch" not in cell["flags"]


def test_g06_rescue_does_not_cross_runs(ws) -> None:
    """Run A's script row must not rescue run B's missing package key: the rule is per run."""
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-xa", calls=_calls(pointer={**_POINTER, "package": "__main__"}))
    _store_rows(store, "run-xa", [_SCRIPT_ROW])
    _add_run(store, cat, decl, decl_path, "run-xb", calls=_calls())
    _store_rows(store, "run-xb", [_OK_ROW])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "code_key_script_scope" in cell["flags"] and "revision_mismatch" in cell["flags"]


def test_g06_package_plus_script_run_pooled_with_package_only_run_mismatches(ws) -> None:
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-pa", calls=_calls_with_script_pointer())
    _store_rows(store, "run-pa", [_OK_ROW, _SCRIPT_ROW])
    _add_run(store, cat, decl, decl_path, "run-pb", calls=_calls())
    _store_rows(store, "run-pb", [_OK_ROW])
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert "code_key_mismatch" in cell["flags"] and "code_key_script_scope" not in cell["flags"]


def test_the_result_records_what_decided_and_verify_names_a_swapped_loaded_record(ws) -> None:
    """Swap the stored loaded-files record for another valid one: verify fails, naming the run and the field."""
    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-evid", calls=_calls())
    _store_key(store, "run-evid", modules=_MODULES)
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    cell = _cell(graded.result, decl)
    (evidence,) = cell["env_evidence"]
    assert evidence["run_id"] == "run-evid"
    assert evidence["code_keys"][0]["package"] == "aminx" and len(evidence["code_keys"][0]["code_digest"]) == 64
    assert "key" not in evidence["code_keys"][0]
    assert evidence["code_keys"][0]["coverage"] == "exit_hook_only"
    assert len(evidence["loaded_record_sha256"]) == 64
    assert graded.result["grade_inputs"]["partially_applied"] == {}
    assert grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True).verified is True

    _store_key(store, "run-evid", modules=[("aminx", "a" * 64), ("aminx.model", "9" * 64)])  # another valid key

    with pytest.raises(ParityVerifyError, match=r"run run-evid field (code_keys|loaded_record_sha256)"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_a_dirty_run_records_its_pin_copy_and_a_swapped_copy_fails_verify(ws) -> None:
    store, cat, decl_path, decl = ws
    _good_run(ws, git_dirty=True)
    write_pin_copy(store, "run-g07")
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    (evidence,) = _cell(graded.result, decl)["env_evidence"]
    assert len(evidence["pin_copy_sha256"]) == 64 and evidence["pin_copy"]["snapshot_mode"] == "full"

    write_pin_copy(store, "run-g07", wip_commit="f" * 40)  # still a valid full snapshot, another commit

    with pytest.raises(ParityVerifyError, match=r"run run-g07 field pin_copy"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_stored_code_keys_and_pin_copies_are_read_once_per_run_for_the_whole_grade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run feeds two cells (and the dual-display pass): each stored read happens once."""
    import bathos.parity.grader_env as grader_env

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    c0 = decl["cell_plan"][0]
    text = without_declared_frameworks(decl_path.read_text(encoding="utf-8")) + (
        "\n[[cell_plan]]\n"
        f'use_id = "{c0["use_id"]}"\n'
        f'component_id = "{c0["component_id"]}"\n'
        "knob_setting = { k = 2 }\n"
        'axis_value = { target = "2ptl" }\n'
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        f'tolerance_id = "{c0["tolerance_id"]}"\n'
    )
    decl_path.write_text(text, encoding="utf-8")
    decl = tomllib.loads(text)
    declare_parity_record(decl_path, parity_store=store)
    _add_run(store, cat, decl, decl_path, "run-many", calls=_calls(), git_dirty=True, cell_index=0)
    _add_run(store, cat, decl, decl_path, "run-many", calls=_calls(), git_dirty=True, cell_index=1)
    _store_key(store, "run-many", modules=_MODULES)
    write_pin_copy(store, "run-many")
    calls = {"key": 0, "pin": 0}
    real_key, real_pin = grader_env.code_key_for, grader_env.load_pin_copy

    def _key(*a: Any, **k: Any) -> Any:
        calls["key"] += 1
        return real_key(*a, **k)

    def _pin(*a: Any, **k: Any) -> Any:
        calls["pin"] += 1
        return real_pin(*a, **k)

    monkeypatch.setattr(grader_env, "code_key_for", _key)
    monkeypatch.setattr(grader_env, "load_pin_copy", _pin)
    result = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False).result
    assert sum(1 for c in result["cells"] if c.get("env_evidence")) == 2
    assert calls == {"key": 1, "pin": 1}


def test_grade_level_a_confirmation_sidecar_run_is_not_evidence(ws, tmp_path: Path) -> None:
    """G05 through grade_parity_record: class confirmatory, stored stage exploration -> cell not_run."""
    from bathos.sidecar import parse_sidecar, resolve_epistemic_class

    store, cat, decl_path, decl = ws
    sidecar = tmp_path / "s.bth.toml"
    sidecar.write_text(
        '[experiment]\nstage_name = "confirmation"\nhypothesis = "g05"\n\n'
        '[outcomes.ok]\ncondition = "score > 0"\ndecision = "keep"\n',
        encoding="utf-8",
    )
    parsed = parse_sidecar(sidecar)
    assert resolve_epistemic_class(parsed, stem_has_prior_runs=False) == "confirmatory"
    _add_run(
        store, cat, decl, decl_path, "run-confirmation", calls=_calls(),
        epistemic_class="confirmatory", stage_name=parsed.stage_name,
    )
    _store_key(store, "run-confirmation", modules=_MODULES)
    cell = _grade(ws)
    assert cell["verdict"] == "not_run"
    assert "stage_not_confirmatory" in cell["flags"]


def test_judgement_mark_must_exist_and_its_hash_is_checked_on_verify(ws) -> None:
    from bathos.parity.judgement import judgement_root
    from bathos.parity.ledger import _entry_path

    store, cat, decl_path, decl = ws
    _good_run(ws)
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    mark = graded.result["grade_inputs"]["judgement_high_water_mark"]
    assert mark is not None and len(graded.result["grade_inputs"]["judgement_high_water_hash"]) == 64
    out = graded.result_path
    stored = json.loads(out.read_text(encoding="utf-8"))

    stored["grade_inputs"]["judgement_high_water_hash"] = "0" * 64
    out.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ParityVerifyError, match="judgement entry"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    _entry_path(judgement_root(store), mark).unlink()
    with pytest.raises(ParityVerifyError, match=mark):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_g06_reads_legacy_loaded_files_v3_and_emits_code_digest(ws) -> None:
    """Backward compatibility: loaded_files/3 records carrying ``key`` pass G06 and emit ``code_digest``."""
    from bathos.parity.report import build_parity_report

    store, cat, decl_path, decl = ws
    _add_run(store, cat, decl, decl_path, "run-v3-compat", calls=_calls())
    legacy_row = {"package": "aminx", "status": "ok", "key": "e" * 64, "scope": "package", "coverage": "exit_hook_only"}
    assert (
        store_loaded_files(
            run_id="run-v3-compat",
            merged={"schema": "bathos.loaded_files/3", "code_keys": [legacy_row]},
            cwd=store,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        == "stored"
    )
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    cell = _cell(graded.result, decl)
    assert cell["verdict"] == "pass"
    (ev_key,) = cell["env_evidence"][0]["code_keys"]
    assert ev_key["code_digest"] == "e" * 64
    assert "key" not in ev_key

    _, rep = build_parity_report(graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
    rep_cell = _cell(rep, decl)
    (rep_key,) = rep_cell["env_evidence"][0]["code_keys"]
    assert rep_key["code_digest"] == "e" * 64
    assert "key" not in rep_key


def test_declaration_is_parsed_confirmatory(ws) -> None:
    """Guard: the G06/G07 checks apply to confirmatory records, which is what the workspace declares."""
    _store, _cat, decl_path, _decl = ws
    assert tomllib.loads(decl_path.read_text(encoding="utf-8"))["parity"]["mode"] == "confirmatory"


# --- #6925 (torch_default_dtype) & #6926 (GPU determinism / TF32 / XLA_FLAGS) -------------------


def _jax_rt_full(
    *,
    x64: bool = False,
    dmp: str | None = "highest",
    xla_flags: str | None = "--xla_gpu_deterministic_ops=true",
    platform: str = "gpu",
    device_kind: str = "NVIDIA H200",
    default_device: str | None = None,
) -> dict[str, Any]:
    return {
        "jax": {
            "status": "captured",
            "fields": {
                "x64_enabled": {"status": "captured", "value": x64},
                "default_matmul_precision": {"status": "captured", "value": dmp},
                "xla_flags": {"status": "captured", "value": xla_flags},
                "platform": {"status": "captured", "value": platform},
                "device_kind": {"status": "captured", "value": device_kind},
                "default_device": (
                    {"status": "not_applicable", "reason": "unset"}
                    if default_device is None
                    else {"status": "captured", "value": default_device}
                ),
            },
        }
    }


def _torch_rt_full(
    *,
    det: bool = True,
    warn_only: Any = False,
    tf32_matmul: bool = False,
    tf32_cudnn: bool = False,
    default_dtype: str = "torch.float32",
    cuda_initialized: bool = False,
    device_kind: str | None = None,
) -> dict[str, Any]:
    warn_field = (
        warn_only
        if isinstance(warn_only, dict)
        else {"status": "captured", "value": warn_only}
    )
    dev_field = (
        {"status": "not_applicable", "reason": "cuda_not_initialised"}
        if not cuda_initialized and device_kind is None
        else {"status": "captured", "value": device_kind or "NVIDIA H200"}
    )
    return {
        "torch": {
            "status": "captured",
            "attribute_names": "verified_against_real_torch",
            "fields": {
                "deterministic_algorithms": {"status": "captured", "value": det},
                "deterministic_algorithms_warn_only": warn_field,
                "tf32_matmul": {"status": "captured", "value": tf32_matmul},
                "tf32_cudnn": {"status": "captured", "value": tf32_cudnn},
                "default_dtype": {"status": "captured", "value": default_dtype},
                "cuda_initialized": {"status": "captured", "value": cuda_initialized},
                "device_kind": dev_field,
            },
        }
    }


def _store_env_blob(store: Path, payload: dict[str, Any]) -> str:
    from bathos.parity.store import ParityStore

    return ParityStore(store).put_bytes(json.dumps(payload, sort_keys=True).encode("utf-8"))


def test_schema_and_partially_applied_include_6925_and_6926() -> None:
    from bathos.parity.axes import RING1_ACTIVE_G_CODES
    from bathos.parity.grader_env import PARTIALLY_APPLIED
    from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0

    assert "torch_default_dtype" in STANDARD_POOL_CRITICAL_1_0_0
    assert {"G06", "G07"} <= RING1_ACTIVE_G_CODES
    assert "G07" not in PARTIALLY_APPLIED


def test_6925_live_torch_float64_default_dtype_guard_and_knob_separation() -> None:
    from bathos.parity.grader_env import (
        FLAG_TORCH_DEFAULT_DTYPE_ABSENT,
        FLAG_TORCH_DEFAULT_DTYPE_MISMATCH,
        cell_requires_float64,
        cell_tolerance_spec_for_gpu,
        check_cell,
    )

    decl_f64 = {
        "environment": {"frameworks": {"ours": ["torch"], "reference": []}},
        "tolerance": [{"id": "t64", "dtype": "float64", "applies_to": ["model"], "atol": 1e-12, "rtol": 1e-12}],
    }
    plan_f64 = {"component_id": "model", "knob_setting": {}, "tolerance_id": "t64"}
    manifest_f64 = {
        "run_id": "r",
        "ours_arrays": {"scores": {"dtype": "<f8", "shape": [2]}},
        "compared_calls": [
            {"side": "ours", "runtime": _torch_rt_full(default_dtype="torch.float32"), "runtime_complete": True}
        ],
    }

    assert cell_requires_float64(plan_f64, decl_f64, [manifest_f64]) is True
    bad = check_cell(
        usable_manifests=[manifest_f64],
        runs_by_id={"r": _unit_run()},
        store_root=Path("/nonexistent-store"),
        declaration=decl_f64,
        plan_cell=plan_f64,
        declared_kind="within_tolerance",
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_MISMATCH in bad.g07_flags
    assert "env_partial" in bad.reasons

    manifest_ok = copy.deepcopy(manifest_f64)
    manifest_ok["compared_calls"][0]["runtime"] = _torch_rt_full(default_dtype="torch.float64")
    ok = check_cell(
        usable_manifests=[manifest_ok],
        runs_by_id={"r": _unit_run()},
        store_root=Path("/nonexistent-store"),
        declaration=decl_f64,
        plan_cell=plan_f64,
        declared_kind="within_tolerance",
    )
    assert ok.g07_flags == []

    manifest_absent = copy.deepcopy(manifest_f64)
    del manifest_absent["compared_calls"][0]["runtime"]["torch"]["fields"]["default_dtype"]
    absent = check_cell(
        usable_manifests=[manifest_absent],
        runs_by_id={"r": _unit_run()},
        store_root=Path("/nonexistent-store"),
        declaration=decl_f64,
        plan_cell=plan_f64,
        declared_kind="within_tolerance",
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_ABSENT in absent.g07_flags

    # knob_setting.dtype = "float64" triggers #6925 even on a float32 tolerance, without conflating #6926 tolerance dtype
    decl_mixed = {
        "environment": {"frameworks": {"ours": ["torch"], "reference": []}},
        "tolerance": [{"id": "t32", "dtype": "float32", "applies_to": ["model"], "atol": 1e-4, "rtol": 1e-4}],
    }
    plan_mixed = {"component_id": "model", "knob_setting": {"dtype": "float64"}, "tolerance_id": "t32"}
    manifest_f32_arr = {
        "run_id": "r",
        "ours_arrays": {"scores": {"dtype": "<f4", "shape": [2]}},
        "compared_calls": [
            {"side": "ours", "runtime": _torch_rt_full(default_dtype="torch.float32"), "runtime_complete": True}
        ],
    }
    assert cell_requires_float64(plan_mixed, decl_mixed, [manifest_f32_arr]) is True
    assert cell_tolerance_spec_for_gpu(plan_mixed, decl_mixed, [manifest_f32_arr]) == [("float32", 1e-4, 1e-4)]
    mixed = check_cell(
        usable_manifests=[manifest_f32_arr],
        runs_by_id={"r": _unit_run()},
        store_root=Path("/nonexistent-store"),
        declaration=decl_mixed,
        plan_cell=plan_mixed,
        declared_kind="within_tolerance",
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_MISMATCH in mixed.g07_flags

    # bitwise cell with <f8 array requires torch.float64 even without tolerance/knob
    bw_flags = check_cell(
        usable_manifests=[manifest_f64],
        runs_by_id={"r": _unit_run()},
        store_root=Path("/nonexistent-store"),
        declaration={"environment": {"frameworks": {"ours": ["torch"], "reference": []}}},
        plan_cell={"component_id": "model", "knob_setting": {}},
        declared_kind="bitwise",
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_MISMATCH in bw_flags.g07_flags


def test_6925_sealed_dump_v1_arm_matching_and_legacy_npz_skip(tmp_path: Path) -> None:
    from bathos.parity.grader_env import (
        FLAG_TORCH_DEFAULT_DTYPE_ABSENT,
        FLAG_TORCH_DEFAULT_DTYPE_MISMATCH,
        check_cell,
    )
    from bathos.parity.npy_stdlib import encode_npz
    from bathos.parity.store import ParityStore

    store = tmp_path / "store"
    ps = ParityStore(store)
    decl = {
        "environment": {"frameworks": {"ours": [], "reference": ["torch"]}},
        "tolerance": [{"id": "t64", "dtype": "float64", "applies_to": ["model"], "atol": 1e-12, "rtol": 1e-12}],
    }
    plan = {
        "component_id": "model",
        "knob_setting": {},
        "tolerance_id": "t64",
        "reference_members": {"scores": "case_03/f64_scores"},
    }
    manifest = {
        "run_id": "r",
        "ours_arrays": {"scores": {"dtype": "<f8", "shape": [2]}},
        "compared_calls": [{"side": "ours", "runtime": _NA, "runtime_complete": True}],
    }

    # 1. Multi-arm sealed_dump.v1 with wrong default_dtype on fp64 arm -> mismatch
    dump_bad = {
        "schema_version": "sealed_dump.v1",
        "arm_runtimes": {
            "f32": _torch_rt_full(default_dtype="torch.float32"),
            "fp64": _torch_rt_full(default_dtype="torch.float32"),
        },
    }
    sha_bad = ps.put_bytes(json.dumps(dump_bad, sort_keys=True).encode("utf-8"))
    f_bad = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r": _unit_run()},
        store_root=store,
        declaration=decl,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=sha_bad,
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_MISMATCH in f_bad.g07_flags

    # 2. Correct torch.float64 -> pass
    dump_ok = {
        "schema_version": "sealed_dump.v1",
        "arm_runtimes": {
            "f32": _torch_rt_full(default_dtype="torch.float32"),
            "f64": _torch_rt_full(default_dtype="torch.float64"),
        },
    }
    sha_ok = ps.put_bytes(json.dumps(dump_ok, sort_keys=True).encode("utf-8"))
    f_ok = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r": _unit_run()},
        store_root=store,
        declaration=decl,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=sha_ok,
    )
    assert f_ok.g07_flags == []

    # 3. Missing / not_applicable torch block -> fail closed with FLAG_TORCH_DEFAULT_DTYPE_ABSENT
    dump_na = {"schema_version": "sealed_dump.v1", "arm_runtimes": {"float64": {"torch": {"status": "not_applicable"}}}}
    sha_na = ps.put_bytes(json.dumps(dump_na, sort_keys=True).encode("utf-8"))
    f_na = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r": _unit_run()},
        store_root=store,
        declaration=decl,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=sha_na,
    )
    assert FLAG_TORCH_DEFAULT_DTYPE_ABSENT in f_na.g07_flags

    # 4. Legacy PK\x03\x04 raw .npz dump -> skipped cleanly
    sha_npz = ps.put_bytes(encode_npz({"case_03/f64_scores": np.array([1.0, 2.0], dtype=np.float64)}))
    f_npz = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r": _unit_run()},
        store_root=store,
        declaration=decl,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=sha_npz,
    )
    assert f_npz.g07_flags == []


def test_6926_tight_ulp_and_tf32_boundaries_and_flag_parser() -> None:
    from bathos.parity.grader_env import (
        TIGHT_ULP_EPS_MULTIPLE,
        requires_gpu_deterministic_ops,
        requires_gpu_tf32_disabled,
        xla_gpu_deterministic_ops_enabled,
    )

    assert TIGHT_ULP_EPS_MULTIPLE == 100.0
    eps32 = 2.0**-23
    # Boundary at 100 * eps32
    assert requires_gpu_deterministic_ops("within_tolerance", "float32", 100.0 * eps32, 100.0 * eps32) is True
    assert requires_gpu_deterministic_ops("within_tolerance", "float32", 1e-4, 1e-4) is False
    # atol == 0 and rtol <= 1e-3 closes the AND loophole
    assert requires_gpu_deterministic_ops("within_tolerance", "float32", 0.0, 1e-3) is True
    assert requires_gpu_deterministic_ops("within_tolerance", "float32", 0.0, 2e-3) is False
    # Integer / bool exactness
    assert requires_gpu_deterministic_ops("within_tolerance", "int32", 0.0, 0.0) is True
    assert requires_gpu_deterministic_ops("within_tolerance", "bool", 0.0, 0.0) is True
    assert requires_gpu_deterministic_ops("within_tolerance", "int32", 1.0, 0.0) is False
    assert requires_gpu_tf32_disabled("within_tolerance", "int32", 0.0, 0.0) is False
    # Bitwise & TF32 floor (1e-2)
    assert requires_gpu_deterministic_ops("bitwise", "float32", 0.0, 0.0) is True
    assert requires_gpu_tf32_disabled("bitwise", "float32", 0.0, 0.0) is True
    assert requires_gpu_tf32_disabled("within_tolerance", "float32", 1e-4, 1e-4) is True
    assert requires_gpu_tf32_disabled("within_tolerance", "float32", 1e-2, 1e-2) is False
    assert requires_gpu_tf32_disabled("within_tolerance", "float64", 1e-12, 1e-12) is False

    # XLA_FLAGS last-flag-wins parser
    assert xla_gpu_deterministic_ops_enabled(None) is False
    assert xla_gpu_deterministic_ops_enabled("") is False
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops") is True
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops=true") is True
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops=1") is True
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops true") is True
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops=false") is False
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops=true --xla_gpu_deterministic_ops=false") is False
    assert xla_gpu_deterministic_ops_enabled("--xla_gpu_deterministic_ops=true --noxla_gpu_deterministic_ops") is False
    assert xla_gpu_deterministic_ops_enabled("--noxla_gpu_deterministic_ops --xla_gpu_deterministic_ops=1") is True


def test_6926_ae30b_regression_and_default_device_cpu_and_tpu_non_gpu(ws) -> None:
    store, cat, decl_path, _decl = ws
    # Configure workspace for JAX on both sides with AE-30b 8-ULP float32 tolerance
    raw = decl_path.read_text(encoding="utf-8")
    raw = raw.replace('frameworks = { ours = ["none"], reference = ["none"] }', 'frameworks = { ours = ["jax"], reference = ["jax"] }')
    raw = raw.replace("atol = 1e-4", f"atol = {8 * 2.0**-23}").replace("rtol = 1e-4", "rtol = 0.0")
    decl_path.write_text(raw, encoding="utf-8")
    decl = tomllib.loads(raw)
    declare_parity_record(decl_path, parity_store=store)

    # 1. AE-30b failure: GPU JAX with highest matmul precision, missing --xla_gpu_deterministic_ops=true
    blob_no_xla = _store_env_blob(store, {"env_completeness": "complete", "env": {"values": {}}})
    rt_ae30b = _jax_rt_full(dmp="highest", xla_flags=None, platform="gpu")
    _add_run(store, cat, decl, decl_path, "run-ae30b", calls=_calls(runtime=rt_ae30b), env_blob_sha256=blob_no_xla)
    _store_key(store, "run-ae30b", modules=_MODULES)
    cell = _grade((store, cat, decl_path, decl))
    assert cell["verdict"] == "inconclusive"
    assert "env_partial" in cell["flags"]
    assert "gpu_nondeterministic_ops" in cell["flags"]

    # 2. Mixed CPU/GPU script (default_device="cpu" while platform="gpu") -> NOT GPU -> passes cleanly
    from bathos.parity.grader_env import check_cell, is_jax_gpu

    rt_cpu_dev = _jax_rt_full(dmp=None, xla_flags=None, platform="gpu", default_device="cpu")
    assert is_jax_gpu(rt_cpu_dev) is False
    cpu_findings = check_cell(
        usable_manifests=[{"run_id": "r", "compared_calls": [{"side": "ours", "runtime": rt_cpu_dev, "runtime_complete": True}]}],
        runs_by_id={"r": _unit_run()},
        store_root=store,
        declaration=decl,
        plan_cell=decl["cell_plan"][0],
        declared_kind="within_tolerance",
    )
    assert cpu_findings.g07_flags == []

    # 3. TPU non-GPU negative case -> is_jax_gpu must be False
    assert is_jax_gpu(_jax_rt_full(dmp=None, xla_flags=None, platform="gpu", default_device="tpu")) is False
    assert is_jax_gpu(_jax_rt_full(dmp=None, xla_flags=None, platform="tpu", default_device=None)) is False


def test_6926_post_launch_xla_flags_mutation_ours_and_separate_process_live_ref(tmp_path: Path) -> None:
    from bathos.parity.grader_env import (
        FLAG_GPU_NONDETERMINISTIC_OPS,
        FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH,
        check_cell,
    )

    store = tmp_path / "store"
    decl = {
        "environment": {"frameworks": {"ours": ["jax"], "reference": ["jax"]}},
        "tolerance": [{"id": "t32", "dtype": "float32", "applies_to": ["model"], "atol": 1e-6, "rtol": 0.0}],
    }
    plan = {"component_id": "model", "knob_setting": {}, "tolerance_id": "t32"}
    rt_spoofed = _jax_rt_full(dmp="highest", xla_flags="--xla_gpu_deterministic_ops=true", platform="gpu")
    blob_clean_det = _store_env_blob(
        store, {"env_completeness": "complete", "env": {"values": {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"}}}
    )
    blob_missing_det = _store_env_blob(
        store, {"env_completeness": "complete", "env": {"values": {}}}
    )

    # 1. ours mutated XLA_FLAGS post-launch
    manifest_ours_spoof = {
        "run_id": "r1",
        "compared_calls": [
            {"side": "ours", "pid": 10, "runtime": rt_spoofed, "runtime_complete": True},
            {"side": "reference", "pid": 10, "runtime": rt_spoofed, "runtime_complete": True},
        ],
        "ref_env_blob_sha256": blob_missing_det,
    }
    f_ours = check_cell(
        usable_manifests=[manifest_ours_spoof],
        runs_by_id={"r1": _unit_run("r1", env_blob_sha256=blob_missing_det)},
        store_root=store,
        declaration=decl,
        ref_kind="upstream_live",
        pairing="live",
        plan_cell=plan,
        declared_kind="within_tolerance",
    )
    assert {FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH, FLAG_GPU_NONDETERMINISTIC_OPS} <= set(f_ours.g07_flags)

    # 2. separate_process live reference mutated XLA_FLAGS post-launch (ours was clean at launch)
    manifest_sep_ref_spoof = {
        "run_id": "r2",
        "compared_calls": [
            {"side": "ours", "pid": 10, "runtime": rt_spoofed, "runtime_complete": True},
            {"side": "reference", "pid": 20, "runtime": rt_spoofed, "runtime_complete": True},
        ],
        "ref_env_blob_sha256": blob_missing_det,
    }
    f_ref = check_cell(
        usable_manifests=[manifest_sep_ref_spoof],
        runs_by_id={"r2": _unit_run("r2", env_blob_sha256=blob_clean_det)},
        store_root=store,
        declaration=decl,
        ref_kind="upstream_live",
        pairing="live",
        plan_cell=plan,
        declared_kind="within_tolerance",
    )
    assert {FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH, FLAG_GPU_NONDETERMINISTIC_OPS} <= set(f_ref.g07_flags)

    # 3. Both launch env blobs enabled deterministic ops (distinct blobs for separate_process) -> passes cleanly
    blob_ref_clean_det = _store_env_blob(
        store,
        {
            "env_completeness": "complete",
            "host": {"hostname": "ref-host"},
            "env": {"values": {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"}},
        },
    )
    manifest_clean = {
        "run_id": "r3",
        "compared_calls": [
            {"side": "ours", "pid": 10, "runtime": rt_spoofed, "runtime_complete": True},
            {"side": "reference", "pid": 20, "runtime": rt_spoofed, "runtime_complete": True},
        ],
        "ref_env_blob_sha256": blob_ref_clean_det,
    }
    f_ok = check_cell(
        usable_manifests=[manifest_clean],
        runs_by_id={"r3": _unit_run("r3", env_blob_sha256=blob_clean_det)},
        store_root=store,
        declaration=decl,
        ref_kind="upstream_live",
        pairing="live",
        plan_cell=plan,
        declared_kind="within_tolerance",
    )
    assert f_ok.g07_flags == []


def test_6926_torch_gpu_determinism_tf32_and_pre6926_unverified_fallback(tmp_path: Path) -> None:
    from bathos.parity.grader_env import (
        FLAG_GPU_NONDETERMINISTIC_OPS,
        FLAG_GPU_RUNTIME_UNVERIFIED,
        FLAG_GPU_TF32_ENABLED,
        check_cell,
    )

    store = tmp_path / "store"
    decl = {
        "environment": {"frameworks": {"ours": ["torch"], "reference": []}},
        "tolerance": [{"id": "t32", "dtype": "float32", "applies_to": ["model"], "atol": 1e-6, "rtol": 1e-6}],
    }
    plan = {"component_id": "model", "knob_setting": {}, "tolerance_id": "t32"}

    def _run_check(rt: dict[str, Any], *, env_blob_sha: str | None = None) -> list[str]:
        return check_cell(
            usable_manifests=[{"run_id": "r", "compared_calls": [{"side": "ours", "runtime": rt, "runtime_complete": True}]}],
            runs_by_id={"r": _unit_run("r", env_blob_sha256=env_blob_sha)},
            store_root=store,
            declaration=decl,
            plan_cell=plan,
            declared_kind="within_tolerance",
        ).g07_flags

    # Good GPU torch
    assert _run_check(_torch_rt_full(det=True, warn_only=False, tf32_matmul=False, tf32_cudnn=False, cuda_initialized=True)) == []
    # PyTorch < 2.0 warn_only=not_applicable/attr_unavailable passes determinism
    assert _run_check(
        _torch_rt_full(
            det=True,
            warn_only={"status": "not_applicable", "reason": "attr_unavailable"},
            tf32_matmul=False,
            tf32_cudnn=False,
            cuda_initialized=True,
        )
    ) == []
    # warn_only=True or absent fails closed
    assert FLAG_GPU_NONDETERMINISTIC_OPS in _run_check(
        _torch_rt_full(det=True, warn_only=True, tf32_matmul=False, tf32_cudnn=False, cuda_initialized=True)
    )
    rt_no_warn = _torch_rt_full(det=True, warn_only=False, tf32_matmul=False, tf32_cudnn=False, cuda_initialized=True)
    del rt_no_warn["torch"]["fields"]["deterministic_algorithms_warn_only"]
    assert FLAG_GPU_NONDETERMINISTIC_OPS in _run_check(rt_no_warn)
    # TF32 enabled fails
    assert FLAG_GPU_TF32_ENABLED in _run_check(
        _torch_rt_full(det=True, warn_only=False, tf32_matmul=True, tf32_cudnn=False, cuda_initialized=True)
    )
    assert FLAG_GPU_TF32_ENABLED in _run_check(
        _torch_rt_full(det=True, warn_only=False, tf32_matmul=False, tf32_cudnn=True, cuda_initialized=True)
    )

    # Pre-#6926 legacy torch record (no cuda_initialized / device_kind) with GPU hardware in env_blob -> unverified
    legacy_rt = {
        "torch": {
            "status": "captured",
            "fields": {
                "deterministic_algorithms": {"status": "captured", "value": True},
                "tf32_matmul": {"status": "captured", "value": False},
                "tf32_cudnn": {"status": "captured", "value": False},
            },
        }
    }
    gpu_blob_sha = _store_env_blob(
        store,
        {
            "env_completeness": "complete",
            "accelerators": {"driver": {"status": "captured", "value": "550.54.15"}},
        },
    )
    assert FLAG_GPU_RUNTIME_UNVERIFIED in _run_check(legacy_rt, env_blob_sha=gpu_blob_sha)


def test_6926_failing_cell_keeps_fail_verdict_and_gains_diagnostic_flags(ws) -> None:
    store, cat, decl_path, _decl = ws
    raw = decl_path.read_text(encoding="utf-8")
    raw = raw.replace('frameworks = { ours = ["none"], reference = ["none"] }', 'frameworks = { ours = ["jax"], reference = ["none"] }')
    raw = raw.replace("atol = 1e-4", "atol = 1e-6").replace("rtol = 1e-4", "rtol = 0.0")
    decl_path.write_text(raw, encoding="utf-8")
    decl = tomllib.loads(raw)
    declare_parity_record(decl_path, parity_store=store)

    rt_jax_bad = _jax_rt_full(dmp=None, xla_flags=None, platform="gpu")
    calls = _calls()
    for rec in calls:
        if rec["side"] == "ours":
            rec["runtime"] = rt_jax_bad
            rec["runtime_complete"] = True
    _add_run(store, cat, decl, decl_path, "run-fail-gpu", calls=calls, ours=9.0)
    _store_key(store, "run-fail-gpu", modules=_MODULES)
    cell = _grade((store, cat, decl_path, decl))
    assert cell["verdict"] == "fail"
    assert "gpu_nondeterministic_ops" in cell["flags"]
    assert "gpu_tf32_enabled" in cell["flags"]


def test_6924_writer_ingest_verify_and_check_cell_g07_roundtrip(tmp_path: Path) -> None:
    from bathos.parity.grader_env import (
        FLAG_GPU_NONDETERMINISTIC_OPS,
        FLAG_GPU_RUNTIME_UNVERIFIED,
        FLAG_GPU_TF32_ENABLED,
        FLAG_TORCH_DEFAULT_DTYPE_ABSENT,
        check_cell,
    )
    from bathos.parity.sealed_dump import ingest_sealed_dump, verify_pinned_dump
    from bathos.parity.sealed_dump_writer import write_sealed_dump

    writer_store = tmp_path / "writer_store"
    grade_store = tmp_path / "grade_store"
    export_dir = tmp_path / "export"
    script_p = tmp_path / "oracle_script.py"
    script_p.write_text("# oracle\n", encoding="utf-8")

    x32 = np.array([1.0, 2.0], dtype=np.float32)
    x64 = x32.astype(np.float64)
    y32 = np.array([3.0, 4.0], dtype=np.float32)
    y64 = np.array([3.0, 4.0], dtype=np.float64)

    # 1. Valid multi-arm quantized dump with GPU torch determinism + TF32 off -> passes G07
    rt32_gpu_ok = _torch_rt_full(
        default_dtype="torch.float32", det=True, warn_only=False, tf32_matmul=False, tf32_cudnn=False, cuda_initialized=True
    )
    rt64_gpu_ok = _torch_rt_full(
        default_dtype="torch.float64", det=True, warn_only=False, tf32_matmul=False, tf32_cudnn=False, cuda_initialized=True
    )
    res_ok = write_sealed_dump(
        store=writer_store,
        upstream_repo="org/prodit",
        upstream_commit="2de7036f1a2b3c4d5e6f",
        producer_script=script_p,
        producer_run_id="run-oracle-ok-9c12",
        cases={
            "case_03": {"f32_x": x32, "f64_x": x64, "f32_scores": y32, "f64_scores": y64},
        },
        arm_runtimes={"f32": rt32_gpu_ok, "fp64": rt64_gpu_ok},
        input_pairs=[{"case": "case_03", "lower_key": "f32_x", "higher_key": "f64_x"}],
        out_dir=export_dir,
    )
    pinned_p = tmp_path / "pinned.json"
    pinned_p.write_text(json.dumps({"oracle": res_ok.dump_sha256}), encoding="utf-8")
    verified = verify_pinned_dump(export_dir, pinned_p, "oracle")
    assert verified.dump_sha256 == res_ok.dump_sha256
    ingested = ingest_sealed_dump(export_dir, expected_sha256=res_ok.dump_sha256, store=grade_store, stem="oracle")
    assert ingested.dump_sha256 == res_ok.dump_sha256

    decl = {
        "environment": {"frameworks": {"ours": [], "reference": ["torch"]}},
        "tolerance": [{"id": "t64", "dtype": "float64", "applies_to": ["model"], "atol": 1e-12, "rtol": 1e-12}],
    }
    plan = {
        "component_id": "model",
        "knob_setting": {},
        "tolerance_id": "t64",
        "reference_members": {"scores": "case_03/f64_scores"},
    }
    manifest = {
        "run_id": "r1",
        "ours_arrays": {"scores": {"dtype": "<f8", "shape": [2]}},
        "compared_calls": [{"side": "ours", "runtime": _NA, "runtime_complete": True}],
    }
    f_ok = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r1": _unit_run("r1")},
        store_root=grade_store,
        declaration=decl,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=res_ok.dump_sha256,
    )
    assert f_ok.g07_flags == []

    # 2. GPU torch with warn_only=True & tf32_matmul=True on float32 tight-ULP cell -> G07 flags
    rt32_gpu_bad = _torch_rt_full(
        default_dtype="torch.float32", det=True, warn_only=True, tf32_matmul=True, tf32_cudnn=False, cuda_initialized=True
    )
    res_bad_gpu = write_sealed_dump(
        store=grade_store,
        upstream_repo="org/prodit",
        upstream_commit="2de7036f1a2b3c4d5e6f",
        producer_script=script_p,
        cases={"case_03": {"f32_scores": y32}},
        arm_runtimes={"f32": rt32_gpu_bad},
    )
    decl_32 = {
        "environment": {"frameworks": {"ours": [], "reference": ["torch"]}},
        "tolerance": [{"id": "t32", "dtype": "float32", "applies_to": ["model"], "atol": 1e-6, "rtol": 0.0}],
    }
    plan_32 = {
        "component_id": "model",
        "knob_setting": {},
        "tolerance_id": "t32",
        "reference_members": {"scores": "case_03/f32_scores"},
    }
    manifest_32 = {
        "run_id": "r1",
        "ours_arrays": {"scores": {"dtype": "<f4", "shape": [2]}},
        "compared_calls": [{"side": "ours", "runtime": _NA, "runtime_complete": True}],
    }
    f_bad_gpu = check_cell(
        usable_manifests=[manifest_32],
        runs_by_id={"r1": _unit_run("r1")},
        store_root=grade_store,
        declaration=decl_32,
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan_32,
        declared_kind="within_tolerance",
        dump_sha256=res_bad_gpu.dump_sha256,
    )
    assert {FLAG_GPU_NONDETERMINISTIC_OPS, FLAG_GPU_TF32_ENABLED} <= set(f_bad_gpu.g07_flags)

    # 3. Missing runtime on GPU env_blob -> FLAG_GPU_RUNTIME_UNVERIFIED & FLAG_TORCH_DEFAULT_DTYPE_ABSENT
    gpu_env_sha = _store_env_blob(
        grade_store,
        {"env_completeness": "complete", "accelerators": {"driver": {"status": "captured", "value": "550.54.15"}}},
    )
    res_unverified = write_sealed_dump(
        store=grade_store,
        upstream_repo="org/prodit",
        upstream_commit="2de7036f1a2b3c4d5e6f",
        producer_script=script_p,
        cases={"case_03": {"f64_scores": y64}},
        env_blob_sha256=gpu_env_sha,
    )
    f_unverified = check_cell(
        usable_manifests=[manifest],
        runs_by_id={"r1": _unit_run("r1")},
        store_root=grade_store,
        declaration={
            "environment": {"frameworks": {"ours": [], "reference": ["torch"]}},
            "tolerance": [{"id": "t64", "dtype": "float64", "applies_to": ["model"], "atol": 1e-15, "rtol": 0.0}],
        },
        ref_kind="sealed_dump",
        pairing="fixture",
        plan_cell=plan,
        declared_kind="within_tolerance",
        dump_sha256=res_unverified.dump_sha256,
    )
    assert {FLAG_TORCH_DEFAULT_DTYPE_ABSENT, FLAG_GPU_RUNTIME_UNVERIFIED} <= set(f_unverified.g07_flags)


# --- WP05a completion: G06 reference revisions & G07 reference checkout / static unanimity ------


def test_g06_reference_commit_mismatch_and_unverified(ws) -> None:
    from bathos.parity.grader_env import FLAG_REF_COMMIT_MISMATCH, FLAG_REF_COMMIT_UNVERIFIED

    store, cat, decl_path, decl = ws
    _store_key(store, "run-bad-ref", modules=_MODULES)
    _add_run(
        store,
        cat,
        decl,
        decl_path,
        "run-bad-ref",
        calls=_calls(),
        witnesses={"reference_checkout": {"commit": "f" * 40, "dirty": False, "status": "ok"}},
    )
    cell = _grade(ws)
    assert cell["verdict"] == "inconclusive"
    assert {"revision_mismatch", FLAG_REF_COMMIT_MISMATCH} <= set(cell["flags"])

    # Missing witness -> reference_commit_unverified
    store2, cat2, decl_path2, decl2 = _declared_workspace(decl_path.parent.parent / "unver", pairing="live")
    _store_key(store2, "run-no-wit", modules=_MODULES)
    _add_run(store2, cat2, decl2, decl_path2, "run-no-wit", calls=_calls(), witnesses=None)
    cell2 = _grade((store2, cat2, decl_path2, decl2))
    assert cell2["verdict"] == "inconclusive"
    assert {"revision_mismatch", FLAG_REF_COMMIT_UNVERIFIED} <= set(cell2["flags"])


def test_g06_release_form_wheel_and_executable_ncs(tmp_path: Path) -> None:
    from bathos.parity.grader_env import (
        FLAG_REF_EXE_SHA_MISMATCH,
        FLAG_REF_RECORD_HASH_MISMATCH,
        FLAG_REF_VERSION_MISMATCH,
        FLAG_REF_WHEEL_SHA_MISMATCH,
        check_cell,
    )

    art_sha = "a" * 64
    decl_wheel = {
        "reference": [
            {
                "id": "biopython",
                "kind": "upstream_live",
                "identity": {"package": "biopython", "version": "1.84", "artifact_sha256": art_sha},
            }
        ],
        "environment": {"frameworks": {"ours": [], "reference": []}},
    }
    good_wit = {
        "reference_release": {
            "kind": "wheel",
            "wheel_sha256": art_sha,
            "installed_name": "biopython",
            "installed_version": "1.84",
            "entry_file_sha256": "b" * 64,
            "record_entry_sha256": "b" * 64,
            "record_match": True,
        }
    }
    store = tmp_path / "store"
    _store_key(store, "r", modules=_MODULES)
    m_base = {
        "run_id": "r",
        "compared_calls": [
            {"side": "ours", "runtime": _NA, "runtime_complete": True, "code_key": _POINTER},
            {"side": "reference", "runtime": _NA, "runtime_complete": True},
        ],
        "ref_env_blob_sha256": complete_reference_env_blob(store),
    }
    ok = check_cell(
        usable_manifests=[{**m_base, "witnesses": good_wit}],
        runs_by_id={"r": _unit_run("r")},
        store_root=store,
        declaration=decl_wheel,
        ref_kind="upstream_live",
        pairing="live",
    )
    assert ok.g06_flags == []

    # 1. Wrong installed version
    bad_ver = copy.deepcopy(good_wit)
    bad_ver["reference_release"]["installed_version"] = "1.83"
    f_ver = check_cell(
        usable_manifests=[{**m_base, "witnesses": bad_ver}],
        runs_by_id={"r": _unit_run("r")},
        store_root=store,
        declaration=decl_wheel,
        ref_kind="upstream_live",
        pairing="live",
    )
    assert FLAG_REF_VERSION_MISMATCH in f_ver.g06_flags

    # 2. Entry file hash != wheel RECORD hash
    bad_rec = copy.deepcopy(good_wit)
    bad_rec["reference_release"]["entry_file_sha256"] = "c" * 64
    bad_rec["reference_release"]["record_match"] = False
    f_rec = check_cell(
        usable_manifests=[{**m_base, "witnesses": bad_rec}],
        runs_by_id={"r": _unit_run("r")},
        store_root=store,
        declaration=decl_wheel,
        ref_kind="upstream_live",
        pairing="live",
    )
    assert FLAG_REF_RECORD_HASH_MISMATCH in f_rec.g06_flags

    # 3. Tampered wheel with self-consistent rewritten RECORD (wheel_sha256 != artifact_sha256)
    bad_whl = copy.deepcopy(good_wit)
    bad_whl["reference_release"]["wheel_sha256"] = "d" * 64
    f_whl = check_cell(
        usable_manifests=[{**m_base, "witnesses": bad_whl}],
        runs_by_id={"r": _unit_run("r")},
        store_root=store,
        declaration=decl_wheel,
        ref_kind="upstream_live",
        pairing="live",
    )
    assert FLAG_REF_WHEEL_SHA_MISMATCH in f_whl.g06_flags

    # 4. Executable sha256 mismatch
    f_exe = check_cell(
        usable_manifests=[{**m_base, "witnesses": {"reference_release": {"kind": "executable", "executable_sha256": "e" * 64}}}],
        runs_by_id={"r": _unit_run("r")},
        store_root=store,
        declaration=decl_wheel,
        ref_kind="upstream_live",
        pairing="live",
    )
    assert FLAG_REF_EXE_SHA_MISMATCH in f_exe.g06_flags


def test_g07_dirty_reference_checkout_and_pooled_static_and_git_sha_unanimity(ws) -> None:
    from bathos.parity.grader_env import (
        FLAG_GIT_SHA_NOT_UNANIMOUS,
        FLAG_REF_CHECKOUT_DIRTY,
        FLAG_STATIC_ENV_NOT_UNANIMOUS,
    )

    store, cat, decl_path, decl = ws
    # 1. Dirty reference checkout -> inconclusive, env_partial
    _store_key(store, "run-dirty-ref", modules=_MODULES)
    _add_run(
        store,
        cat,
        decl,
        decl_path,
        "run-dirty-ref",
        calls=_calls(),
        witnesses={
            "reference_checkout": {
                "commit": decl["reference"][0]["identity"]["commit"],
                "dirty": True,
                "status": "ok",
            }
        },
    )
    cell_dirty = _grade(ws)
    assert cell_dirty["verdict"] == "inconclusive"
    assert {"env_partial", FLAG_REF_CHECKOUT_DIRTY} <= set(cell_dirty["flags"])

    # 2. Pooled static env mismatch + pooled git_sha mismatch
    store2, cat2, decl_path2, decl2 = _declared_workspace(decl_path.parent.parent / "pool2", pairing="live")
    blob1 = _store_env_blob(store2, {"env_completeness": "complete", "groups": {"python": {"version": "3.13.1"}}})
    blob2 = _store_env_blob(store2, {"env_completeness": "complete", "groups": {"python": {"version": "3.12.9"}}})
    _store_key(store2, "run-p1", modules=_MODULES)
    _store_key(store2, "run-p2", modules=_MODULES)
    _add_run(store2, cat2, decl2, decl_path2, "run-p1", calls=_calls(), git_hash="1" * 40, env_blob_sha256=blob1)
    _add_run(store2, cat2, decl2, decl_path2, "run-p2", calls=_calls(), git_hash="2" * 40, env_blob_sha256=blob2)
    cell_pool = _grade((store2, cat2, decl_path2, decl2))
    assert cell_pool["verdict"] == "inconclusive"
    assert {"env_partial", FLAG_STATIC_ENV_NOT_UNANIMOUS, FLAG_GIT_SHA_NOT_UNANIMOUS} <= set(cell_pool["flags"])


def test_g07_round_trip_real_capture_env_blob_unanimity_and_ref_checkout_fallback(tmp_path: Path) -> None:
    """P0 #1: Real capture_env() env_blob/1 (no `groups` wrapper, `env` group, `_field` git) works end-to-end."""
    import os
    import subprocess
    import venv

    from bathos.env_capture import capture_env
    from bathos.git import capture_run_git_state
    from bathos.parity.grader_env import (
        FLAG_REF_CHECKOUT_DIRTY,
        FLAG_REF_COMMIT_MISMATCH,
        FLAG_STATIC_ENV_NOT_UNANIMOUS,
    )

    venv_dir = tmp_path / "clean_venv"
    venv.create(venv_dir, with_pip=False, symlinks=True)
    venv_py = str(venv_dir / "bin" / "python")

    repo = tmp_path / "real_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "t@b.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=str(repo), check=True)
    script = repo / "ev.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", "ev.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "init"], cwd=str(repo), check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    store, cat, decl_path, decl = _declared_workspace(tmp_path / "ws_real", pairing="live")
    # Update declaration's reference commit to match our real repo's HEAD
    decl_text = decl_path.read_text(encoding="utf-8").replace(
        decl["reference"][0]["identity"]["commit"], head_sha
    )
    decl_path.write_text(decl_text, encoding="utf-8")
    import tomllib

    decl = tomllib.loads(decl_text)
    from bathos.parity.declare import declare_parity_record

    declare_parity_record(decl_path, parity_store=store)

    git_state = capture_run_git_state(script, repo)
    base_env = {k: v for k, v in os.environ.items() if k != "OMP_NUM_THREADS"}
    cap1 = capture_env(
        argv=[venv_py, str(script)],
        cwd=repo,
        git=git_state,
        lock_sha256=None,
        environ={**base_env, "OMP_NUM_THREADS": "1", "UNRELATED_PER_RUN_ID": "r1"},
        store=store,
    )
    cap2 = capture_env(
        argv=[venv_py, str(script)],
        cwd=repo,
        git=git_state,
        lock_sha256=None,
        environ={**base_env, "OMP_NUM_THREADS": "1", "UNRELATED_PER_RUN_ID": "r2"},
        store=store,
    )
    assert cap1 is not None and cap2 is not None
    assert "groups" not in cap1.blob
    assert cap1.completeness == "complete"
    assert cap2.completeness == "complete"

    # Reference env blob via real capture_env (separate ref repo at matching commit)
    ref_env_sha = cap1.blob_sha256
    # Use distinct sha for ref in separate_process mode by capturing with clean ref_repo
    ref_repo = tmp_path / "ref_repo"
    subprocess.run(["git", "clone", "-q", str(repo), str(ref_repo)], check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=str(ref_repo), check=True)
    ref_git = capture_run_git_state(ref_repo / "ev.py", ref_repo)
    cap_ref = capture_env(
        argv=[venv_py, str(ref_repo / "ev.py")],
        cwd=ref_repo,
        git=ref_git,
        lock_sha256=None,
        environ={**base_env, "OMP_NUM_THREADS": "1"},
        store=store,
    )
    assert cap_ref is not None and cap_ref.blob_sha256 != cap1.blob_sha256
    ref_env_sha = cap_ref.blob_sha256

    _store_key(store, "run-rt-1", modules=_MODULES)
    _store_key(store, "run-rt-2", modules=_MODULES)
    # No witnesses.reference_checkout -> must fall back to ref_env_blob's top-level git group!
    _add_run(
        store,
        cat,
        decl,
        decl_path,
        "run-rt-1",
        calls=_calls(),
        git_hash=head_sha,
        env_blob_sha256=cap1.blob_sha256,
        ref_env=ref_env_sha,
        witnesses={},
    )
    _add_run(
        store,
        cat,
        decl,
        decl_path,
        "run-rt-2",
        calls=_calls(),
        git_hash=head_sha,
        env_blob_sha256=cap2.blob_sha256,
        ref_env=ref_env_sha,
        witnesses={},
    )
    cell_ok = _grade((store, cat, decl_path, decl))
    assert cell_ok["verdict"] == "pass", cell_ok

    # NC1: Changing allowlisted OMP_NUM_THREADS in real env_blob triggers FLAG_STATIC_ENV_NOT_UNANIMOUS
    cap_diff_omp = capture_env(
        argv=[venv_py, str(script)],
        cwd=repo,
        git=git_state,
        lock_sha256=None,
        environ={**base_env, "OMP_NUM_THREADS": "4"},
        store=store,
    )
    assert cap_diff_omp is not None
    store_b, cat_b, decl_path_b, decl_b = _declared_workspace(tmp_path / "ws_omp", pairing="live")
    decl_b_text = decl_path_b.read_text(encoding="utf-8").replace(
        decl_b["reference"][0]["identity"]["commit"], head_sha
    )
    decl_path_b.write_text(decl_b_text, encoding="utf-8")
    decl_b = tomllib.loads(decl_b_text)
    declare_parity_record(decl_path_b, parity_store=store_b)
    from bathos.parity.store import ParityStore

    ParityStore(store_b).put_bytes(cap1.blob_bytes)
    ParityStore(store_b).put_bytes(cap_diff_omp.blob_bytes)
    ParityStore(store_b).put_bytes(cap_ref.blob_bytes)
    _store_key(store_b, "run-omp-1", modules=_MODULES)
    _store_key(store_b, "run-omp-2", modules=_MODULES)
    _add_run(
        store_b,
        cat_b,
        decl_b,
        decl_path_b,
        "run-omp-1",
        calls=_calls(),
        git_hash=head_sha,
        env_blob_sha256=cap1.blob_sha256,
        ref_env=ref_env_sha,
        witnesses={},
    )
    _add_run(
        store_b,
        cat_b,
        decl_b,
        decl_path_b,
        "run-omp-2",
        calls=_calls(),
        git_hash=head_sha,
        env_blob_sha256=cap_diff_omp.blob_sha256,
        ref_env=ref_env_sha,
        witnesses={},
    )
    cell_omp = _grade((store_b, cat_b, decl_path_b, decl_b))
    assert cell_omp["verdict"] == "inconclusive"
    assert FLAG_STATIC_ENV_NOT_UNANIMOUS in cell_omp["flags"]

    # NC2: Dirty real capture_env on reference repo triggers FLAG_REF_CHECKOUT_DIRTY & commit mismatch
    (ref_repo / "ev.py").write_text("print('dirty')\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "new", "--no-verify", "-q"], cwd=str(ref_repo), check=True)
    (ref_repo / "ev.py").write_text("print('uncommitted')\n", encoding="utf-8")
    dirty_ref_git = capture_run_git_state(ref_repo / "ev.py", ref_repo)
    cap_dirty_ref = capture_env(
        argv=[venv_py, str(ref_repo / "ev.py")],
        cwd=ref_repo,
        git=dirty_ref_git,
        lock_sha256=None,
        environ={**base_env, "OMP_NUM_THREADS": "1"},
        store=store,
    )
    assert cap_dirty_ref is not None
    store_c, cat_c, decl_path_c, decl_c = _declared_workspace(tmp_path / "ws_dirty_ref", pairing="live")
    decl_c_text = decl_path_c.read_text(encoding="utf-8").replace(
        decl_c["reference"][0]["identity"]["commit"], head_sha
    )
    decl_path_c.write_text(decl_c_text, encoding="utf-8")
    decl_c = tomllib.loads(decl_c_text)
    declare_parity_record(decl_path_c, parity_store=store_c)
    ParityStore(store_c).put_bytes(cap1.blob_bytes)
    ParityStore(store_c).put_bytes(cap_dirty_ref.blob_bytes)
    _store_key(store_c, "run-dr-1", modules=_MODULES)
    _add_run(
        store_c,
        cat_c,
        decl_c,
        decl_path_c,
        "run-dr-1",
        calls=_calls(),
        git_hash=head_sha,
        env_blob_sha256=cap1.blob_sha256,
        ref_env=cap_dirty_ref.blob_sha256,
        witnesses={},
    )
    cell_dr = _grade((store_c, cat_c, decl_path_c, decl_c))
    assert cell_dr["verdict"] == "inconclusive"
    assert {FLAG_REF_CHECKOUT_DIRTY, FLAG_REF_COMMIT_MISMATCH} <= set(cell_dr["flags"])


def test_g06_verify_catches_tampered_reference_evidence(ws) -> None:
    store, cat, decl_path, decl = ws
    _store_key(store, "run-ref-ver", modules=_MODULES)
    _add_run(store, cat, decl, decl_path, "run-ref-ver", calls=_calls())
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    obj = json.loads(graded.result_path.read_text(encoding="utf-8"))
    cell = next(c for c in obj["cells"] if c["cell_id"] == _cell_id(decl))
    cell["env_evidence"][0]["reference_evidence"]["reference_checkout"]["commit"] = "9" * 40
    graded.result_path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")
    with pytest.raises(ParityVerifyError):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, output_path=graded.result_path, verify=True, track_run=False)


def test_g06_in_house_same_repo_reference_implementation_ancestor_diff(tmp_path: Path) -> None:
    import subprocess

    from bathos.parity.grader_env import (
        FLAG_REF_CHECKOUT_DIRTY,
        FLAG_REF_COMMIT_MISMATCH,
        REASON_REVISION_MISMATCH,
        check_cell,
    )

    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    ref_file = repo / "src" / "pkg" / "ref_mod.py"
    ref_file.write_text("def ref_fn(x):\n    return x\n", encoding="utf-8")
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    decl_path = repo / "scripts" / "rec.parity.bth.toml"
    decl_path.write_text("", encoding="utf-8")

    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "--no-gpg-sign", "-m", "c1"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True)
    c1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Unrelated commit C2 leaves src/pkg/ref_mod.py byte-identical.
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "c2"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    c2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Commit C3 modifies the entrypoint module itself.
    ref_file.write_text("def ref_fn(x):\n    return x + 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/pkg/ref_mod.py"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "c3"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    c3 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    store = tmp_path / "store"
    _store_key(store, "r1", modules=_MODULES)
    ref_env_sha = complete_reference_env_blob(store)

    def _run_findings(
        *,
        in_house: bool,
        ref_repo: str,
        obs_commit: str,
        obs_dirty: bool,
    ):
        decl_obj = {
            "implementation": {"repo": "https://github.com/maraxen/demo.git"},
            "reference": [
                {
                    "id": "demo-ref",
                    "role": "comparator",
                    "kind": "reference_implementation",
                    "in_house": in_house,
                    "identity": {
                        "repo": ref_repo,
                        "commit": c1,
                        "entrypoint": "pkg.ref_mod:ref_fn",
                    },
                }
            ],
            "environment": {"frameworks": {"ours": [], "reference": []}},
        }
        run_obj = Run(
            id="r1",
            project_slug="demo",
            command="echo",
            argv=["echo"],
            git_hash=obs_commit,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            env_completeness="complete",
        )
        manifest = {
            "run_id": "r1",
            "compared_calls": [
                {"side": "ours", "pid": 1, "runtime": _NA, "runtime_complete": True, "code_key": _POINTER},
                {"side": "reference", "pid": 1, "runtime": _NA, "runtime_complete": True},
            ],
            "ref_env_blob_sha256": ref_env_sha,
            "witnesses": {"reference_checkout": {"commit": obs_commit, "dirty": obs_dirty}},
        }
        return check_cell(
            usable_manifests=[manifest],
            runs_by_id={"r1": run_obj},
            store_root=store,
            declaration=decl_obj,
            ref_kind="reference_implementation",
            pairing="live",
            decl_path=decl_path,
        )

    # Positive: in_house=True, same repo, ancestor C1 -> C2 with zero diff on entrypoint
    pos = _run_findings(
        in_house=True,
        ref_repo="https://github.com/maraxen/demo",
        obs_commit=c2,
        obs_dirty=False,
    )
    assert FLAG_REF_COMMIT_MISMATCH not in pos.flags
    assert REASON_REVISION_MISMATCH not in pos.flags
    verified = pos.evidence[0]["reference_evidence"]["in_house_same_repo_verified"]
    assert verified["git_diff_empty"] is True
    assert verified["verified_paths"] == ["src/pkg/ref_mod.py"]

    # Negative 1: entrypoint modified at C3
    nc1 = _run_findings(
        in_house=True,
        ref_repo="https://github.com/maraxen/demo.git",
        obs_commit=c3,
        obs_dirty=False,
    )
    assert FLAG_REF_COMMIT_MISMATCH in nc1.flags
    assert REASON_REVISION_MISMATCH in nc1.flags

    # Negative 2: not in_house
    nc2 = _run_findings(
        in_house=False,
        ref_repo="https://github.com/maraxen/demo.git",
        obs_commit=c2,
        obs_dirty=False,
    )
    assert FLAG_REF_COMMIT_MISMATCH in nc2.flags

    # Negative 3: different repo URL
    nc3 = _run_findings(
        in_house=True,
        ref_repo="https://github.com/other/demo.git",
        obs_commit=c2,
        obs_dirty=False,
    )
    assert FLAG_REF_COMMIT_MISMATCH in nc3.flags

    # Negative 4: dirty checkout
    nc4 = _run_findings(
        in_house=True,
        ref_repo="https://github.com/maraxen/demo.git",
        obs_commit=c2,
        obs_dirty=True,
    )
    assert {FLAG_REF_COMMIT_MISMATCH, FLAG_REF_CHECKOUT_DIRTY} <= set(nc4.flags)


