"""The findings of the two reviews of the run-order change (debt 4439), each as a real command.

Same simulated clock as ``test_evidence_order_clock``: nothing here reads or changes the machine's
wall clock.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bathos.parity.ledger as ledger_mod
import bathos.parity.run_order as run_order_mod
import bathos.run_clock as run_clock
import tests.test_parity_record_audit as audit_tests
from bathos.catalog import read_runs, write_run
from bathos.cli_cyclopts import parity_grade_cmd
from bathos.errors import ParityVerifyError
from bathos.mcp import doctor_tool
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import check_fallback_declared_after_results, write_basis_evidence
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.readiness import _evaluate_c3
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import build_parity_report, render_report_html
from bathos.parity.run_order import store_key
from bathos.parity.schema import ParityValidationError
from bathos.parity.store import ParityStore
from bathos.supersession import add_supersession_edge
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_judgements import install_declare_seed
from tests.test_evidence_order_clock import (
    _SIDECAR,
    _STEP,
    _bth_run,
    _flags,
    _grade,
    _project,
    _seeds,
    _Sim,
    _sim_clock,
    _write_manifest,
)
from tests.test_parity_grader_core import _anchored, _cell, _write_evidence

__all__ = ["_seeds", "_sim_clock"]

_HOUR = timedelta(hours=1)


def _later(delta: timedelta = _HOUR) -> None:
    _Sim.base += delta


@pytest.fixture(autouse=True)
def _restore_base() -> Any:
    base = _Sim.base
    yield
    _Sim.base = base


@pytest.fixture(autouse=True)
def _declare_seed(_seeds: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _rename_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the store key sees the new name: other checks have their own uses of the host."""
    fake = SimpleNamespace(gethostname=lambda: "renamed-host")
    monkeypatch.setattr(run_order_mod, "socket", fake)


def _nc(
    store: Path,
    cat: Path,
    decl_path: Path,
    run_id: str,
    record_id: str = "demo-record-v1",
    **facts: Any,
) -> None:
    """A stored negative control for the scaffold's use, with this run row in the catalog."""
    stamp = facts.pop("stamp", None) or _Sim.now()
    # The seeded control has the real clock's time, weeks after this one: it would look newer.
    for seeded in read_runs(cat):
        if seeded.id == f"nc-{record_id}-score-main" and seeded.timestamp > _Sim.base:
            seeded.timestamp = _Sim.base
            write_run(seeded, cat)
    row = _anchored(decl_path, run_id, timestamp=stamp)
    if facts:
        row.metadata = json.dumps({"run_order": facts})
    write_run(row, cat)
    use = tomllib.loads(decl_path.read_text(encoding="utf-8"))["use"][0]["id"]
    # The helper writes a run row of its own: send it to a throwaway catalog.
    seed_passing_nc(store, cat.parent / f"spare-{run_id}", record_id, use, nc_run_id=run_id)


def _amend(decl_path: Path, store: Path, cat: Path) -> None:
    amend_parity_record(
        decl_path, reason="tweak", phase="pre_results", parity_store=store, catalog_dir=cat
    )


def _run_and_manifest(repo: Path, store: Path, cat: Path, decl_path: Path) -> Any:
    run = _bth_run(repo, cat)
    _write_manifest(store, tomllib.loads(decl_path.read_text(encoding="utf-8")), run.id)
    return run


def _supersede(cat: Path, repo: Path, old: str, new: str) -> None:
    add_supersession_edge(
        "run",
        old,
        "run",
        new,
        "run again with a steady clock",
        catalog_dir=cat,
        workspace_root=repo,
    )


def _verify(decl_path: Path, store: Path, cat: Path) -> Any:
    return grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    )


# --- Opus C1, C2: replay ----------------------------------------------------


