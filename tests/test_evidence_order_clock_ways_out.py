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
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

import bathos.run_clock as run_clock
import tests.test_parity_predicted_discrepancy_4128 as disc
import tests.test_parity_selectors_nc_4127 as nc_fixture
import tests.test_parity_wp55 as wp55
from bathos.catalog import write_run
from bathos.observations import create_observation
from bathos.parity.amend import amend_parity_record
from bathos.parity.amendments_g26 import hold_unknown_deviation
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import build_parity_report, render_report_html, render_report_markdown
from bathos.parity.run_order import (
    collecting_order_notes,
    order_context,
    order_notes,
    started_after,
)
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_judgements import install_declare_seed
from tests.test_evidence_order_clock import (
    _STEP,
    _bth_run,
    _grade,
    _grade_verify_report,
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


def test_an_ablation_arm_of_unknown_order_stays_blocked(tmp_path, monkeypatch) -> None:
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

    def _arm(run_id: str, at: datetime, meta: dict[str, Any] | None, on=None) -> None:
        on_record, on_decl, on_cids = on or (record, decl_p, cids)
        disc._write_run(
            cat,
            on_decl,
            run_id,
            ts=at,
            env_sha=env_sha,
            git_hash=git_sha,
            script_rel="scripts/arm_fix.py",
            metadata_extra=meta,
        )
        for pair in ("A-A", "A-N"):
            sha = disc.put_input_bytes(
                disc.ParityStore(store), f"in-{on_cids[pair]}".encode()
            ).sha256
            disc.write_ablation_evidence(
                store=store,
                record_id=on_record,
                arm_id="fix_trunc",
                cell_id=on_cids[pair],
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

    def _attribute(run_id: str, at: datetime, on=None) -> None:
        on_record, on_decl, on_file = on or (record, decl_p, disc_p)
        text = on_file.read_text(encoding="utf-8").split('\nrun_id = "run-arm')[0].rstrip("\n")
        on_file.write_text(f'{text}\nrun_id = "{run_id}"\n', encoding="utf-8")
        disc.set_ledger_clock(at)
        disc.register_attribution(
            on_file, record_id=on_record, parity_store=store, decl_path=on_decl
        )

    def _graded() -> Any:
        return _grade_verify_report(decl_p, store, cat)

    def _held(result: Any) -> None:
        (reason,) = [r for r in result["order_unknown"] if "run-arm-old" in r]
        assert "stays blocked" in reason and "bth supersede" not in reason, reason
        flags = {f for c in result["cells"] for f in c["flags"]}
        assert "order_unknown" in flags, flags
        assert "deviation_declared_after_results" not in flags, flags
        assert not [c for c in result["cells"] if c["verdict"] in ("pass", "declared_deviation")]

    _arm("run-arm-old", t2 + timedelta(seconds=40), {"run_order": {"jump_s": 42.6}})
    _attribute("run-arm-old", disc.LEDGER_CLOCK + timedelta(minutes=20))
    _held(_graded())
    _arm("run-arm-new", disc.LEDGER_CLOCK + timedelta(minutes=30), None)
    _attribute("run-arm-new", disc.LEDGER_CLOCK + timedelta(minutes=40))
    disc._git(["config", "core.hooksPath", "/dev/null"], cwd=repo)
    _supersede(cat, repo, "run-arm-old", "run-arm-new")
    _held(_graded())

    # The printed way on: a copy with a new record_id, its discrepancy file, and fresh runs. It
    # ends the order block; the discrepancy itself cannot be "before the ablation" any more.
    new = "rec-4439-arm-v2"
    new_p = repo / f"{new}.parity.bth.toml"
    new_disc = repo / f"{new}.discrepancies.bth.toml"
    # A judgement names its record: the new version needs its own.
    new_auth = disc._seed_auth_judgement(store, new, "jdg_4439000000000003")
    new_p.write_text(
        decl_p.read_text(encoding="utf-8").replace(record, new).replace(auth, new_auth),
        encoding="utf-8",
    )
    new_disc.write_text(_DISCREPANCY.replace("run:baseline", "run:v2-base"), encoding="utf-8")
    disc.set_ledger_clock(disc.LEDGER_CLOCK + timedelta(hours=2))
    declare_parity_record(new_p, parity_store=store)
    disc.set_ledger_clock(disc.LEDGER_CLOCK + timedelta(hours=3))
    disc.register_discrepancies(new_disc, record_id=new, parity_store=store, decl_path=new_p)
    t3 = disc.LEDGER_CLOCK + timedelta(hours=4)
    new_cids = disc._cids(new_p)
    disc._write_run(cat, new_p, "v2-base", ts=t3, env_sha=env_sha, git_hash=git_sha)
    for pair, ref in (("A-A", same), ("A-N", same + 4.0)):
        disc._seed_ev(
            store,
            record_id=new,
            cell_id=new_cids[pair],
            run_id="v2-base",
            ours=same,
            ref=ref,
            env_sha=env_sha,
        )
    disc._seed_passing_nc(
        store,
        cat,
        new_p,
        record_id=new,
        run_id="v2-nc",
        ts=t3 + timedelta(minutes=1),
        env_sha=env_sha,
        git_hash=git_sha,
        cell_id=new_cids["A-A"],
    )
    _arm("v2-arm", t3 + timedelta(minutes=2), None, on=(new, new_p, new_cids))
    _attribute("v2-arm", t3 + timedelta(minutes=3), on=(new, new_p, new_disc))
    result = _grade_verify_report(new_p, store, cat)
    assert "order_unknown" not in result, result["order_unknown"]
    verdicts = {c["cell_id"]: (c["verdict"], c["flags"]) for c in result["cells"]}
    flags = {f for _, found in verdicts.values() for f in found}
    assert not flags & {
        "attribution_unverified",
        "authority_judgement_invalid",
        "deviation_declared_after_results",
    }, verdicts
    # A limit (docs/clock-steps.md): the old record's runs of the arm script count against a
    # "before the ablation" discrepancy in the new one.
    assert "discrepancy_basis_mismatch" in flags, verdicts


# --- The as-registered control (finding 1) --------------------------------------


def _as_registered(result: Any) -> str:
    return result["dual_display_result"]["clauses"][0]["axes"]["result"]["value"]


def _amend_after_results(store: Path, cat: Path, repo: Path, decl_path: Path) -> None:
    obs = create_observation(
        ref="doi:10.1234/example",
        locator="Table 2",
        claim="the criteria need a change",
        bears_on="demo",
        catalog_dir=cat,
        project_root=repo,
    )
    jid = "jdg_4439000000000002"
    wp55._append_amend_judgement(store, jid, obs_id=obs.id, bears_on=["demo"])
    amend_parity_record(decl_path, judgement_id=jid, parity_store=store, catalog_dir=cat)


def _amended_with_old_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)  # results before the amendment
    _later()
    _nc(store, cat, decl_path, "nc-early", stamp=_Sim.now(), jump_s=42.6)
    _later(timedelta(seconds=30))
    _amend_after_results(store, cat, repo, decl_path)
    _later()
    _nc(store, cat, decl_path, "nc-late")
    _run_and_manifest(repo, store, cat, decl_path)
    return repo, store, cat, decl_path, tomllib.loads(decl_path.read_text(encoding="utf-8"))


def test_no_later_control_takes_the_place_of_an_unorderable_one(tmp_path, monkeypatch) -> None:
    _repo, store, cat, _decl_path, decl = _amended_with_old_control(tmp_path, monkeypatch)
    # Twice: the second grade reads the first one's result.
    for _ in range(2):
        result = _grade(store, cat)
        (reason,) = result["order_unknown"]
        assert "nc-early" in reason and "stays blocked" in reason, reason
        assert "INCONCLUSIVE" in _as_registered(result), _as_registered(result)
        used = result["grade_inputs"]["first_nc_run_ids_by_use"]
        assert used and not any(used.values()), used
        assert _cell(result, decl)["verdict"] == "pass", "the current result has its own control"


def test_a_new_current_control_clears_the_current_result_only(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)  # results before the amendment
    _later()
    _amend_after_results(store, cat, repo, decl_path)
    _nc(store, cat, decl_path, "nc-odd", stamp=_Sim.now() + timedelta(seconds=20), jump_s=42.6)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "inconclusive"
    (step,) = [r for r in result["order_unknown"] if "record a new control" in r]
    assert "nc-odd" in step and "as-registered result stays blocked" in step, step
    assert "bth supersede" not in step, step
    _later()
    _nc(store, cat, decl_path, "nc-new")
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", result.get("order_unknown")
    (reason,) = result["order_unknown"]
    assert "nc-odd" in reason and "stays blocked" in reason, reason
    assert "INCONCLUSIVE" in _as_registered(result)


# --- The way on from a result that stays blocked --------------------------------


def test_a_new_record_version_ends_a_block(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _amend(decl_path, store, cat)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    assert any("new record version" in r for r in _grade(store, cat)["order_unknown"])

    # The printed steps: a new record_id, declare, run, control, grade.
    new_path = repo / "demo-v2.parity.bth.toml"
    new_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("demo-record-v1", "demo-record-v2"),
        encoding="utf-8",
    )
    sidecar = repo / "s.bth.toml"
    sidecar.write_text(
        sidecar.read_text(encoding="utf-8")
        .replace("demo-record-v1", "demo-record-v2")
        .replace("demo.parity.bth.toml", new_path.name),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--no-verify", "-qm", "v2"], cwd=repo, check=True)
    _later()
    declare_parity_record(new_path, parity_store=store)
    _later()
    run = _bth_run(repo, cat)
    new_decl = tomllib.loads(new_path.read_text(encoding="utf-8"))
    _write_manifest(store, new_decl, run.id, record_id="demo-record-v2")
    _nc(store, cat, new_path, "nc-v2", record_id="demo-record-v2")
    result = _grade_verify_report(new_path, store, cat)
    assert _cell(result, new_decl)["verdict"] == "pass", (
        _cell(result, new_decl),
        result.get("order_unknown"),
    )
    assert "order_unknown" not in result


# --- Each role ------------------------------------------------------------------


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


def test_running_again_clears_a_run_that_read_another_copy(tmp_path, monkeypatch) -> None:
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
    assert "run it again" in reason.lower(), reason
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, run.id, new.id)
    result = _grade(store, cat)
    assert _cell(result, decl)["verdict"] == "pass", result.get("order_unknown")


def test_only_a_run_again_note_is_dropped_by_retiring_the_run(tmp_path) -> None:
    run = _anchored_row(jump_s=42.6)
    stamp = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    entry = SimpleNamespace(
        entry_id="0000000001",
        entry_hash="h",
        record_id="r",
        appended_at=stamp.isoformat(),
        kind="discrepancy",
        payload="{}",
    )

    @order_context
    def _check(*, grade_context: Any) -> bool | None:  # noqa: ARG001
        return started_after(run, stamp)

    @collecting_order_notes
    def _grade_like() -> list[str]:
        ctx = SimpleNamespace(ledger_entries=[entry], store_root=tmp_path, results_runs=())
        assert _check(grade_context=ctx) is None, "unknown is not a plain no"
        return order_notes(frozenset({run.id}))

    (reason,) = _grade_like()
    assert "stays blocked" in reason and "bth supersede" not in reason, reason


def _anchored_row(**facts: Any) -> Any:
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
    result = _grade_verify_report(decl_path, store, cat, evidence_run_ids=[new.id])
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
    assert "other-old" not in check["run_ids"], check


# --- The report ------------------------------------------------------------------


def test_the_report_says_why_a_superseding_rerun_reads_retrospective(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    _later()
    new = _run_and_manifest(repo, store, cat, decl_path)
    _supersede(cat, repo, "run-odd", new.id)
    _grade_verify_report(decl_path, store, cat)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    _path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat, write=False
    )
    sentence = "a superseded run still counts as a result that existed"
    assert "retrospective" in json.dumps(report["clauses"]), report["clauses"]
    assert sentence in render_report_markdown(report)
    assert sentence in render_report_html(report)


# --- A route P confirmation run (finding 3) -------------------------------------


@pytest.mark.parametrize("unsteady", ["confirmation", "reexecution"])
def test_a_confirmation_run_of_unknown_order_stays_blocked(tmp_path, monkeypatch, unsteady) -> None:
    freeze_ledger_clock(monkeypatch)
    fx = wp55._setup_route_p_fixture(tmp_path, anchor_holdout=True)
    store, cat, decl_path = fx["store"], fx["cat"], fx["decl_path"]
    obs_id = wp55._make_ref_observation(
        cat=cat,
        store=store,
        repo=fx["repo"],
        run_id="r-ref-obs-p",
        bears_on="D-LATE",
        timestamp=fx["t0_ts"] + timedelta(seconds=10),
    )
    jid = "jdg_4444000000000003"
    wp55._append_amend_judgement(store, jid, obs_id=obs_id, bears_on=["D-LATE", fx["created_id"]])
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=3))
    amend_parity_record(decl_path, judgement_id=jid, parity_store=store, catalog_dir=cat)
    at = LEDGER_CLOCK + timedelta(minutes=4)
    pool = fx["h_pool"]
    step = {"run_order": {"jump_s": 600.0}}
    held_out = {"confirmation_of": "D-LATE", "heldout_inputs": pool[:2]}

    def _ev(run_id: str, cid: str, ref: float, sha: str, **meta: Any) -> None:
        wp55._write_ev_run(
            store=store,
            cat=cat,
            decl_path=decl_path,
            record_id="wp55-rp-v1",
            cell_id=cid,
            run_id=run_id,
            ours=np.array([1.0], dtype=np.float32),
            ref=np.array([ref], dtype=np.float32),
            timestamp=at,
            env_sha=fx["env_sha"],
            input_ours=sha,
            input_ref=sha,
            metadata=meta or None,
        )

    _ev("r-v2-0", fx["cid0"], 1.0, "1" * 64)
    _ev(
        "r-conf",
        fx["cid1"],
        9.0,
        pool[0],
        **held_out,
        **(step if unsteady == "confirmation" else {}),
    )
    write_run(
        Run(
            id="r-reexec",
            project_slug="demo",
            command="bth run ref_reexec.py",
            argv=["bth", "run", "ref_reexec.py"],
            git_hash=wp55._REF_COMMIT_1,
            git_branch="main",
            git_dirty=False,
            epistemic_class="exploratory",
            stage_name="exploration",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=at,
            metadata=json.dumps(
                {
                    **held_out,
                    "reproduces_observation": obs_id,
                    "reproduced": True,
                    **(step if unsteady == "reexecution" else {}),
                }
            ),
        ),
        cat,
    )
    wp55._store_ref_only_loaded_files(store, "r-reexec")
    bad = "r-conf" if unsteady == "confirmation" else "r-reexec"
    for _ in range(2):
        result = _grade_verify_report(decl_path, store, cat)
        (reason,) = result["order_unknown"]
        assert bad in reason and "stays blocked" in reason, reason
        cell = next(c for c in result["cells"] if c["cell_id"] == fx["cid1"])
        assert cell["verdict"] == "inconclusive", cell
        assert "deviation_declared_after_results" not in cell["flags"], cell


