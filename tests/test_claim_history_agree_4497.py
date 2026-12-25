"""A claim and `parity history` take a store's own results from one list (debt 4497)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.history import query_parity_history
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.schema import Run
from tests import test_claim_newest_parity_result_4497 as newest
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
    "newer pass here afterwards": (["fail1", "reg", "B1", "pass2"], True, True),
    "newer pass here, registered": (["fail1", "reg", "B1", "pass2", "reg"], True, False),
    "registration superseded by a fail": (["pass1", "reg", "fail2", "reg", "B2"], False, True),
    "registration superseded by a pass": (["fail1", "reg", "pass2", "reg", "B1"], False, True),
    "other store passes over a pass here": (["pass1", "reg", "B2"], True, True),
    "nothing elsewhere": (["pass1", "reg"], True, False),
    "failing here only": (["fail1", "reg"], False, False),
    # This store's own later grade of the same file replaces the registered result.
    "regraded in place here": (["fail1", "reg", "pass1"], True, False),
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