def test_a_control_stored_after_the_grade_asks_for_a_new_grade(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _amend(decl_path, store, cat)
    amended_at = _Sim.now()
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    _nc(
        store,
        cat,
        decl_path,
        "nc-later",
        stamp=amended_at + timedelta(seconds=30),
        jump_s=42.6,
    )
    # The replay still reads the control of the grade: the refusal is about the newer one only.
    with pytest.raises(ParityVerifyError, match="recorded from run nc-later.*grade again"):
        _verify(decl_path, store, cat)
    again = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _verify(decl_path, store, cat).verified, again.result


def test_an_imported_record_replays_with_the_grading_store_key(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    early = _bth_run(repo, cat)  # empty ledger: only the store key places it
    _Sim.offset = timedelta(0)
    declare_parity_record(decl_path, parity_store=store)
    _write_manifest(store, decl, early.id)
    _run_and_manifest(repo, store, cat, decl_path)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _cell(graded.result, decl)["verdict"] == "pass", _cell(graded.result, decl)
    report_path, _ = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    bundle = tmp_path / "bundle.tar"
    export_portable_record(report_path, bundle, parity_store=store, catalog_dir=cat)
    imported = import_portable_record(
        bundle, parity_store=tmp_path / "other-store", out_dir=tmp_path / "out"
    )
    assert imported["verified"] is True, imported


# --- Opus W1, W2: the run read something else --------------------------------


def _empty_ledger_run_in_the_step(tmp_path, monkeypatch) -> tuple[Any, ...]:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    early = _bth_run(repo, cat)
    _Sim.offset = timedelta(0)
    declare_parity_record(decl_path, parity_store=store)
    _write_manifest(store, decl, early.id)
    return repo, store, cat, decl_path, decl, early


def test_a_renamed_host_does_not_turn_a_late_declaration_into_a_pass(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl, early = _empty_ledger_run_in_the_step(tmp_path, monkeypatch)
    _rename_host(monkeypatch)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive", _cell(result, decl)
    (reason,) = [r for r in result["order_unknown"] if early.id in r]
    assert "bth supersede add run" in reason, reason
    # The way out: run again and retire the old run.
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, early.id, new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", (
        _cell(result, decl),
        result.get("order_unknown"),
    )
    assert "order_unknown" not in result


def test_a_mark_from_a_removed_ledger_is_order_unknown(tmp_path, monkeypatch) -> None:
    _repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    row = _anchored(decl_path, "run-gone", timestamp=_Sim.now())
    row.metadata = json.dumps(
        {"run_order": {"mark": "0000000009", "mark_hash": "0" * 64, "store": store_key(store)}}
    )
    _write_evidence(store, cat, decl, row)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] != "pass", _cell(result, decl)
    assert any("run-gone" in r for r in result["order_unknown"])


def test_a_run_against_a_copy_of_the_store_is_order_unknown(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    copy = tmp_path / "store-copy"
    shutil.copytree(store, copy)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    monkeypatch.setenv("BTH_PARITY_STORE", str(copy))
    run = _bth_run(repo, cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    shutil.copytree(copy, store, dirs_exist_ok=True, ignore=shutil.ignore_patterns("ledger"))
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive", _cell(result, decl)
    (reason,) = [r for r in result["order_unknown"] if run.id in r]
    assert "bth parity sync" not in reason, reason


def test_a_moved_store_keeps_runs_that_read_the_declaration(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _run_and_manifest(repo, store, cat, decl_path)
    _rename_host(monkeypatch)
    result = _grade(store, cat)
    cell = _cell(result, decl)
    assert cell["verdict"] == "pass", (cell["flags"], result.get("order_unknown"))
    assert "order_unknown" not in result


# --- Opus W3: a new run clears an unsteady one -------------------------------


def test_a_superseded_unsteady_run_no_longer_holds_the_record(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    row = _anchored(decl_path, "run-unsteady", timestamp=_Sim.now() + timedelta(seconds=20))
    row.metadata = json.dumps({"run_order": {"jump_s": 42.6}})
    _write_evidence(store, cat, decl, row)
    assert _cell(_grade(store, cat), decl)["verdict"] == "inconclusive"
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive", "not superseded yet"
    _supersede(cat, repo, "run-unsteady", new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", (
        _cell(result, decl),
        result.get("order_unknown"),
    )
    assert "order_unknown" not in result
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _verify(decl_path, store, cat).verified


# --- Sonnet C1: an unbound control -------------------------------------------


@pytest.mark.parametrize("stamp_jump,passes", [(0.0, True), (42.6, False)])
def test_only_a_displaced_start_stamp_holds_an_unbound_control(
    tmp_path, monkeypatch, stamp_jump, passes
) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _amend(decl_path, store, cat)
    _nc(
        store,
        cat,
        decl_path,
        "nc-long",
        stamp=_Sim.now() + timedelta(seconds=20),
        jump_s=42.6,
        stamp_jump_s=stamp_jump,
    )
    _later()
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _run_and_manifest(repo, store, cat, decl_path)
    result = _grade(store, cat)
    cell = _cell(result, decl)
    assert (cell["verdict"] == "pass") is passes, (cell["flags"], result.get("order_unknown"))
    assert bool(result.get("order_unknown")) is not passes


@pytest.mark.parametrize("in_step", ["start", "mid-run"])
def test_bth_run_records_whether_the_start_stamp_was_displaced(
    tmp_path, monkeypatch, in_step
) -> None:
    import subprocess

    repo, _store, cat, _decl_path, _ = _project(tmp_path, monkeypatch)
    started = tmp_path / "child-started"
    (repo / "s.py").write_text(
        f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(5)\n"
        "print('{\"score\": 1.0}')\n",
        encoding="utf-8",
    )
    (repo / "s.bth.toml").write_text(_SIDECAR.split("[parity]")[0], encoding="utf-8")
    subprocess.run(["git", "commit", "--no-verify", "-qam", "u"], cwd=repo, check=True)
    reads = [0]

    def _wall() -> float:
        step = 0.0
        if started.exists():
            reads[0] += 1
            step = _STEP.total_seconds() if in_step == "mid-run" and 4 <= reads[0] <= 8 else 0.0
        return _Sim.now().timestamp() + step

    monkeypatch.setattr(run_clock, "_wall", _wall)
    if in_step == "start":
        _Sim.offset = _STEP
        real_popen = subprocess.Popen

        def _popen(argv, *a: Any, **k: Any):
            if "s.py" in argv:
                _Sim.offset = timedelta(0)  # the clock comes back once the run is stamped
            return real_popen(argv, *a, **k)

        monkeypatch.setattr(subprocess, "Popen", _popen)
    meta = json.loads(_bth_run(repo, cat).metadata)["run_order"]
    assert meta["jump_s"] > 40, meta
    assert meta["stamp_jump_s"] > 40, meta


# --- Opus W4, W5: tolerance basis --------------------------------------------


def _basis_grade(
    tmp_path, monkeypatch, *, basis_offset: timedelta, basis_boot: float = 0.0, facts: Any = None
):
    """A real grade whose tolerance rests on a basis run; same boot for both runs."""
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    text = decl_path.read_text(encoding="utf-8").replace(
        'basis = "owner_stated"\n', 'basis = "decomposition_floor"\nfloor_multiple = 4.0\n'
    )
    import re

    text = re.sub(r"(?m)^(atol|rtol) = .*$", r"\1 = 1e-7", text)
    start = text.index("[[tolerance]]")
    end = text.index("\n[[", start + 2)
    text = (
        text[:end]
        + '\n[tolerance.basis_evidence]\nrun_id = "run-basis"\ndata_tier = "production_shape"\n'
        + 'shapes = { scores = [2] }\ndtypes = { scores = "float32" }\n'
        + text[end:]
    )
    decl_path.write_text(text, encoding="utf-8")
    decl = tomllib.loads(text)
    write_basis_evidence(
        store,
        run_id="run-basis",
        data_tier="production_shape",
        shapes={"scores": [2]},
        dtypes={"scores": "float32"},
    )
    declare_parity_record(decl_path, parity_store=store)
    _later()
    facts = facts or {"boot_id": "boot-a", "start_boot_s": basis_boot}
    basis = _anchored(decl_path, "run-basis", timestamp=_Sim.now() + basis_offset)
    basis.metadata = json.dumps({"run_order": facts})
    write_run(basis, cat)
    row = _anchored(decl_path, "run-ev", timestamp=_Sim.now() + timedelta(seconds=30))
    row.metadata = json.dumps({"run_order": {"boot_id": "boot-a", "start_boot_s": 1030.0}})
    _write_evidence(store, cat, decl, row)
    return decl, _grade(store, cat)


def test_an_honest_basis_run_stamped_in_a_step_is_accepted(tmp_path, monkeypatch) -> None:
    decl, result = _basis_grade(tmp_path, monkeypatch, basis_boot=1000.0, basis_offset=_STEP)
    assert _cell(result, decl)["verdict"] == "pass", (
        _cell(result, decl),
        result.get("order_unknown"),
    )


def test_a_basis_run_after_the_evidence_is_refused_though_stamped_earlier(
    tmp_path, monkeypatch
) -> None:
    decl, result = _basis_grade(tmp_path, monkeypatch, basis_boot=1060.0, basis_offset=-_STEP)
    assert "basis_insufficient" in _flags(result, decl), _cell(result, decl)


def _audit_with_basis(
    tmp_path, monkeypatch, *, offset_s: float, ledger_facts: Any = None, **facts: Any
) -> list[Any]:
    """Audit a clean record given a tolerance basis run stamped *offset_s* from its declaration."""
    real_write = audit_tests.write_run

    def _write(run: Any, cat: Path) -> Any:
        run.metadata = json.dumps({"run_order": {"boot_id": "boot-a", "start_boot_s": 1030.0}})
        return real_write(run, cat)

    monkeypatch.setattr(audit_tests, "write_run", _write)
    freeze_ledger_clock(monkeypatch)
    fx = audit_tests._build_clean_fixture(tmp_path / "fx", with_report=False)
    text = (
        fx["decl_path"]
        .read_text(encoding="utf-8")
        .replace(
            'basis = "owner_stated"\n',
            'basis = "owner_stated"\nbasis_evidence = { run_id = "run-basis", data_tier = "toy", '
            'shapes = ["2"], dtypes = ["float32"] }\n',
        )
    )
    fx["decl_path"].write_text(text, encoding="utf-8")
    sha = hashlib.sha256(fx["decl_path"].read_bytes()).hexdigest()
    fx["store"].put_bytes(fx["decl_path"].read_bytes())
    # Re-point the ledger and the result at the declaration that names the basis run.
    old = ledger_mod.read_entries(fx["store_dir"])[-1]
    entry = ledger_mod.append_entry(
        fx["store_dir"],
        kind=ledger_mod.KIND_DECLARATION,
        record_id=fx["record_id"],
        declaration_sha256=sha,
        pair_key=old.pair_key,
        payload={"record_id": fx["record_id"], "declaration_sha256": sha},
    )
    res = json.loads(fx["result_path"].read_text(encoding="utf-8"))
    res["record_sha256"] = sha
    fx["result_path"].write_text(json.dumps(res), encoding="utf-8")
    stamp = datetime.fromisoformat(entry.appended_at) + timedelta(seconds=offset_s)
    if ledger_facts is not None:
        facts = ledger_facts(ledger_mod.read_entries(fx["store_dir"]))
    basis = _anchored(fx["decl_path"], "run-basis", timestamp=stamp)
    basis.metadata = json.dumps({"run_order": facts})
    real_write(basis, fx["cat_dir"])
    audit = audit_parity_record(
        fx["result_path"],
        decl_path=fx["decl_path"],
        parity_store=fx["store_dir"],
        catalog_dir=fx["cat_dir"],
        track_run=False,
    )
    return [b for b in audit["breaks"] if "run-basis" in (b.get("run_id"), b.get("basis_run_id"))]


@pytest.mark.parametrize("basis_boot,code", [(1000.0, None), (1060.0, "ORDER_VIOLATION")])
def test_record_audit_orders_basis_against_evidence_by_the_boot_clock(
    tmp_path, monkeypatch, basis_boot, code
) -> None:
    found = _audit_with_basis(
        tmp_path, monkeypatch, offset_s=-60, boot_id="boot-a", start_boot_s=basis_boot
    )
    assert [b["code"] for b in found] == ([code] if code else []), found


@pytest.mark.parametrize("offset_s", [20.0, -20.0])
def test_record_audit_says_unknown_for_a_basis_run_that_saw_a_step(
    tmp_path, monkeypatch, offset_s
) -> None:
    found = _audit_with_basis(tmp_path, monkeypatch, offset_s=offset_s, jump_s=42.6)
    assert found and {b["code"] for b in found} == {"ORDER_UNKNOWN"}, found


# --- Sonnet W1-W4: what a person is told --------------------------------------


def _held_record(tmp_path, monkeypatch) -> tuple[Any, ...]:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    row = _anchored(decl_path, "run-unsteady", timestamp=_Sim.now())
    row.metadata = json.dumps({"run_order": {"jump_s": 42.6}})
    _write_evidence(store, cat, decl, row)
    return repo, store, cat, decl_path, decl


def test_html_report_gives_the_reason_and_the_next_step(tmp_path, monkeypatch) -> None:
    _repo, store, cat, decl_path, _decl = _held_record(tmp_path, monkeypatch)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    _path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    text = render_report_html(report)
    assert "Order unknown" in text and "run-unsteady" in text
    assert "bth supersede add run run-unsteady run" in text
    assert "bth doctor --clock" in text


def test_readiness_c3_is_not_clean_while_an_order_is_unknown() -> None:
    def _c3(result: dict[str, Any], audit: dict[str, Any] | None) -> dict[str, Any]:
        return _evaluate_c3(
            declaration={"parity": {"mode": "confirmatory"}},
            result_obj=result,
            report_obj=None,
            audit_payload=audit,
        )

    assert _c3({"cells": []}, None)["met"]
    assert not _c3({"cells": [], "order_unknown": ["order unknown: run x"]}, None)["met"]
    audit = {"breaks": [{"code": "ORDER_UNKNOWN", "message": "m"}]}
    assert not _c3({"cells": []}, audit)["met"]


def test_doctor_reports_failure_when_the_clock_steps(tmp_path, monkeypatch) -> None:
    repo, *_ = _project(tmp_path, monkeypatch)
    (repo / ".gitignore").write_text(".bth/\n", encoding="utf-8")
    monkeypatch.setattr(run_clock, "check_clock", lambda: {"steady": False, "jump_s": 42.6})
    report = doctor_tool(clock=True, project_root=str(repo))
    assert report["ok"] is False and report["validation_ok"] is False, report
    monkeypatch.setattr(run_clock, "check_clock", lambda: {"steady": True, "jump_s": 0.0})
    plain = doctor_tool(project_root=str(repo))
    assert (
        doctor_tool(clock=True, project_root=str(repo))["validation_ok"] == plain["validation_ok"]
    )


def test_bth_run_warns_when_the_start_stamp_is_displaced(tmp_path, monkeypatch, capsys) -> None:
    import subprocess

    repo, _store, cat, _decl_path, _ = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    real_popen = subprocess.Popen

    def _popen(argv, *a: Any, **k: Any):
        if "s.py" in argv:
            _Sim.offset = timedelta(0)
        return real_popen(argv, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", _popen)
    _bth_run(repo, cat)
    assert "bth doctor --clock" in capsys.readouterr().err


def test_grade_prints_the_reasons_and_keeps_json_clean(tmp_path, monkeypatch, capsys) -> None:
    _repo, store, cat, decl_path, _decl = _held_record(tmp_path, monkeypatch)
    parity_grade_cmd(
        str(decl_path),
        parity_store=str(store),
        catalog_dir=str(cat),
        no_track=True,
        json_out=True,
    )
    out, err = capsys.readouterr()
    assert json.loads(out)["order_unknown"]
    assert "WARNING: order unknown: run run-unsteady" in err


def test_record_audit_does_not_hold_a_superseded_run(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _decl = _held_record(tmp_path, monkeypatch)
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-unsteady", new.id)
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    audit = audit_parity_record("demo-record-v1", parity_store=store, catalog_dir=cat)
    assert not [b for b in audit["breaks"] if b["code"].startswith("ORDER")], audit["breaks"]


def test_a_control_snapshot_before_an_amendment_stamped_in_a_step_is_reported(
    tmp_path, monkeypatch
) -> None:
    """The control snapshot check: an order it cannot establish is shown and holds the cell."""
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _nc(store, cat, decl_path, "nc-early", stamp=_Sim.now(), jump_s=42.6, stamp_jump_s=42.6)
    _later(timedelta(seconds=20))
    _amend(decl_path, store, cat)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _cell(graded.result, decl)["verdict"] != "pass"
    assert any("nc-early" in r for r in graded.result["order_unknown"])
    assert _verify(decl_path, store, cat).verified


# --- Ledger positions, unknown basis order, catalog-only basis, stamp levels, G10 ---


@pytest.mark.parametrize("saw_entry", [True, False])
def test_record_audit_orders_the_basis_against_the_declaration_by_ledger_position(
    tmp_path, monkeypatch, saw_entry
) -> None:
    """A basis run that saw the declaration ran after it, whatever its stamp says, and back."""

    def _facts(entries: Any) -> dict[str, Any]:
        declared = entries[-1]
        if saw_entry:
            return {
                "entry_id": declared.entry_id,
                "entry_hash": declared.entry_hash,
                "mark": declared.entry_id,
                "mark_hash": declared.entry_hash,
            }
        earlier = entries[-2]
        return {"mark": earlier.entry_id, "mark_hash": earlier.entry_hash}

    found = _audit_with_basis(
        tmp_path, monkeypatch, offset_s=-42.6 if saw_entry else 42.6, ledger_facts=_facts
    )
    codes = [b["code"] for b in found if b.get("run_id") == "run-basis"]
    assert codes == (["ORDER_VIOLATION"] if saw_entry else []), found


@pytest.mark.parametrize("basis_offset", [_STEP, -_STEP])
def test_a_basis_order_nothing_can_establish_is_unknown_not_a_failure(
    tmp_path, monkeypatch, basis_offset
) -> None:
    decl, result = _basis_grade(
        tmp_path, monkeypatch, facts={"jump_s": 42.6}, basis_offset=basis_offset
    )
    cell = _cell(result, decl)
    assert cell["verdict"] == "inconclusive", (cell["flags"], result.get("order_unknown"))
    assert "order_unknown" in cell["flags"] and "basis_insufficient" not in cell["flags"]


def test_a_catalog_only_basis_run_replays_and_imports(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    text = decl_path.read_text(encoding="utf-8").replace(
        'basis = "owner_stated"\n',
        'basis = "owner_stated"\nbasis_evidence = { run_id = "run-basis", data_tier = "toy", '
        'shapes = ["2"], dtypes = ["float32"] }\n',
    )
    decl_path.write_text(text, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    _later()
    basis = _anchored(decl_path, "run-basis", timestamp=_Sim.now())
    basis.metadata = json.dumps({"run_order": {"jump_s": 42.6}})
    write_run(basis, cat)
    _later(timedelta(seconds=20))
    _run_and_manifest(repo, store, cat, decl_path)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert any("run-basis" in r for r in graded.result["order_unknown"])
    assert "run-basis" in graded.result["grade_inputs"]["order_check"]["run_ids"]
    assert _verify(decl_path, store, cat).verified
    report_path, _ = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    bundle = tmp_path / "bundle.tar"
    export_portable_record(report_path, bundle, parity_store=store, catalog_dir=cat)
    imported = import_portable_record(
        bundle, parity_store=tmp_path / "other-store", out_dir=tmp_path / "out"
    )
    assert imported["verified"] is True, imported


def test_a_copy_taken_after_another_declaration_is_order_unknown(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    other = repo / "other.parity.bth.toml"
    other.write_text(
        decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "other-record-v1"),
        encoding="utf-8",
    )
    declare_parity_record(other, parity_store=store)
    copy = tmp_path / "store-copy"
    shutil.copytree(store, copy)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    monkeypatch.setenv("BTH_PARITY_STORE", str(copy))
    run = _bth_run(repo, cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    assert json.loads(run.metadata)["run_order"]["mark"]
    shutil.copytree(copy, store, dirs_exist_ok=True, ignore=shutil.ignore_patterns("ledger"))
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive", _cell(result, decl)
    assert any(run.id in r for r in result["order_unknown"])


@pytest.mark.parametrize(
    "offsets,stamp_offset,displaced",
    [
        ([0, 0, 0, 42.6, 0, 0], 0, True),  # mid-run: which level was right is not known
        ([42.6, 42.6, 0, 0, 0, 0, 0, 42.6], 42.6, True),  # first and last both stepped
        ([42.6, 42.6, 0, 0], 42.6, True),  # seen equally often
        ([0, 0, 0, 0], 0, False),
    ],
)
def test_the_start_stamp_is_judged_against_every_level_seen(
    monkeypatch, offsets, stamp_offset, displaced
) -> None:
    boot = [1000.0]
    level = [float(offsets[0])]
    monkeypatch.setattr(run_clock, "boot_s", lambda: boot[0])
    monkeypatch.setattr(run_clock, "_wall", lambda: 1_700_000_000.0 + boot[0] + level[0])
    watch = run_clock.ClockWatch()
    for offset in offsets[1:-1]:
        boot[0] += 0.02
        level[0] = float(offset)
        watch.sample()
    boot[0] += 0.02
    level[0] = float(offsets[-1])
    moved = watch.stamp_jump_s(1_700_000_000.0 + stamp_offset)
    assert (moved > 40) is displaced, moved


def test_a_late_fallback_is_refused_whatever_the_clock_says(tmp_path) -> None:
    """G10: an amendment that adds a fallback is refused by ``supersedes``, not by its stamp."""
    store = ParityStore(tmp_path / "store")
    plain = b'[parity]\nrecord_id = "r"\n[[use]]\nid = "u"\n'
    fallback = plain + b'[use.incompatibility]\nfallback_use = "u2"\n'
    previous = ""
    for blob in (plain, fallback):
        sha = store.put_bytes(blob)
        entry = ledger_mod.append_entry(
            store.root,
            kind=ledger_mod.KIND_DECLARATION,
            record_id="r",
            declaration_sha256=sha,
            pair_key="p",
            payload={"record_id": "r", "declaration_sha256": sha},
            supersedes=previous,
        )
        previous = entry.entry_id
    with pytest.raises(ParityValidationError, match="G10_FALLBACK_AFTER_RESULTS"):
        check_fallback_declared_after_results(
            store,
            tomllib.loads(fallback.decode()),
            record_id="r",
            first_result_ts="2026-12-01T00:00:00+00:00",
            stamped_after_results=lambda _entry: False,
        )