# --- NC-tighten: the reviewer's own fixture (finding 1 and the current control) ---


class _Built(Exception):
    pass


def _nc_tighten(tmp_path, monkeypatch, unsteady: str, jump: float):
    """``test_parity_selectors_nc_4127``'s fixture up to its first grade after the tightening."""
    freeze_ledger_clock(monkeypatch)

    def _write(run, cat):
        if run.id == unsteady:
            run.metadata = json.dumps({"run_order": {"jump_s": jump}})
        write_run(run, cat)

    real_nc = nc_fixture.write_negative_control_evidence

    def _write_nc(**kwargs):
        if kwargs["run_id"] == unsteady == "nc-v1":  # it misses its planted error
            ref = kwargs["reference_arrays"]
            kwargs["ours_arrays"] = ref
            kwargs["compared_calls"] = matching_both_sides(ref, ref)
        real_nc(**kwargs)

    real_grade = nc_fixture.grade_parity_record

    def _grade_until_amended(*args, **kwargs):
        out = str(kwargs.get("output_path", ""))
        if out.endswith("res_dual_check.json"):
            raise _Built
        graded = real_grade(*args, **kwargs)
        # A control that misses its error fails the fixture's own first assert; skip that one.
        return SimpleNamespace(result={"cells": []}) if out.endswith("res_am.json") else graded

    monkeypatch.setattr(nc_fixture, "write_run", _write)
    monkeypatch.setattr(nc_fixture, "write_negative_control_evidence", _write_nc)
    monkeypatch.setattr(nc_fixture, "grade_parity_record", _grade_until_amended)
    with pytest.raises(_Built):
        nc_fixture.test_nc_tighten_amendment_dual_display_portable_and_audit(tmp_path)
    return tmp_path / "repo" / "rec-4127-am.parity.bth.toml", tmp_path / "store", tmp_path / "cat"


