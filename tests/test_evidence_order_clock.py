"""Which came first, the run or its declaration, when the wall clock is stepping (debt 4439).

Real commands: ``declare_parity_record``, ``run_script`` (what ``bth run`` calls) and
``grade_parity_record``. The clock step is planted inside this process: a simulated offset is added to
the stamps the run row and the ledger take and to ``time.time``. The boot clock is left alone, and
nothing on the machine changes. Every stamp and every clock reading comes from a clock simulated from
the boot clock, so no test depends on this machine's wall clock being steady.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bathos.parity.declare as declare_module
import bathos.parity.grader_kinds as grader_kinds
import bathos.parity.ledger as ledger_mod
import bathos.run_clock as run_clock
import bathos.schema as schema_mod
from bathos.catalog import init_catalog, read_runs
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import ParityGradeError, grade_parity_record, serialize_result
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import build_parity_report, render_report_markdown
from bathos.parity.run_order import (
    AFTER,
    BEFORE,
    UNKNOWN,
    order_context,
    run_vs_entry,
    started_after,
    strictly_later,
)
from bathos.runner import run_script
from bathos.schema import Run
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_grader_core import (
    _anchored,
    _cell,
    _workspace,
    _write_evidence,
)

_STEP = timedelta(seconds=42.6)

_SIDECAR = """\
[experiment]
stage_name = "validation"
hypothesis = "clock order fixture"

[outcomes.pass]
condition = "score > 0"
decision = "keep"

[outcomes.fail]
condition = "score <= 0"
decision = "drop"

[result_schema]
score = "float"

