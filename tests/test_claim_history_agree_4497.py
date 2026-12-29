"""A claim and `parity history` take a store's own results from one list (debt 4497)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.claim import parse_claim, validate_claim
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.history import query_parity_history
from bathos.parity.ledger import KIND_REGISTRATION, read_entries
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.register import register_parity_record
from bathos.parity.regrade import regrade_parity_record
from bathos.parity.report import build_parity_report, show_parity_report
from bathos.schema import Run
from bathos.viz import parity_data as pd
from tests import test_claim_newest_parity_result_4497 as newest
from tests import test_parity_wp51_claim_binding as wp51
from tests._parity_env_seed import complete_reference_env_blob, keyed_both_sides
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

BAD = "r-ev-bad"


def _files(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()}


def _two_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Path]:
    """Store A can also hold a failing run; store B, copied before, only the passing one."""
    fx = newest._workspace(tmp_path, monkeypatch, with_grade=False)
    other = tmp_path / "store_b"
    shutil.copytree(fx["store"], other)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=fx["decl_sha"],
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=BAD,
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        fx["cat"],
    )
    ours = {"scores": np.array([9.0, 9.0], dtype=np.float32)}
    ref = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    before = _files(fx["store"])
    write_cell_evidence(
        store=fx["store"],
        record_id=fx["record_id"],
        cell_id=fx["cell_id"],
        run_id=BAD,
        ours_arrays=ours,
        reference_arrays=ref,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(fx["store"], BAD, ours_arrays=ours, ref_arrays=ref),
        witnesses={
            "reference_checkout": {
                "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                "dirty": False,
                "status": "ok",
            }
        },
        ref_env_blob_sha256=complete_reference_env_blob(fx["store"]),
    )
    fx["bad"] = {path: path.read_bytes() for path in _files(fx["store"]) - before}
    return fx, other


def _failing_run(fx: dict[str, Any], present: bool) -> None:
    for path, data in fx["bad"].items():
        if present:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        else:
            path.unlink(missing_ok=True)


def _play(fx: dict[str, Any], other: Path, steps: list[str]) -> None:
    """``fail1``/``pass2``: grade version N in A. ``reg``: register it. ``B1``: grade into B."""
    last = Path()
    for hour, step in enumerate(steps):
        as_of = f"2026-12-0{hour + 1}T12:00:00Z"
        if step == "reg":
            register_parity_record(
                fx["decl_path"], result_path=last, parity_store=fx["store"], catalog_dir=fx["cat"]
            )
            continue
        number = int(step[-1])
        name = "" if number == 1 else f".v{number}"
        out = fx["repo"] / f"{fx['record_id']}{name}.parity.result.json"
        here = not step.startswith("B")
        _failing_run(fx, present=step.startswith("fail"))
        graded = grade_parity_record(
            fx["decl_path"],
            parity_store=fx["store"] if here else other,
            catalog_dir=fx["cat"],
            as_of=as_of,
            output_path=out,
            track_run=False,
        )
        if here:
            value = graded.result["clauses"][0]["axes"]["result"]["value"]
            assert value == ("FAILS" if step.startswith("fail") else "PASSES"), (step, value)
            build_parity_report(
                out,
                decl_path=fx["decl_path"],
                parity_store=fx["store"],
                catalog_dir=fx["cat"],
                output_path=out.with_name(out.name.replace(".result.", ".report.")),
                write=True,
            )
            last = out


# steps, claim valid, history calls the row out of date
CASES = {
    "overwritten, registered": (["fail1", "reg", "B1"], False, True),
    "overwritten twice, registered": (["fail1", "reg", "B1", "B1"], False, True),
    "separate files, registered": (["fail1", "reg", "B2"], False, True),
    "separate files, not registered": (["fail1", "B2"], False, True),
    # The row still shows the registered report, and says it is not the newest.
    "newer pass here afterwards": (["fail1", "reg", "B1", "pass2"], False, True),
    "newer pass here, registered": (["fail1", "reg", "B1", "pass2", "reg"], True, False),
    "registration superseded by a fail": (["pass1", "reg", "fail2", "reg", "B2"], False, True),
    "registration superseded by a pass": (["fail1", "reg", "pass2", "reg", "B1"], False, True),
    # The newest result is what counts, and nobody registered it here.
    "other store passes over a pass here": (["pass1", "reg", "B2"], False, True),
    "nothing elsewhere": (["pass1", "reg"], True, False),
    "failing here only": (["fail1", "reg"], False, False),
    # This store's own later grade of the same file replaces the registered result in history. A
    # claim waits until it is registered.
    "regraded in place here": (["fail1", "reg", "pass1"], False, False),
    "regraded in place, registered": (["fail1", "reg", "pass1", "reg"], True, False),
}


@pytest.mark.parametrize("case", list(CASES))
def test_claim_and_history(tmp_path, monkeypatch, case) -> None:
    steps, valid, stale = CASES[case]
    fx, other = _two_stores(tmp_path, monkeypatch)
    _play(fx, other, steps)

    vres = newest._validate(fx)
    (row,) = query_parity_history(record_id=fx["record_id"], parity_store=fx["store"])["records"]
    print("ROW", case, vres.ok, row["report_stale"], row.get("badge"), row.get("report_note"))

    assert (vres.ok, bool(row["report_stale"])) == (valid, stale), newest._messages(vres)
    # Never a valid claim beside a row that shows a failing result as this store's current one.
    assert not (vres.ok and "FAILS" in str(row.get("badge")) and not row["report_stale"])


def _register_elsewhere(fx: dict[str, Any]) -> Path:
    """Grade a fail into a directory nothing scans, and register it."""
    out = fx["repo"].parent / "elsewhere" / f"{fx['record_id']}.parity.result.json"
    out.parent.mkdir()
    _failing_run(fx, present=True)
    grade_parity_record(
        fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        as_of="2026-12-01T12:00:00Z",
        output_path=out,
        track_run=False,
    )
    register_parity_record(
        fx["decl_path"], result_path=out, parity_store=fx["store"], catalog_dir=fx["cat"]
    )
    return out


@pytest.mark.parametrize("missing_blob", [False, True])
def test_registered_fail_outside_the_scanned_folders(tmp_path, monkeypatch, missing_blob) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    out = _register_elsewhere(fx)
    if missing_blob:
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        (fx["store"] / sha[:2] / sha).unlink()
        out.unlink()
    _failing_run(fx, present=False)
    grade_parity_record(
        fx["decl_path"],
        parity_store=other,
        catalog_dir=fx["cat"],
        as_of="2026-12-03T12:00:00Z",
        track_run=False,
    )

    vres = newest._validate(fx)

    assert not vres.ok, newest._messages(vres)


# bathos 0.19.0 to 0.22.1 registered a result without storing its bytes.


def _registered_without_bytes(fx: dict[str, Any], steps: list[str], other: Path) -> None:
    """Play *steps*, then delete the blob of the last registered result."""
    _play(fx, other, steps)
    (reg,) = [e for e in read_entries(fx["store"]) if e.kind == KIND_REGISTRATION]
    sha = json.loads(reg.payload)["result_sha256"]
    (fx["store"] / sha[:2] / sha).unlink()


def _grade_here(
    fx: dict[str, Any], as_of: str, *, version: int = 1, fail: bool = False
) -> Path:
    name = "" if version == 1 else f".v{version}"
    out = fx["repo"] / f"{fx['record_id']}{name}.parity.result.json"
    _failing_run(fx, present=fail)
    grade_parity_record(
        fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        as_of=as_of,
        output_path=out,
        track_run=False,
    )
    build_parity_report(
        out,
        decl_path=fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        output_path=out.with_name(out.name.replace(".result.", ".report.")),
        write=True,
    )
    return out


def _row(fx: dict[str, Any]) -> dict[str, Any]:
    (row,) = query_parity_history(record_id=fx["record_id"], parity_store=fx["store"])["records"]
    return row


def _no_file_advice(text: str) -> None:
    assert "Restore or remove" not in text and "cannot be read" not in text, text


# as_of of the second grade: after the registered grade, or before it (ledger order decides)
@pytest.mark.parametrize(
    "version,as_of",
    [(1, "2026-12-07T12:00:00Z"), (2, "2026-12-07T12:00:00Z"), (1, "2026-12-01T00:00:00Z")],
)
def test_no_bytes_and_graded_again_here_is_valid(tmp_path, monkeypatch, version, as_of) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _registered_without_bytes(fx, ["pass1", "reg"], other)
    if version == 2:  # the registered file is gone before the new version is written
        _grade_here(fx, "2026-12-06T12:00:00Z")
    out = _grade_here(fx, as_of, version=version)
    refused = newest._validate(fx)
    assert "is not the registered result" in newest._messages(refused)
    row = _row(fx)
    register_parity_record(
        fx["decl_path"], result_path=out, parity_store=fx["store"], catalog_dir=fx["cat"]
    )

    vres = newest._validate(fx)

    assert vres.ok, newest._messages(vres)
    where = {"project_root": fx["repo"], "parity_store": fx["store"]}
    if version == 2:
        # As for any record: the row shows the registered v1 and says that v2 is newer.
        assert "(version 2" in str(row.get("report_note")), row.get("report_note")
        return
    assert not row["report_stale"], row.get("report_note")
    rows = pd.list_parity_record_rows(fx["record_id"], **where)["rows"]
    assert "LATEST" in {pd.row_state(r) for r in rows}, rows
    assert "OUT OF DATE" not in {pd.row_state(r) for r in rows}, rows
    shown = show_parity_report(record=fx["record_id"], decl_path=fx["decl_path"], **where)
    assert not shown.get("stale_note"), shown.get("stale_note")


@pytest.mark.parametrize("state", ["file gone", "overwritten by B", "gone, earlier v2"])
def test_no_bytes_and_nothing_graded_since_refuses(tmp_path, monkeypatch, state) -> None:
    """With an earlier v2, the other result here was graded before the registration."""
    fx, other = _two_stores(tmp_path, monkeypatch)
    steps = ["pass2", "pass1", "reg"] if "v2" in state else ["pass1", "reg"]
    _registered_without_bytes(fx, steps + (["B1"] if "B" in state else []), other)
    if "gone" in state:
        (fx["repo"] / f"{fx['record_id']}.parity.result.json").unlink()

    vres = newest._validate(fx)

    assert not vres.ok
    text = newest._messages(vres)
    _no_file_advice(text)
    if "B" not in state:  # otherwise the message names both stores first
        assert "bth parity regrade" in text and "bth parity register" in text, text

    # The printed step, by the command's own code path.
    _failing_run(fx, present=False)
    record_dispatch_actor(  # the fixture's judgements name it, and the regrade audit looks it up
        fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="specification-specialist"
    )
    done = regrade_parity_record(
        decl_path=str(fx["decl_path"]),
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        as_of="2026-12-07T12:00:00Z",
        track_run=False,
    )
    register_parity_record(
        fx["decl_path"],
        result_path=done.result_path,
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
    )

    after = newest._validate(fx)
    assert after.ok, newest._messages(after)
    assert not _row(fx)["report_stale"], _row(fx).get("report_note")


def test_no_bytes_history_names_the_step(tmp_path, monkeypatch) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _registered_without_bytes(fx, ["pass1", "reg", "B1"], other)

    note = str(_row(fx).get("report_note"))

    _no_file_advice(note)
    assert "bth parity regrade" in note and "bth parity register" in note, note
    assert not newest._validate(fx).ok


def test_damaged_registered_bytes_stay_unreadable(tmp_path, monkeypatch) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _play(fx, other, ["pass1", "reg"])
    (reg,) = [e for e in read_entries(fx["store"]) if e.kind == KIND_REGISTRATION]
    sha = json.loads(reg.payload)["result_sha256"]
    (fx["store"] / sha[:2] / sha).write_text("damaged", encoding="utf-8")
    _grade_here(fx, "2026-12-07T12:00:00Z")

    vres = newest._validate(fx)

    assert not vres.ok
    assert "cannot be read" in newest._messages(vres)


def test_history_note_says_how_to_clear_a_newer_result(tmp_path, monkeypatch) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _play(fx, other, ["fail1", "reg", "B1", "pass2"])

    note = str(_row(fx).get("report_note"))

    assert "shows the registered report" in note and "bth parity register" in note, note
    register_parity_record(
        fx["decl_path"],
        result_path=fx["repo"] / f"{fx['record_id']}.v2.parity.result.json",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
    )
    assert not _row(fx)["report_stale"], _row(fx).get("report_note")


def test_claim_registered_before_the_second_grade(tmp_path, monkeypatch) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _play(fx, other, ["fail1", "reg"])
    line = f'parity_record = "{fx["record_ref"]}"'
    db, cid, claim_path = wp51._create_claim_campaign(
        fx["repo"], fx["cat"], claim_text=wp51._make_claim_text(parity_line=line)
    )

    def check(db: Any) -> Any:
        return validate_claim(
            parse_claim(claim_path),
            db=db,
            workspace_root=fx["repo"],
            catalog_dir=fx["cat"],
            campaign_id=cid,
            parity_store=fx["store"],
        )

    try:
        # The campaign helper has already called register_claim on this claim.
        rows = db.execute("SELECT count(*) FROM campaigns WHERE id = ?", [cid]).fetchone()
        assert rows == (1,)
        assert not check(db).ok
    finally:
        db.close()

    _failing_run(fx, present=False)
    grade_parity_record(
        fx["decl_path"],
        parity_store=other,
        catalog_dir=fx["cat"],
        as_of="2026-12-03T12:00:00Z",
        track_run=False,
    )
    db = duckdb.connect(str(fx["cat"] / "bathos.db"))
    try:
        after = check(db)
        assert not after.ok, newest._messages(after)
        assert "graded in another store" in newest._messages(after)
    finally:
        db.close()


def test_history_note_for_a_damaged_file_does_not_say_register(tmp_path, monkeypatch) -> None:
    fx, other = _two_stores(tmp_path, monkeypatch)
    _play(fx, other, ["pass1", "pass2", "reg"])
    (fx["repo"] / f"{fx['record_id']}.parity.result.json").write_text("{", encoding="utf-8")

    note = str(_row(fx).get("report_note"))

    assert "Restore or remove" in note, note
    assert "shows the registered report" not in note, note