def test_nc_tighten_shows_no_later_control_as_registered(tmp_path, monkeypatch) -> None:
    decl_p, store, cat = _nc_tighten(tmp_path, monkeypatch, "nc-v1", 200.0)
    for _ in range(2):
        result = _grade_verify_report(decl_p, store, cat)
        assert any("nc-v1" in r and "stays blocked" in r for r in result["order_unknown"])
        assert result["grade_inputs"]["first_nc_run_ids_by_use"] == {"u-bit": []}
        assert "INCONCLUSIVE" in _as_registered(result), _as_registered(result)


def test_nc_tighten_current_control_of_unknown_order_is_recorded_again(
    tmp_path, monkeypatch
) -> None:
    decl_p, store, cat = _nc_tighten(tmp_path, monkeypatch, "nc-v2", 100.0)
    result = _grade_verify_report(decl_p, store, cat)
    reasons = [r for r in result["order_unknown"] if "nc-v2" in r]
    # A second reason holds only the as-registered result: nc-v2 may predate the amendment.
    assert any("record a new control" in r for r in reasons), reasons
    nc_fixture._write_completed_run(
        cat,
        decl_p,
        "nc-v3",
        ts=LEDGER_CLOCK + timedelta(minutes=30),
        env_sha=nc_fixture.complete_reference_env_blob(store),
        git_hash=subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=decl_p.parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip(),
    )
    eq = np.array([1.0, 2.0], dtype=np.float32)
    diff = np.array([5.0, 6.0], dtype=np.float32)
    cids = disc._cids(decl_p)
    sides = {cids["A-A"]: eq, cids["A-N"]: diff}
    nc_fixture.write_negative_control_evidence(
        store=store,
        record_id="rec-4127-am",
        use_id="u-bit",
        run_id="nc-v3",
        actor=nc_fixture._ACTOR_NC,
        cell_arrays={c: {"ours": a, "ref": eq} for c, a in sides.items()},
        cell_specs=[
            {"cell_id": c, "compared_calls": matching_both_sides({"scores": a}, {"scores": eq})}
            for c, a in sides.items()
        ],
    )
    result = _grade_verify_report(decl_p, store, cat)
    assert not [r for r in result.get("order_unknown", []) if "record a new control" in r]
    assert not [c for c in result["cells"] if "order_unknown" in c["flags"]], result["cells"]