[parity]
record = "demo-record-v1"
declaration = "demo.parity.bth.toml"
"""


class _Sim:
    """A steady clock driven by the boot clock, plus the planted offset."""

    offset = timedelta(0)
    base = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    base_boot = 0.0

    @classmethod
    def now(cls) -> datetime:
        return cls.base + timedelta(seconds=run_clock.boot_s() - cls.base_boot) + cls.offset


class _Meta(type(datetime)):
    def __instancecheck__(cls, obj: object) -> bool:
        return isinstance(obj, datetime)


class _SimDatetime(datetime, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _Sim.now() if tz is None else _Sim.now().astimezone(tz)


@pytest.fixture(autouse=True)
def _sim_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    _Sim.offset = timedelta(0)
    _Sim.base_boot = run_clock.boot_s()
    monkeypatch.setattr(ledger_mod, "datetime", _SimDatetime)
    monkeypatch.setattr(schema_mod, "datetime", _SimDatetime)
    monkeypatch.setattr(run_clock, "_wall", lambda: _Sim.now().timestamp())


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)
    # The compared calls are made by this test module, which the script under `bth run` never
    # loads. G25's loaded-file check is not what these tests are about.
    monkeypatch.setattr(grader_kinds, "_ours_entry_file_matches_loaded", lambda *_a, **_k: True)


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    (repo / "s.py").write_text("print('{\"score\": 1.0}')\n", encoding="utf-8")
    (repo / "s.bth.toml").write_text(_SIDECAR, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-q", "-m", "s"], cwd=repo, check=True, capture_output=True
    )
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    return repo, store, cat, decl_path, decl


def _bth_run(repo: Path, cat: Path) -> Run:
    before = {r.id for r in read_runs(cat)}
    assert run_script([sys.executable, "s.py"], "demo", cat, [], [], cwd=repo) == 0
    (run,) = [r for r in read_runs(cat) if r.id not in before]
    return run


def _grade_verify_report(decl_path: Path, store: Path, cat: Path, **kwargs: Any) -> Any:
    """Grade, replay it with ``--verify``, then build its report: all three must work."""
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False, **kwargs
    )
    assert grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False, **kwargs
    ).verified
    build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat, **kwargs
    )
    return graded.result


def _grade(store: Path, cat: Path) -> dict[str, Any]:
    return _grade_verify_report(store.parent / "repo" / "demo.parity.bth.toml", store, cat)


def _report(store: Path, cat: Path, decl_path: Path, result: dict[str, Any], out: Path) -> str:
    path = out / "r.result.json"
    path.write_bytes(serialize_result(result))
    _path, report = build_parity_report(
        path, decl_path=decl_path, parity_store=store, catalog_dir=cat, write=False
    )
    return json.dumps(report) + render_report_markdown(report)


def _flags(result: dict[str, Any], decl: dict[str, Any]) -> set[str]:
    cell = _cell(result, decl)
    return set(cell["flags"]) | {f for rv in cell.get("run_verdicts", []) for f in rv["flags"]}


def _order_meta(run: Run) -> dict[str, Any]:
    return json.loads(run.metadata or "{}").get("run_order") or {}


def test_control_steady_clock_declare_then_run_passes(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    run = _bth_run(repo, cat)
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", _cell(result, decl)
    assert "order_unknown" not in result


def _write_manifest(
    store: Path, decl: dict[str, Any], run_id: str, record_id: str = "demo-record-v1"
) -> None:
    import numpy as np

    from bathos.parity.evidence import write_cell_evidence
    from tests._parity_compared_calls import matching_both_sides
    from tests.test_parity_grader_core import _cell_id

    a = np.array([1.0, 2.0], dtype=np.float32)
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=_cell_id(decl),
        run_id=run_id,
        ours_arrays={"scores": a},
        reference_arrays={"scores": a.copy()},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": a}, {"scores": a.copy()}),
    )


def test_good_run_is_not_dropped_when_declare_was_stamped_in_the_step(
    tmp_path, monkeypatch
) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    declare_parity_record(decl_path, parity_store=store)
    _Sim.offset = timedelta(0)
    run = _bth_run(repo, cat)
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", _cell(result, decl)
    assert "order_unknown" not in result


@pytest.mark.parametrize("ledger_empty_at_start", [True, False])
def test_late_declaration_is_not_accepted_when_the_run_was_stamped_in_the_step(
    tmp_path, monkeypatch, ledger_empty_at_start
) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    if not ledger_empty_at_start:
        other = repo / "other.parity.bth.toml"
        other.write_text(
            decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "other-record-v1"),
            encoding="utf-8",
        )
        declare_parity_record(other, parity_store=store)
    _Sim.offset = _STEP
    run = _bth_run(repo, cat)  # the declaration is not in the ledger yet
    _Sim.offset = timedelta(0)
    declare_parity_record(decl_path, parity_store=store)  # later, but stamped earlier
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] != "pass", _cell(result, decl)
    assert "precedes_declaration" in _flags(result, decl) or any(
        "before" in f for f in _flags(result, decl)
    ), _flags(result, decl)


def test_a_step_that_returns_during_the_run_is_recorded(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _decl = _project(tmp_path, monkeypatch)
    started = tmp_path / "child-started"
    (repo / "s.py").write_text(
        f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(3)\n"
        "print('{\"score\": 1.0}')\n",
        encoding="utf-8",
    )
    declare_parity_record(decl_path, parity_store=store)

    reads = [0]

    def _wall() -> float:
        # Out and back within three readings taken while the child runs. Counted, not timed.
        step = 0.0
        if started.exists():
            reads[0] += 1
            step = _STEP.total_seconds() if 4 <= reads[0] <= 8 else 0.0
        return _Sim.now().timestamp() + step

    monkeypatch.setattr(run_clock, "_wall", _wall)
    run = _bth_run(repo, cat)
    assert _order_meta(run).get("jump_s", 0) > 40, run.metadata


def test_declare_that_sees_a_step_marks_its_ledger_entry(tmp_path, monkeypatch) -> None:
    _repo, store, _cat, decl_path, _decl = _project(tmp_path, monkeypatch)
    real = ledger_mod._listed_ids

    def _step_then_read(root):
        _Sim.offset = _STEP
        return real(root)

    monkeypatch.setattr(ledger_mod, "_listed_ids", _step_then_read)
    # The unwrapped command: the seeding wrapper would read the ledger before declare starts.
    declare_module.declare_parity_record(decl_path, parity_store=store)
    (entry,) = ledger_mod.read_entries(store)
    assert json.loads(entry.payload).get("clock_jump_s", 0) > 40, entry.payload


@pytest.mark.parametrize("offset", [_STEP, -_STEP])
def test_unsteady_run_without_a_ledger_position_is_order_unknown(
    tmp_path, monkeypatch, offset
) -> None:
    _repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    row = _anchored(decl_path, "run-unsteady", timestamp=_Sim.now() + offset)
    row.metadata = json.dumps({"run_order": {"jump_s": 42.6}})
    _write_evidence(store, cat, decl, row)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive", _cell(result, decl)
    assert "order_unknown" in _cell(result, decl)["flags"]
    assert any("run-unsteady" in r for r in result["order_unknown"])
    report = _report(store, cat, decl_path, result, tmp_path)
    assert "run-unsteady" in report


@pytest.mark.parametrize("offset,passes", [(_STEP, True), (-_STEP, False)])
def test_old_record_without_clock_facts_keeps_its_result(
    tmp_path, monkeypatch, offset, passes
) -> None:
    _repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _anchored(decl_path, "run-old", timestamp=_Sim.now() + offset)
    )
    result = _grade(store, cat)
    assert (_cell(result, decl)["verdict"] == "pass") is passes
    assert "order_unknown" not in result
    assert "order_unknown" not in _flags(result, decl)


def test_a_ledger_position_from_another_ledger_proves_nothing(tmp_path, monkeypatch) -> None:
    _repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    (entry,) = ledger_mod.read_entries(store)
    row = _anchored(decl_path, "run-foreign", timestamp=_Sim.now() - _STEP)
    row.metadata = json.dumps(
        {
            "run_order": {
                "entry_id": entry.entry_id,
                "entry_hash": "0" * 64,
                "mark": entry.entry_id,
                "mark_hash": "0" * 64,
            }
        }
    )
    _write_evidence(store, cat, decl, row)
    assert _cell(_grade(store, cat), decl)["verdict"] != "pass"


def test_verify_reproduces_a_result_with_an_unknown_order(tmp_path, monkeypatch) -> None:
    _repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    row = _anchored(decl_path, "run-unsteady", timestamp=_Sim.now())
    row.metadata = json.dumps({"run_order": {"jump_s": 42.6}})
    _write_evidence(store, cat, decl, row)
    first = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert first.result["order_unknown"]
    verified = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    )
    assert verified.verified
    assert verified.result["order_unknown"] == first.result["order_unknown"]


def test_record_audit_uses_the_ledger_position(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    declare_parity_record(decl_path, parity_store=store)
    _Sim.offset = timedelta(0)
    run = _bth_run(repo, cat)
    _write_manifest(store, decl, run.id)
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    audit = audit_parity_record("demo-record-v1", parity_store=store, catalog_dir=cat)
    codes = {b["code"] for b in audit["breaks"]}
    assert not codes & {"ORDER_VIOLATION", "ORDER_UNKNOWN"}, audit.breaks


def test_doctor_clock_reports_a_step_that_returns(monkeypatch) -> None:
    reads = [0]

    def _wall() -> float:
        # Out and back within three readings. Counted, not timed, so load cannot move it.
        reads[0] += 1
        step = _STEP.total_seconds() if 4 <= reads[0] <= 8 else 0.0
        return 1_700_000_000.0 + run_clock.boot_s() + step

    monkeypatch.setattr(run_clock, "_wall", _wall)
    report = run_clock.check_clock(2.0)
    assert not report["steady"] and report["jump_s"] > 40, report
    assert "docs/clock-steps.md" in report["message"]
    # A 75 ms step (measured on WSL2) must span several samples.
    assert run_clock.SAMPLE_INTERVAL_S <= 0.025


@pytest.mark.parametrize("offset", [_STEP, -_STEP])
def test_true_pre_results_amendment_passes_with_a_step(tmp_path, monkeypatch, offset) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    # +step: the amendment is stamped after the later run. -step: the run is stamped before it.
    _Sim.offset = offset if offset > timedelta(0) else timedelta(0)
    amend_parity_record(
        decl_path, reason="tweak", phase="pre_results", parity_store=store, catalog_dir=cat
    )
    _Sim.offset = offset if offset < timedelta(0) else timedelta(0)
    run = _bth_run(repo, cat)
    _Sim.offset = timedelta(0)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _write_manifest(store, decl, run.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", _cell(result, decl)


@pytest.mark.parametrize("offset", [_STEP, -_STEP])
def test_late_pre_results_amendment_is_refused_with_a_step(tmp_path, monkeypatch, offset) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _Sim.offset = offset if offset > timedelta(0) else timedelta(0)
    run = _bth_run(repo, cat)
    _Sim.offset = offset if offset < timedelta(0) else timedelta(0)
    # No catalog: the command cannot see the run, so only the grade can refuse the amendment.
    amend_parity_record(
        decl_path,
        reason="late",
        phase="pre_results",
        parity_store=store,
        catalog_dir=_empty_catalog(tmp_path),
    )
    _Sim.offset = timedelta(0)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _write_manifest(store, decl, run.id)
    with pytest.raises(ParityGradeError, match="after results exist"):
        _grade(store, cat)


def _empty_catalog(tmp_path: Path) -> Path:
    init_catalog(tmp_path / "empty-cat")
    return tmp_path / "empty-cat"


def test_a_day_long_run_still_sees_a_returned_step(monkeypatch) -> None:
    boot = [1000.0]
    offset = [0.0]
    monkeypatch.setattr(run_clock, "boot_s", lambda: boot[0])
    monkeypatch.setattr(run_clock, "_wall", lambda: 1_700_000_000.0 + boot[0] + offset[0])
    watch = run_clock.ClockWatch()
    for i in range(1, 86401):
        boot[0] += 1.0
        offset[0] = 42.6 if i == 50_000 else 0.0
        watch.sample()
    assert watch.jump_s() == pytest.approx(42.6, abs=0.01)


def _ledger_entry(entry_id: str, at: datetime, **payload: Any) -> Any:
    return ledger_mod.ParityLedgerEntry(
        entry_id=entry_id,
        kind="discrepancy",
        record_id="demo-record-v1",
        declaration_sha256="d" * 64,
        payload=json.dumps(payload),
        appended_at=at.isoformat(),
        prev_hash="",
        entry_hash="e" * 64,
        supersedes=None,
        pair_key=None,
    )


def _bare_run(at: datetime, facts: dict[str, Any] | None = None, run_id: str = "r") -> Run:
    return Run(
        project_slug="demo",
        command="x",
        argv=[],
        git_hash="0" * 40,
        git_branch="main",
        git_dirty=False,
        id=run_id,
        timestamp=at,
        declaration_blob_sha256="d" * 64,
        metadata=json.dumps({"run_order": facts}) if facts else None,
    )


def test_a_months_old_run_stays_ordered_against_a_stepped_entry() -> None:
    now = _Sim.now()
    entry = _ledger_entry("000009", now, clock_jump_s=42.6)
    assert run_vs_entry(_bare_run(now - timedelta(days=90)), entry, {}).value == BEFORE
    assert run_vs_entry(_bare_run(now + timedelta(days=90)), entry, {}).value == AFTER
    assert run_vs_entry(_bare_run(now - timedelta(seconds=5)), entry, {}).value == UNKNOWN


def test_confirmation_and_supersession_follow_recorded_order() -> None:
    now = _Sim.now()
    entry = _ledger_entry("000009", now)
    mark = _ledger_entry("000008", now - timedelta(days=1))
    # Stamped after the entry, but it saw the ledger before the entry was in it.
    early = _bare_run(now + _STEP, {"mark": "000008", "mark_hash": mark.entry_hash})
    context = SimpleNamespace(
        ledger_entries=(mark, entry), store_root=None, results_runs=(), grade_context=None
    )

    @order_context
    def _ask(**_kwargs: Any) -> bool:
        return started_after(early, datetime.fromisoformat(entry.appended_at))

    assert _ask(grade_context=context) is False
    boot = {"boot_id": "b"}
    failed = _bare_run(now, {**boot, "start_boot_s": 200.0, "end_boot_s": 201.0}, "failed")
    passed = _bare_run(now + _STEP, {**boot, "start_boot_s": 100.0, "end_boot_s": 101.0}, "passed")
    # The pass is stamped later but ran first: it must not supersede the failure.
    assert not strictly_later(passed, failed)
    assert strictly_later(failed, passed)  # one boot: the boot clock knows the order


def test_portable_replay_of_a_stepped_record_matches(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    _Sim.offset = _STEP
    declare_parity_record(decl_path, parity_store=store)
    _Sim.offset = timedelta(0)
    run = _bth_run(repo, cat)
    _write_manifest(store, decl, run.id)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    report_path, _report_body = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    bundle = tmp_path / "bundle.tar"
    export_portable_record(report_path, bundle, parity_store=store, catalog_dir=cat)
    imported = import_portable_record(
        bundle, parity_store=tmp_path / "other-store", out_dir=tmp_path / "out"
    )
    assert imported["verified"] is True, imported
