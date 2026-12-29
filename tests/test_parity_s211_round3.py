"""Running a cell again: the order that is printed, and superseding parity-run runs."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from bathos import claim
from bathos.parity import history
from bathos.parity.grader import serialize_result
from bathos.parity.rerun_advice import rerun_note
from bathos.parity.superseded_note import superseded_line
from tests import test_parity_nc_controls as _nc
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_bundle_elsewhere import (
    REC,
    _bth,
    _grade,
    _ingest_new,
    _ingest_wrong,
    _make,
    _require_order,
    _result,
    _supersede,
)
from tests.test_parity_s211_small import _graded_with_control, _register

# -- the printed order -------------------------------------------------------------------------


def _shown(text: str, runs: list[str], superseded: list[str] | None = None) -> dict:
    cell = {"verdict": "fail", "evidence_run_ids": runs, "superseded_run_ids": superseded or []}
    return {
        "record_id": "r1",
        "cells": [cell],
        "what_this_run_can_and_cannot_establish": {"cannot_establish": [text]},
    }


def test_a_result_that_asks_for_a_new_run_gets_the_whole_order() -> None:
    lines = rerun_note(_shown("Run the cell again with parity-run.", ["run-a", "run-b"], ["run-b"]))
    text = "\n".join(lines)
    assert "run-a" in lines[0] and "run-b" not in lines[0], lines
    order = [text.index(c) for c in ("supersede", "parity regrade", "parity register")]
    assert order == sorted(order), text


@pytest.mark.parametrize(
    ("text", "runs"), [("nothing to do", ["run-a"]), ("and run the cell again.", [])]
)
def test_no_order_where_a_run_is_not_asked_or_nothing_is_replaced(
    text: str, runs: list[str]
) -> None:
    assert rerun_note(_shown(text, runs)) == []


def test_grade_and_both_report_forms_print_the_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    rec = _graded_with_control(tmp_path, "arrays")  # its call is not the recorded kind
    stores = ("--parity-store", str(rec.store), "--catalog-dir", str(rec.cat))
    graded = rec.cli("parity", "grade", str(rec.decl_path), *stores)
    result = rec.decl_path.with_name("d.parity.result.json")
    report = tmp_path / "report.json"
    built = rec.cli(
        "parity", "report", "build", str(result), "--decl-path", str(rec.decl_path), *stores,
        "--out", str(report),
    )  # fmt: skip
    assert graded.exit_code == 0 and built.exit_code == 0, graded.output + built.output
    md = rec.cli("parity", "report", "render", str(report))
    html = rec.cli("parity", "report", "render", str(report), "--format", "html")
    for text in (graded.output, md.output, html.output):
        assert "replaced in this order" in text and "parity supersede" in text, text[-3000:]


# -- superseding runs made by parity-run -------------------------------------------------------


def test_a_parity_run_run_is_superseded_by_a_later_one_and_stays_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    wrong, wrong_receipt, _ = _ingest_wrong(env, "out_f")
    _ingest_new(env, "seed", "out_s")
    again, again_receipt, _ = _ingest_new(env, "precision", "out_h")
    _require_order(env, again_receipt, wrong, after=True)

    _code, out = _grade(capsys, env, store, env["cat"])
    assert "FAILS" in out, out
    code, out = _supersede(capsys, env, "--from-run", wrong, "--to-run", again, "--reason", "fixed")
    assert code == 0 and "does not count" not in out, out

    _code, out = _grade(capsys, env, store, env["cat"])
    assert "PASSES" in out and "SUPERSESSION DOES NOT COUNT" not in out, out
    assert _result(env)["superseded_run_ids"] == [wrong]
    report = tmp_path / "report.json"
    args = ("--decl-path", env["decl"], "--parity-store", store, "--catalog-dir", env["cat"])
    code, out = _bth(
        capsys, "parity", "report", "build", tmp_path / "result.json", *args, "--out", report
    )
    assert code == 0, out
    code, text = _bth(capsys, "parity", "report", "render", report)
    assert code == 0 and "superseded runs (1)" in text and wrong in text, text[:3000]
    code, out = _supersede(capsys, env)
    assert code == 0 and "missing_catalog_run" not in out, out


def test_an_earlier_parity_run_run_does_not_replace_a_later_failing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    earlier, earlier_receipt, _ = _ingest_new(env, "precision", "out_g")
    _ingest_new(env, "seed", "out_s")
    wrong, wrong_receipt, _ = _ingest_wrong(env, "out_f")
    _require_order(env, wrong_receipt, earlier, after=True)

    code, out = _supersede(capsys, env, "--from-run", wrong, "--to-run", earlier, "--reason", "no")
    assert code == 0 and "does not count" in out and "regrade and register" in out, out
    _code, out = _grade(capsys, env, store, env["cat"])
    assert "FAILS" in out and "SUPERSESSION DOES NOT COUNT" in out, out
    assert not _result(env).get("superseded_run_ids")


# -- a store that cannot be written ------------------------------------------------------------


def test_register_on_a_read_only_store_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    rec = _graded_with_control(tmp_path, "arrays")
    paths = [rec.store, *rec.store.rglob("*")]
    modes = {p: p.stat().st_mode for p in paths}
    for p in paths:
        p.chmod(modes[p] & ~0o222)
    try:
        res = _register(rec)
    finally:
        for p, mode in modes.items():
            p.chmod(mode)
    assert res.exit_code != 0 and "Make that place writable" in res.output, res.output


# -- small findings ----------------------------------------------------------------------------


def test_a_registered_row_gets_one_advice_for_an_unordered_result(tmp_path: Path) -> None:
    for name, sha in (("a.json", "old"), ("b.json", "new")):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    graded_at = datetime(2026, 1, 1, tzinfo=UTC)
    results = [(1, tmp_path / "a.json"), (2, tmp_path / "b.json")]

    def note(registered: bool) -> str:
        cache: dict[Path, history.ResultSummary | None] = {
            path: ("r", "d", sha, "pass 1", graded_at)
            for (_v, path), sha in zip(results, ("old", "new"), strict=True)
        }
        later = (lambda _path: True) if registered else None
        return history.stale_result_note(
            "old", results, "r", "d", cache, graded_since_registration=later
        )

    assert "parity regrade" in note(False)
    assert "parity register" in note(True) and "parity regrade" not in note(True), note(True)


def test_the_same_store_named_two_ways_is_the_same_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    rec = _graded_with_control(tmp_path, "arrays")
    monkeypatch.setenv("BTH_PARITY_STORE", str(rec.store))
    graded = rec.cli("parity", "grade", str(rec.decl_path), "--catalog-dir", str(rec.cat))
    assert graded.exit_code == 0, graded.output
    res = rec.cli("parity", "register", str(rec.decl_path), "--catalog-dir", str(rec.cat))
    assert res.exit_code == 0 and "environment differs" not in res.output, res.output


def test_a_later_unorderable_registration_is_not_told_to_register_the_other(tmp_path: Path) -> None:
    for name in ("a.json", "b.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    graded_at = datetime(2026, 1, 1, tzinfo=UTC)
    results = [(1, tmp_path / "a.json"), (2, tmp_path / "b.json")]
    cache: dict[Path, history.ResultSummary | None] = {
        path: ("r", "d", sha, "pass 1", graded_at)
        for (_v, path), sha in zip(results, ("old", "new"), strict=True)
    }
    note = history.stale_result_note(
        "old", results, "r", "d", cache, graded_since_registration=lambda _path: False
    )
    assert "parity regrade" in note and "--result-path" not in note, note


def test_readiness_on_a_read_only_store_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    rec = _graded_with_control(tmp_path, "arrays")
    stores = ("--parity-store", str(rec.store), "--catalog-dir", str(rec.cat))
    paths = [rec.store, *rec.store.rglob("*")]
    modes = {p: p.stat().st_mode for p in paths}
    for p in paths:
        p.chmod(modes[p] & ~0o222)
    try:
        res = rec.cli("parity", "readiness", "nc-sealed-v1", "--decl-path", str(rec.decl_path), *stores)
    finally:
        for p, mode in modes.items():
            p.chmod(mode)
    assert "Errno 13" not in res.output, res.output
    assert "parity audit error" not in res.output or "Make that place writable" in res.output


def test_a_superseded_parity_run_run_is_still_listed_after_export_and_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    wrong, _, _ = _ingest_wrong(env, "out_f")
    _ingest_new(env, "seed", "out_s")
    again, again_receipt, _ = _ingest_new(env, "precision", "out_h")
    _require_order(env, again_receipt, wrong, after=True)
    code, out = _supersede(capsys, env, "--from-run", wrong, "--to-run", again, "--reason", "fixed")
    assert code == 0, out
    code, out = _grade(capsys, env, store, env["cat"])
    assert code == 0, out
    report, tar = tmp_path / "report.json", tmp_path / "rec.tar"
    args = ("--decl-path", env["decl"], "--parity-store", store, "--catalog-dir", env["cat"])
    result = tmp_path / "result.json"
    for command in (
        ("build", result, *args, "--out", report),
        ("export", report, "--result-path", result, *args, "--out", tar),
    ):
        head = ("parity", "report", *command) if command[0] == "build" else ("parity", *command)
        code, out = _bth(capsys, *head)
        assert code == 0, out
    other = tmp_path / "paper" / "store"
    code, out = _bth(
        capsys, "parity", "import", tar, "--parity-store", other, "--out-dir", tmp_path / "paper/out"
    )
    assert code == 0, out
    reports = sorted((tmp_path / "paper/out").rglob("*report*.json"))
    code, text = _bth(capsys, "parity", "report", "render", reports[0] if reports else report)
    assert code == 0 and "superseded runs (1)" in text and wrong in text, text[:3000]
    # The imported store holds no registered failing result and no catalog holds the reason.
    imported = json.loads(next((tmp_path / "paper/out").rglob("*report*.json")).read_bytes())
    line = superseded_line(imported, parity_store=other, catalog_dir=tmp_path / "no-catalog")
    assert line == f"Superseded runs (1), replaced by later runs: {wrong}.", line
    nowhere = tmp_path / "paper" / "no-catalog"
    nowhere.mkdir()
    code, out = _bth(
        capsys, "parity", "supersede", "--decl-path", tmp_path / "paper/out/decl.bth.toml",
        "--parity-store", other,
        "--catalog-dir", nowhere,
    )  # fmt: skip
    assert code == 0 and "superseded in a stored result" in out, out
    assert "holds no such supersession" in out and f"--from-run {wrong}" in out, out


# -- saying that runs were superseded ----------------------------------------------------------


def test_every_output_says_which_run_was_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    wrong, _, _ = _ingest_wrong(env, "out_f")
    _ingest_new(env, "seed", "out_s")
    stores = ("--parity-store", store, "--catalog-dir", env["cat"])

    def grade(out_path: Path, *extra: str) -> tuple[int, str]:
        return _bth(
            capsys, "parity", "grade", env["decl"], *stores, "--out", out_path, "--no-track", *extra
        )

    _code, out = grade(tmp_path / f"{REC}.v1.parity.result.json")
    assert "FAILS" in out and "Superseded runs" not in out, out
    again, again_receipt, _ = _ingest_new(env, "precision", "out_h")
    _require_order(env, again_receipt, wrong, after=True)
    code, out = _supersede(capsys, env, "--from-run", wrong, "--to-run", again, "--reason", "port fixed")
    assert code == 0, out

    said = f"Superseded runs (1), replaced by later runs: {wrong}."
    result = tmp_path / f"{REC}.v2.parity.result.json"
    code, out = grade(result)
    assert code == 0 and said in out and '"port fixed"' in out and "read fail on cell" in out, out
    assert "Superseded runs" not in result.read_text(encoding="utf-8")  # derived, never stored
    code, out = grade(result, "--verify")
    assert code == 0 and said in out and "VERIFIED" in out, out
    code, out = _bth(
        capsys, "parity", "register", env["decl"], "--result-path", result, *stores
    )
    assert code == 0 and said in out, out
    code, out = _bth(capsys, "parity", "history", *stores)
    assert code == 0 and said in out, out

    bundle = claim._resolve_parity_record_bundle(
        f"{REC}@{hashlib.sha256(env['decl'].read_bytes()).hexdigest()[:12]}",
        parity_store=store,
        workspace_root=tmp_path,
        catalog_dir=env["cat"],
    )
    assert any(said in line for line in claim._disclosures(bundle, env["cat"]))


def test_nothing_is_said_of_a_failure_that_no_stored_result_shows(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    shown = {"record_id": "r1", "cells": [{"superseded_run_ids": ["a", "b", "c", "d"]}]}
    line = superseded_line(shown, parity_store=store, catalog_dir=tmp_path / "no-catalog")
    assert line == "Superseded runs (4), replaced by later runs: a, b, c and 1 more."
    assert superseded_line({"record_id": "r1", "cells": []}, parity_store=store) == ""


# -- a supersession that the catalog in use does not hold --------------------------------------


def _drop_supersessions(catalog: Path) -> None:
    for path in list(catalog.rglob("*")):
        if path.is_file() and "supersession" in str(path.relative_to(catalog)):
            path.unlink()
    for db in catalog.glob("*.db"):
        con = duckdb.connect(str(db))
        for (table,) in con.execute("show tables").fetchall():
            if "supersession" in table:
                con.execute(f'delete from "{table}"')
        con.close()


def test_verify_register_and_listing_say_the_supersession_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    wrong, _, _ = _ingest_wrong(env, "out_f")
    _ingest_new(env, "seed", "out_s")
    again, again_receipt, _ = _ingest_new(env, "precision", "out_h")
    _require_order(env, again_receipt, wrong, after=True)
    pair = ("--from-run", wrong, "--to-run", again, "--reason", "fixed")
    code, out = _supersede(capsys, env, *pair)
    assert code == 0, out
    code, out = _grade(capsys, env, store, env["cat"])
    assert code == 0, out
    _drop_supersessions(env["cat"])

    stores = ("--parity-store", store, "--catalog-dir", env["cat"])
    result = tmp_path / "result.json"
    for command in (
        ("grade", env["decl"], "--verify", "--out", result),
        ("register", env["decl"], "--result-path", result),
    ):
        code, out = _bth(capsys, "parity", *command, *stores)
        said = " ".join(out.replace("│", " ").split())
        assert code != 0 and "supersession of that run is not in the catalog" in said, out
        assert wrong in said and "--catalog-dir" in said and "parity supersede" in said, out

    code, out = _supersede(capsys, env, *pair)
    assert code == 0, out
    code, out = _grade(capsys, env, store, env["cat"], "--verify")
    assert code == 0, out


def test_a_changed_evidence_field_is_refused_with_a_next_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    rec = _graded_with_control(tmp_path, "arrays")
    result = rec.decl_path.with_name("d.parity.result.json")
    stored = json.loads(result.read_text(encoding="utf-8"))
    stored["cells"][0]["env_evidence"][0]["reference_env"] = "somewhere_else"
    result.write_bytes(serialize_result(stored))
    res = rec.cli(
        "parity", "grade", str(rec.decl_path), "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat), "--verify",
    )  # fmt: skip
    said = " ".join(res.output.replace("│", " ").split())
    assert res.exit_code != 0 and "field reference_env was" in said, res.output
    assert "Grade it again with `bth parity grade" in said, res.output