# --- Other shapes of the same states ---------------------------------------------


def test_an_exploratory_amendment_still_holds_the_confirmatory_as_registered(
    tmp_path, monkeypatch
) -> None:
    repo, store, cat, decl_path, _ = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    _later()
    _nc(store, cat, decl_path, "nc-early", stamp=_Sim.now(), jump_s=42.6)
    _later(timedelta(seconds=30))
    text = decl_path.read_text(encoding="utf-8")
    assert 'mode = "confirmatory"' in text
    decl_path.write_text(
        text.replace('mode = "confirmatory"', 'mode = "exploratory"'), encoding="utf-8"
    )
    _amend_after_results(store, cat, repo, decl_path)
    _later()
    _nc(store, cat, decl_path, "nc-late")
    _run_and_manifest(repo, store, cat, decl_path)
    result = _grade_verify_report(decl_path, store, cat)
    assert any("nc-early" in r for r in result.get("order_unknown", [])), result
    assert "INCONCLUSIVE" in _as_registered(result), _as_registered(result)


def test_a_replaced_unsteady_control_survives_export_and_import(tmp_path, monkeypatch) -> None:
    _repo, store, cat, decl_path, _decl = _amended_with_old_control(tmp_path, monkeypatch)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat)
    report_path, _ = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    bundle = tmp_path / "bundle.tar"
    export_portable_record(report_path, bundle, parity_store=store, catalog_dir=cat)
    imported = import_portable_record(
        bundle, parity_store=tmp_path / "other-store", out_dir=tmp_path / "out"
    )
    assert imported["verified"] is True, imported


