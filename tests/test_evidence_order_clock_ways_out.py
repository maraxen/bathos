"""Second review of the run-order change (debt 4439): a wrong order must not read as known, and
every `order unknown` either has a printed step that ends in a normal grade or says it stays.

Same simulated clock as ``test_evidence_order_clock``: nothing here reads or changes the machine's
wall clock.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import bathos.run_clock as run_clock
import tests.test_parity_predicted_discrepancy_4128 as disc
from bathos.catalog import write_run
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.report import build_parity_report, render_report_html, render_report_markdown
from bathos.parity.run_order import (
    collecting_order_notes,
    order_context,
    order_notes,
    started_after,
)
from tests._parity_compared_calls import matching_both_sides
from tests._parity_judgements import install_declare_seed
from tests.test_evidence_order_clock import (
    _STEP,
    _bth_run,
    _grade,
    _project,
    _seeds,
    _Sim,
    _sim_clock,
    _write_manifest,
)
from tests.test_evidence_order_clock_review import (
    _amend,
    _audit_with_basis,
    _later,
    _nc,
    _restore_base,
    _run_and_manifest,
    _supersede,
    _verify,
)
from tests.test_parity_grader_core import _anchored, _cell, _cell_id, _write_evidence

__all__ = ["_restore_base", "_seeds", "_sim_clock"]


@pytest.fixture(autouse=True)
def _declare_seed(_seeds: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _facts_run(decl_path: Path, run_id: str, at: timedelta, **facts: Any) -> Any:
    row = _anchored(decl_path, run_id, timestamp=_Sim.now() + at)
    row.metadata = json.dumps({"run_order": facts})
    return row


def _retire_steps(reason: str) -> list[str]:
    return [part.split('"<reason>"')[0] for part in reason.split("`bth supersede add run ")[1:]]


# --- B1: the start stamp ------------------------------------------------------


@pytest.mark.parametrize(
    "offsets,stamp_offset",
    [
        ([42.6, 42.6, 42.6, 42.6, 42.6, 42.6, 42.6, 42.6, 0, 0], 42.6),  # corrected late
        ([0, 0, 0, 0, 0, 0, 0, 0, 42.6, 42.6], 0),  # the same data seen from the other side
        ([42.6, 42.6, 42.6, 0, 42.6, 42.6], 42.6),  # one brief sample of the other level
    ],
)
def test_two_clock_levels_leave_the_start_stamp_undecided(
    monkeypatch, offsets, stamp_offset
) -> None:
    boot = [1000.0]
    level = [float(offsets[0])]
    monkeypatch.setattr(run_clock, "boot_s", lambda: boot[0])
    monkeypatch.setattr(run_clock, "_wall", lambda: 1_700_000_000.0 + boot[0] + level[0])
    watch = run_clock.ClockWatch()
    for offset in offsets[1:]:
        boot[0] += 0.02
        level[0] = float(offset)
        watch.sample()
    assert watch.stamp_jump_s(1_700_000_000.0 + stamp_offset) > 40


def test_a_day_of_ordinary_slew_is_not_a_displaced_stamp(monkeypatch) -> None:
    boot = [1000.0]
    monkeypatch.setattr(run_clock, "boot_s", lambda: boot[0])
    # 100 ppm: 8.6 s over a day, never a step between two samples.
    monkeypatch.setattr(
        run_clock, "_wall", lambda: 1_700_000_000.0 + boot[0] + (boot[0] - 1000.0) * 1e-4
    )
    watch = run_clock.ClockWatch()
    for _ in range(1440):
        boot[0] += 60.0
        watch.sample()
    assert watch.stamp_jump_s(1_700_000_000.0) == 0.0
    assert watch.jump_s() == 0.0


def _manifest(store: Path, decl: dict[str, Any], run_id: str, *, agrees: bool) -> None:
    ours = np.array([1.0, 2.0], dtype=np.float32)
    ref = ours.copy() if agrees else ours + 5.0
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run_id,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
    )


def test_a_clock_corrected_late_in_a_run_cannot_retire_a_later_failure(
    tmp_path, monkeypatch
) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    started = tmp_path / "child-started"
    (repo / "s.py").write_text(
        f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(2)\n"
        "print('{\"score\": 1.0}')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "commit", "--no-verify", "-qam", "u"], cwd=repo, check=True)
    began: list[float] = []

    def _wall() -> float:
        if started.exists():
            began.append(run_clock.boot_s())
            if began[-1] - began[0] > 1.6:
                _Sim.offset = timedelta(0)  # corrected late in the run
        return _Sim.now().timestamp()

    monkeypatch.setattr(run_clock, "_wall", _wall)
    monkeypatch.setattr(run_clock, "boot_id", lambda: "boot-a")
    _Sim.offset = _STEP
    first = _bth_run(repo, cat)
    _Sim.offset = timedelta(0)
    _manifest(store, decl, first.id, agrees=True)
    started.unlink()
    monkeypatch.setattr(run_clock, "boot_id", lambda: "boot-b")
    second = _bth_run(repo, cat)
    _manifest(store, decl, second.id, agrees=False)
    assert second.timestamp < first.timestamp, "the fixture must stamp the later run earlier"
    _supersede(cat, repo, second.id, first.id)  # the later failure "replaced" by the earlier pass
    result = _grade(store, cat)
    cell = _cell(result, decl)
    assert cell["verdict"] != "pass", (cell, result.get("order_unknown"))
    assert any("supersession" in r for r in result["order_unknown"])


# --- B2: a supersession between two runs nothing can order ---------------------


def test_following_the_printed_step_lifts_an_unknown_supersession(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    for run_id, boot, at in (("run-x", "boot-a", 0), ("run-y", "boot-b", 20)):
        _write_evidence(
            store,
            cat,
            decl,
            _facts_run(decl_path, run_id, timedelta(seconds=at), boot_id=boot, jump_s=42.6),
        )
    _supersede(cat, repo, "run-x", "run-y")
    (reason,) = [r for r in _grade(store, cat)["order_unknown"] if "supersession" in r]
    assert _retire_steps(reason) == ["run-x run <new run id> ", "run-y run <new run id> "], reason
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-y", new.id)
    assert _cell(_grade(store, cat), decl)["verdict"] == "inconclusive", "x is still not retired"
    _supersede(cat, repo, "run-x", new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", result.get("order_unknown")
    assert "order_unknown" not in result
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _verify(decl_path, store, cat).verified


# --- B3: a basis run near a ledger entry ---------------------------------------


def _with_basis(decl_path: Path, store: Path, run_id: str) -> None:
    from bathos.parity.grader_kinds import write_basis_evidence

    text = decl_path.read_text(encoding="utf-8")
    old = f'run_id = "{run_id}"'
    assert old not in text
    text = text.replace(
        'basis = "owner_stated"\n',
        'basis = "owner_stated"\nbasis_evidence = { run_id = "' + run_id + '", '
        'data_tier = "toy", shapes = ["2"], dtypes = ["float32"] }\n',
    )
    decl_path.write_text(text, encoding="utf-8")
    write_basis_evidence(
        store, run_id=run_id, data_tier="toy", shapes={"scores": [2]}, dtypes={"scores": "float32"}
    )


def test_a_basis_run_near_an_amendment_does_not_hold_the_grade(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    _with_basis(decl_path, store, "run-basis")
    declare_parity_record(decl_path, parity_store=store)
    _later()
    write_run(_facts_run(decl_path, "run-basis", timedelta(0), boot_id="boot-a", jump_s=42.6), cat)
    _later(timedelta(seconds=20))
    _amend(decl_path, store, cat)
    _later()
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _run_and_manifest(repo, store, cat, decl_path)
    result = _grade(store, cat)
    assert "order_unknown" not in result, result["order_unknown"]
    assert "order_unknown" not in _cell(result, decl)["flags"]


def test_the_audit_names_the_way_out_of_an_unknown_basis_order(tmp_path, monkeypatch) -> None:
    found = _audit_with_basis(tmp_path, monkeypatch, offset_s=20.0, jump_s=42.6)
    against_declaration = [b for b in found if "declaration ledger entry" in b["message"]]
    assert against_declaration, found
    message = against_declaration[0]["message"]
    assert "name a new basis run in an amended declaration" in message, message
    assert "bth supersede" not in message, message


def test_the_step_printed_for_basis_against_evidence_ends_in_a_pass(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    _with_basis(decl_path, store, "run-basis")
    declare_parity_record(decl_path, parity_store=store)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _later()
    write_run(_facts_run(decl_path, "run-basis", timedelta(0), boot_id="boot-a", jump_s=42.6), cat)
    _later(timedelta(seconds=20))
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-near", timedelta(0), boot_id="boot-b")
    )
    (reason,) = [r for r in _grade(store, cat)["order_unknown"] if "basis" in r]
    assert _retire_steps(reason) == ["run-near run <new run id> "], reason
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-near", new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", result.get("order_unknown")
    assert "order_unknown" not in result


# --- B4: an ablation arm --------------------------------------------------------

_DISCREPANCY = """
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
"""


def test_running_an_ablation_arm_again_clears_its_unknown_order(tmp_path, monkeypatch) -> None:
    disc.freeze_ledger_clock(monkeypatch)
    repo, store, cat = tmp_path / "repo", tmp_path / "store", tmp_path / "cat"
    git_sha = disc._init_repo(repo)
    disc.init_catalog(cat)
    disc.seed_default_test_registry(store)
    disc.seed_scaffold_judgements(store)
    env_sha = disc.complete_reference_env_blob(store)
    record = "rec-4439-arm"
    decl_p = repo / f"{record}.parity.bth.toml"
    disc_p = repo / f"{record}.discrepancies.bth.toml"
    auth = disc._seed_auth_judgement(store, record, "jdg_4439000000000001")
    decl_p.write_text(
        disc._decl_toml(
            record,
            pairs=("A-A", "A-N"),
            auth_jid=auth,
            incompat_by_pair={
                "A-N": 'incompatibility = { class = "reference_defect", behaviour = '
                '"bug_compatible", discrepancy_id = "D-TRUNC" }'
            },
        ),
        encoding="utf-8",
    )
    disc_p.write_text(_DISCREPANCY, encoding="utf-8")
    declare_parity_record(decl_p, parity_store=store)
    cids = disc._cids(decl_p)
    same = np.array([1.0, 2.0], dtype=np.float32)
    t1 = disc.LEDGER_CLOCK + timedelta(minutes=5)
    disc._write_run(cat, decl_p, "run-base", ts=t1, env_sha=env_sha, git_hash=git_sha)
    for pair, ref in (("A-A", same), ("A-N", same + 4.0)):
        disc._seed_ev(
            store,
            record_id=record,
            cell_id=cids[pair],
            run_id="run-base",
            ours=same,
            ref=ref,
            env_sha=env_sha,
        )
    disc._seed_passing_nc(
        store,
        cat,
        decl_p,
        record_id=record,
        run_id="nc-1",
        ts=t1 + timedelta(seconds=10),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=cids["A-A"],
    )
    t2 = disc.LEDGER_CLOCK + timedelta(minutes=10)
    disc.set_ledger_clock(t2)
    disc.register_discrepancies(disc_p, record_id=record, parity_store=store, decl_path=decl_p)

    def _arm(run_id: str, at: datetime, meta: dict[str, Any] | None) -> None:
        disc._write_run(
            cat,
            decl_p,
            run_id,
            ts=at,
            env_sha=env_sha,
            git_hash=git_sha,
            script_rel="scripts/arm_fix.py",
            metadata_extra=meta,
        )
        for pair in ("A-A", "A-N"):
            sha = disc.put_input_bytes(
                disc.ParityStore(store), f"in-{cids[pair]}".encode()
            ).sha256
            disc.write_ablation_evidence(
                store=store,
                record_id=record,
                arm_id="fix_trunc",
                cell_id=cids[pair],
                run_id=run_id,
                ours_arrays={"scores": same},
                reference_arrays={"scores": same},
                input_sha256={"ours": [sha], "reference": [sha]},
                compared_calls=matching_both_sides({"scores": same}, {"scores": same}),
                witnesses={
                    "reference_checkout": {
                        "commit": disc._REF_COMMIT,
                        "dirty": False,
                        "status": "ok",
                    }
                },
                ref_env_blob_sha256=env_sha,
            )

    def _attribute(run_id: str, at: datetime) -> None:
        text = disc_p.read_text(encoding="utf-8").split('\nrun_id = "run-arm')[0].rstrip("\n")
        disc_p.write_text(f'{text}\nrun_id = "{run_id}"\n', encoding="utf-8")
        disc.set_ledger_clock(at)
        disc.register_attribution(disc_p, record_id=record, parity_store=store, decl_path=decl_p)

    def _graded() -> Any:
        return grade_parity_record(
            decl_p, parity_store=store, catalog_dir=cat, track_run=False
        ).result

    _arm("run-arm-old", t2 + timedelta(seconds=40), {"run_order": {"jump_s": 42.6}})
    _attribute("run-arm-old", disc.LEDGER_CLOCK + timedelta(minutes=20))
    held = _graded()
    assert any("run-arm-old" in r for r in held["order_unknown"])
    _arm("run-arm-new", disc.LEDGER_CLOCK + timedelta(minutes=30), None)
    _attribute("run-arm-new", disc.LEDGER_CLOCK + timedelta(minutes=40))
    stored = grade_parity_record(decl_p, parity_store=store, catalog_dir=cat, track_run=False)
    assert stored.result["order_unknown"], "not retired yet"
    # The replay must find the arm runs its grade ordered.
    assert grade_parity_record(
        decl_p, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    ).verified
    disc._git(["config", "core.hooksPath", "/dev/null"], cwd=repo)
    _supersede(cat, repo, "run-arm-old", "run-arm-new")
    # A supersession recorded after a grade does not change what that grade replays.
    assert grade_parity_record(
        decl_p, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    ).verified
    result = _graded()
    assert "order_unknown" not in result, result["order_unknown"]
    assert not [c for c in result["cells"] if "order_unknown" in c["flags"]]
    grade_parity_record(decl_p, parity_store=store, catalog_dir=cat)
    assert grade_parity_record(
        decl_p, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    ).verified


# --- Every other reason: follow the step, or say it stays -----------------------


def test_a_control_snapshot_note_is_lifted_by_the_printed_step(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _nc(store, cat, decl_path, "nc-early", stamp=_Sim.now(), jump_s=42.6)
    _later(timedelta(seconds=20))
    _amend(decl_path, store, cat)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    assert any("nc-early" in r for r in _grade(store, cat)["order_unknown"])
    _later()
    _nc(store, cat, decl_path, "nc-late")
    result = _grade(store, cat)
    assert "order_unknown" not in result, result["order_unknown"]
    assert _cell(result, decl)["verdict"] == "pass", _cell(result, decl)
    grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    assert _verify(decl_path, store, cat).verified


def test_an_unknown_order_that_refuses_an_amendment_says_it_stays(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _amend(decl_path, store, cat)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    reasons = [r for r in _grade(store, cat)["order_unknown"] if "run-odd" in r]
    assert len(reasons) == 1 and "stays blocked" in reasons[0], reasons
    assert "bth supersede" not in reasons[0], reasons
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-odd", new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive"
    assert any("run-odd" in r and "stays blocked" in r for r in result["order_unknown"])


def test_sync_is_advised_only_where_it_can_help(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _amend(decl_path, store, cat)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    # The run reads a copy that has one more entry than the store being graded.
    copy = tmp_path / "store-copy"
    shutil.copytree(store, copy)
    other = repo / "other.parity.bth.toml"
    other.write_text(
        decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "other-record-v1"),
        encoding="utf-8",
    )
    declare_parity_record(other, parity_store=copy)
    _later()
    monkeypatch.setenv("BTH_PARITY_STORE", str(copy))
    run = _bth_run(repo, cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    _write_manifest(store, decl, run.id)
    reasons = [r for r in _grade(store, cat)["order_unknown"] if run.id in r]
    assert reasons and all("bth parity sync" in r for r in reasons), reasons
    shutil.copytree(copy, store, dirs_exist_ok=True)  # what a sync brings
    result = _grade(store, cat)
    assert "order_unknown" not in result, result["order_unknown"]
    assert _cell(result, decl)["verdict"] == "pass"


def test_sync_is_not_advised_when_the_copy_lacked_the_entry(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    copy = tmp_path / "store-copy"
    shutil.copytree(store, copy)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    monkeypatch.setenv("BTH_PARITY_STORE", str(copy))
    run = _bth_run(repo, cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    _write_manifest(store, decl, run.id)
    (reason,) = [r for r in _grade(store, cat)["order_unknown"] if run.id in r]
    assert "bth parity sync" not in reason, reason
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, run.id, new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", result.get("order_unknown")


def test_a_retired_run_no_longer_holds_a_note_from_the_later_checks(tmp_path) -> None:
    """``started_after`` (confirmation runs, amendment basis and controls) only ever counts a run
    that is known to be later, so retiring the run may lift its note."""
    from types import SimpleNamespace

    run = _anchored_row(jump_s=42.6)
    entry = SimpleNamespace(
        entry_id="0000000001",
        entry_hash="h",
        appended_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC).isoformat(),
        kind="discrepancy",
        payload="{}",
    )

    @order_context
    def _check(*, grade_context: Any) -> bool:  # noqa: ARG001
        return started_after(run, datetime(2026, 12, 1, 12, 0, tzinfo=UTC))

    @collecting_order_notes
    def _grade_like() -> tuple[bool, list[str], list[str]]:
        ctx = SimpleNamespace(ledger_entries=[entry], store_root=tmp_path, results_runs=())
        known = _check(grade_context=ctx)
        return known, order_notes(), order_notes(frozenset({run.id}))

    known, held, after = _grade_like()
    assert not known and held and not after, (known, held, after)


def test_an_unknown_amendment_basis_order_asks_for_a_new_basis_run(tmp_path) -> None:
    from types import SimpleNamespace

    run = _anchored_row(jump_s=42.6)
    stamp = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    entry = SimpleNamespace(
        entry_id="0000000001",
        entry_hash="h",
        appended_at=stamp.isoformat(),
        kind="discrepancy",
        payload="{}",
    )

    @order_context
    def _check(*, grade_context: Any) -> bool:  # noqa: ARG001
        return started_after(run, stamp, basis=True)

    @collecting_order_notes
    def _grade_like() -> list[str]:
        ctx = SimpleNamespace(ledger_entries=[entry], store_root=tmp_path, results_runs=())
        assert not _check(grade_context=ctx)
        return order_notes(frozenset({run.id}))

    (reason,) = _grade_like()
    assert "name the new run in an amended declaration" in reason, reason
    assert "bth supersede" not in reason, reason


def _anchored_row(**facts: Any) -> Any:
    from bathos.schema import Run

    return Run(
        id="run-later",
        project_slug="demo",
        command="bth run ev.py",
        argv=[],
        git_hash="0" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=datetime(2026, 12, 1, 12, 0, 20, tzinfo=UTC),
        metadata=json.dumps({"run_order": facts}),
    )


def test_an_evidence_filter_does_not_drop_an_unknown_order(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    # Retired and filtered out, it must not be taken for a run of no cell.
    _supersede(cat, repo, "run-odd", new.id)
    result = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        evidence_run_ids=[new.id],
        track_run=False,
    ).result
    assert any("run-odd" in r for r in result["order_unknown"])
    assert _cell(result, decl)["verdict"] == "inconclusive"


def test_an_unrelated_supersession_is_not_recorded(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    for run_id, at in (("other-old", 0), ("other-new", 600)):
        write_run(_facts_run(decl_path, run_id, timedelta(seconds=at)), cat)
    _supersede(cat, repo, "other-old", "other-new")
    result = _grade(store, cat)
    check = result["grade_inputs"]["order_check"]
    assert "cleared_run_ids" not in check and "other-old" not in check["run_ids"], check


# --- The report ------------------------------------------------------------------


def test_the_report_says_why_a_superseding_rerun_reads_retrospective(
    tmp_path, monkeypatch
) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-odd", new.id)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    _path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat, write=False
    )
    sentence = "a superseded run still counts as a result that existed"
    assert "retrospective" in json.dumps(report["clauses"]), report["clauses"]
    assert sentence in render_report_markdown(report)
    assert sentence in render_report_html(report)
