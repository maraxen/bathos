"""Findings of the second 0.24.1rc1 trial: printed text, database tables, control arrays."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bathos import __version__
from bathos.anchor import CatalogAnchorStore
from bathos.catalog import init_catalog
from tests import test_parity_nc_controls as _nc
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_s211_small import _graded_with_control, _per_input_control, _register


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _bth(*args: str):
    from bathos.cli_cyclopts import app

    return CyclopticRunner().invoke(app, list(args))


# -- bundle import into a catalog that is not in log mode --------------------------------------


def test_bundle_import_refusal_gives_the_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.errors import RunBundleLegacyCatalogError
    from bathos.run_bundle import import_run_bundle

    monkeypatch.delenv("BTH_LOG_MODE", raising=False)
    with pytest.raises(RunBundleLegacyCatalogError) as exc:
        import_run_bundle(tmp_path / "b.tar", catalog_dir=tmp_path / "cat")
    text = str(exc.value)
    assert "bth migrate --to-log" in text and "--accept-residual" in text, text
    assert "--no-scheduler" in text and f"BTH_CATALOG_DIR={tmp_path / 'cat'}" in text, text
    assert not (tmp_path / "cat").exists()


# -- O7: history after a regrade ---------------------------------------------------------------


def _result(path: Path, minutes: float) -> str:
    import hashlib

    body = {
        "record_id": "r",
        "grader_version": "0.23.0",  # older than every key that this fragment lacks
        "record_sha256": "d",
        "cells": [{"verdict": "pass"}],
        "grade_inputs": {"as_of": (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minutes)).isoformat()},
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _note(tmp_path: Path, old: float, new: float) -> str:
    from bathos.parity.history import stale_result_note

    a, b = tmp_path / "r.parity.result.json", tmp_path / "r.v2.parity.result.json"
    sha = _result(a, old)
    _result(b, new)
    return stale_result_note(sha, [(1, a), (2, b)], "r", "d", {})


def test_a_clearly_newer_result_is_not_answered_with_regrade(tmp_path: Path) -> None:
    note = _note(tmp_path, 0, 5)
    assert note.startswith("OUT OF DATE") and "regrade" not in note, note
    assert "bth parity report build" in note and "bth parity register" in note, note
    assert "r.v2.parity.result.json --decl-path" in note, note


@pytest.mark.parametrize(("old", "new"), [(0, 0.5), (5, 0)])
def test_an_unclear_order_still_asks_for_a_regrade(tmp_path: Path, old: float, new: float) -> None:
    assert "bth parity regrade" in _note(tmp_path, old, new)


# -- O8: why the commit is undetermined --------------------------------------------------------


def test_the_note_on_an_undetermined_commit_names_the_reason() -> None:
    from bathos.parity.headline import undetermined_commit_note

    assert "black_box" in undetermined_commit_note("black_box")
    assert "git state" in undetermined_commit_note("instrumented")


def _runs_without_git_state(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _nc.Run
    monkeypatch.setattr(_nc, "Run", lambda **kw: real(**{**kw, "git_hash": ""}))


# -- O5: the report says why a cell did not pass -----------------------------------------------


@pytest.mark.parametrize("fmt", ["md", "html"])
def test_report_prints_the_flags_of_a_cell_that_did_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    _runs_without_git_state(monkeypatch)
    rec = _nc.Rec(tmp_path, sealed=True)  # no control, so the cell is inconclusive
    result, graded = rec.grade()
    flag = result["cells"][0]["flags"][0]
    res_path = rec.decl_path.with_name(
        rec.decl_path.name.removesuffix(".bth.toml") + ".result.json"
    )
    built = rec.cli(
        "parity", "report", "build", str(res_path), "--decl-path", str(rec.decl_path),
        "--out", str(tmp_path / "x.parity.report.json"), "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat),
    )  # fmt: skip
    assert built.exit_code == 0, built.output
    from bathos.parity.report import render_report_html, render_report_markdown

    report = json.loads((tmp_path / "x.parity.report.json").read_text(encoding="utf-8"))
    render = render_report_markdown if fmt == "md" else render_report_html
    text = render(report)
    spot = text[text.index("Cell Spotlight") :][:900]
    assert flag in spot, spot
    assert "commit is undetermined because" in text
    assert "**Reasons:**" not in text


# -- O9: wording -------------------------------------------------------------------------------


def test_a_call_without_an_input_hash_reads_as_a_sentence() -> None:
    from bathos.parity.report import _raised_lines

    detail = "the port raised RuntimeError on input an unrecorded input; x"
    line = _raised_lines({"raised_calls": [{"cell_id": "c" * 16, "detail": detail}]})[0]
    assert "on an input that was not recorded" in line, line


# -- O1: the version on register, export and where-registered ----------------------------------


def test_where_registered_says_it_cannot_name_a_version_it_does_not_hold() -> None:
    from bathos.parity.register import _graded_by

    assert "does not hold the result" in _graded_by(None, "a" * 64)


def test_register_export_and_where_registered_name_the_version(tmp_path: Path) -> None:
    rec = _graded_with_control(tmp_path, "arrays")
    want = f"graded by bathos {__version__}"
    reg = _register(rec)
    assert reg.exit_code == 0 and want in reg.output, reg.output
    res_path = rec.decl_path.with_name(
        rec.decl_path.name.removesuffix(".bth.toml") + ".result.json"
    )
    stores = ["--parity-store", str(rec.store), "--catalog-dir", str(rec.cat)]
    for target in (str(res_path), str(rec.decl_path)):
        where = rec.cli("parity", "where-registered", target, *stores)
        assert where.exit_code == 0 and want in where.output, where.output
    report = tmp_path / "x.parity.report.json"
    built = rec.cli(
        "parity", "report", "build", str(res_path), "--decl-path", str(rec.decl_path),
        "--out", str(report), *stores,
    )  # fmt: skip
    assert built.exit_code == 0, built.output
    out = rec.cli(
        "parity", "export", str(report), "--out", str(tmp_path / "x.tar"),
        "--decl-path", str(rec.decl_path), "--result-path", str(res_path), *stores,
    )  # fmt: skip
    assert out.exit_code == 0 and want in out.output, out.output


# -- lint and sprint-audit on a database that parity created -----------------------------------


@pytest.mark.parametrize("command", ["lint", "sprint-audit"])
def test_command_on_a_database_without_its_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    home = tmp_path / "own-home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(proj)
    made = _bth("init", "--slug", "demo")
    assert made.exit_code == 0, made.output
    (cat / "bathos.db").unlink(missing_ok=True)
    CatalogAnchorStore(cat)._connect().close()
    monkeypatch.setattr(
        "bathos.config.list_registered_projects",
        lambda: [{"slug": "demo", "catalog_dir": str(cat), "root": str(proj)}],
    )
    res = _bth(command)
    assert "does not exist" not in res.output, res.output
    assert res.exit_code == 0, res.output


# -- a per-input control recorded over an array control ----------------------------------------


def test_per_input_control_leaves_no_arrays_of_the_control_before_it(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=True)
    _nc._run_row(rec.cat, "run-arrays", rec.decl_path)
    rec.control(run_id="run-arrays")
    d = rec.store / "negative_controls" / rec.record_id
    active = d / "score-main.arrays.npz"
    snapshot = d / "score-main.run-arrays.arrays.npz"
    before = active.read_bytes()
    _per_input_control(rec)
    assert not active.exists()
    assert snapshot.read_bytes() == before


def test_grade_says_why_the_commit_is_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _runs_without_git_state(monkeypatch)
    rec = _nc.Rec(tmp_path, sealed=True)
    result, res = rec.grade()
    status = result["grade_inputs"]["implementation_revision"]["status"]
    assert status == "undetermined", status
    assert "commit is undetermined because" in res.output, res.output