@pytest.mark.parametrize("other_flag", [None, "input_mismatch"])
def test_a_cell_that_fails_for_something_else_stays_failed(other_flag) -> None:
    cell = {"verdict": "fail", "flags": ["deviation_declared_after_results"]}
    if other_flag:
        cell["flags"].append(other_flag)
    hold_unknown_deviation(cell)
    assert cell["verdict"] == ("fail" if other_flag else "inconclusive")
    assert "deviation_declared_after_results" not in cell["flags"]


# --- The new version, following the printed steps as written ----------------------


def _declare_new_version(repo: Path, store: Path, decl_path: Path) -> Path:
    """Only what the reason says: a copy with a new record_id, declared."""
    new_path = repo / "demo-v2.parity.bth.toml"
    text = decl_path.read_text(encoding="utf-8")
    new_path.write_text(
        text.replace('record_id = "demo-record-v1"', 'record_id = "demo-record-v2"'),
        encoding="utf-8",
    )
    declare_parity_record(new_path, parity_store=store)
    return new_path


def test_a_new_version_can_be_declared_from_an_amended_declaration(tmp_path, monkeypatch) -> None:
    repo, store, cat, decl_path, decl = _project(tmp_path, monkeypatch)
    declare_parity_record(decl_path, parity_store=store)
    _later()
    _run_and_manifest(repo, store, cat, decl_path)
    _later()
    _amend_after_results(store, cat, repo, decl_path)
    assert "[amendment]" in decl_path.read_text(encoding="utf-8")
    _write_evidence(
        store, cat, decl, _facts_run(decl_path, "run-odd", timedelta(seconds=20), jump_s=42.6)
    )
    assert _grade(store, cat)["order_unknown"]
    _later()
    new_path = _declare_new_version(repo, store, decl_path)
    sidecar = repo / "s.bth.toml"
    sidecar.write_text(
        sidecar.read_text(encoding="utf-8")
        .replace("demo-record-v1", "demo-record-v2")
        .replace("demo.parity.bth.toml", new_path.name),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--no-verify", "-qm", "v2"], cwd=repo, check=True)
    _later()
    run = _bth_run(repo, cat)
    new_decl = tomllib.loads(new_path.read_text(encoding="utf-8"))
    _write_manifest(store, new_decl, run.id, record_id="demo-record-v2")
    _nc(store, cat, new_path, "nc-v2", record_id="demo-record-v2")
    result = _grade_verify_report(new_path, store, cat)
    assert "order_unknown" not in result
    assert _cell(result, new_decl)["verdict"] == "pass", _cell(result, new_decl)
