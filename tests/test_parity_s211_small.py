"""Findings of the 0.24.1rc1 trial: per-input control audit, campaign after parity, printed text."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from bathos.anchor import CatalogAnchorStore
from bathos.catalog import init_catalog, write_run
from bathos.schema import Run
from tests import test_parity_nc_controls as _nc
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[_nc.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


# -- B7: `parity audit` and the evidence of a control -----------------------------------------


def _per_input_control(rec: _nc.Rec) -> None:
    pi = rec.tmp / "per_input.json"
    pi.write_text(json.dumps({"a": {"agreed": False}}), encoding="utf-8")
    calls = matching_both_sides({"scores": rec.zeros}, {"scores": rec.truth})
    res = rec.cli(
        "parity", "nc", "record", rec.record_id, "--use-id", "score-main", "--run-id", "run-good",
        "--actor", json.dumps(_nc.OTHER), "--per-input", str(pi),
        "--compared-calls", json.dumps(calls), "--parity-store", str(rec.store),
    )  # fmt: skip
    assert res.exit_code == 0, res.output


def _nc_breaks(rec: _nc.Rec) -> list[str]:
    res = rec.cli(
        "parity", "audit", rec.record_id, "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat), "--decl-path", str(rec.decl_path), "--json",
    )  # fmt: skip
    payload = json.JSONDecoder().raw_decode(res.output, res.output.index("{"))[0]
    return [b["message"] for b in payload["breaks"] if b["code"] == "NC_EVIDENCE_UNVERIFIED"]


def _control_files(rec: _nc.Rec, suffix: str) -> tuple[Path, Path]:
    d = rec.store / "negative_controls" / rec.record_id
    active = d / f"score-main{suffix}"
    snapshot = d / f"score-main.run-good{suffix}"
    return active, snapshot


def _graded_with_control(tmp_path: Path, route: str) -> _nc.Rec:
    rec = _nc.Rec(tmp_path, sealed=True)
    if route == "per_input":
        _per_input_control(rec)
    else:
        rec.control()
    rec.grade()
    return rec


@pytest.mark.parametrize("route", ["arrays", "per_input"])
def test_audit_accepts_an_honest_control(tmp_path: Path, route: str) -> None:
    assert _nc_breaks(_graded_with_control(tmp_path, route)) == []


@pytest.mark.parametrize("route", ["arrays", "per_input"])
@pytest.mark.parametrize("which", [0, 1], ids=["active", "snapshot"])
def test_audit_finds_an_edited_control(tmp_path: Path, route: str, which: int) -> None:
    rec = _graded_with_control(tmp_path, route)
    path = _control_files(rec, ".json")[which]
    obj = json.loads(path.read_text(encoding="utf-8"))
    obj["n_crashed"] = 3
    path.chmod(0o644)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert _nc_breaks(rec)


@pytest.mark.parametrize("which", [0, 1], ids=["active", "snapshot"])
def test_audit_finds_edited_control_arrays(tmp_path: Path, which: int) -> None:
    from bathos.parity.npy_stdlib import encode_npz

    rec = _graded_with_control(tmp_path, "arrays")
    path = _control_files(rec, ".arrays.npz")[which]
    path.chmod(0o644)
    path.write_bytes(encode_npz({"ours__scores": rec.truth, "ref__scores": rec.truth}))
    assert _nc_breaks(rec)


@pytest.mark.parametrize("which", [0, 1], ids=["active", "snapshot"])
def test_audit_finds_missing_control_arrays(tmp_path: Path, which: int) -> None:
    rec = _graded_with_control(tmp_path, "arrays")
    _control_files(rec, ".arrays.npz")[which].unlink()
    assert _nc_breaks(rec)


@pytest.mark.parametrize("route", ["arrays", "per_input"])
def test_audit_finds_a_deleted_control(tmp_path: Path, route: str) -> None:
    rec = _graded_with_control(tmp_path, route)
    for path in _control_files(rec, ".json"):
        path.unlink()
    assert _nc_breaks(rec)


@pytest.mark.parametrize("route", ["arrays", "per_input"])
@pytest.mark.parametrize("which", [0, 1], ids=["active", "snapshot"])
def test_audit_finds_one_deleted_copy(tmp_path: Path, route: str, which: int) -> None:
    rec = _graded_with_control(tmp_path, route)
    _control_files(rec, ".json")[which].unlink()
    assert _nc_breaks(rec)


@pytest.mark.parametrize("route", ["arrays", "per_input"])
def test_audit_accepts_a_control_recorded_again(tmp_path: Path, route: str) -> None:
    rec = _graded_with_control(tmp_path, route)
    _nc._run_row(rec.cat, "run-second", rec.decl_path)
    rec.control(run_id="run-second")
    rec.grade()
    assert _nc_breaks(rec) == []


def test_audit_finds_a_control_with_no_evidence_at_all(tmp_path: Path) -> None:
    rec = _graded_with_control(tmp_path, "per_input")
    for path in _control_files(rec, ".json"):
        obj = json.loads(path.read_text(encoding="utf-8"))
        obj["per_input"] = None
        path.chmod(0o644)
        path.write_text(json.dumps(obj), encoding="utf-8")
    assert _nc_breaks(rec)


# -- B9: a warm database that holds only what parity wrote ------------------------------------


def _anchors_only(cat: Path) -> None:
    (cat / "bathos.db").unlink(missing_ok=True)
    CatalogAnchorStore(cat)._connect().close()


def _cool_run(cat: Path, run_id: str) -> None:
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="true",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
        ),
        cat,
    )


def _bth(*args: str) -> Any:
    from bathos.cli_cyclopts import app

    return CyclopticRunner().invoke(app, list(args))


def test_campaign_commands_on_a_database_without_their_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(tmp_path)
    _cool_run(cat, "run-cool-1")
    _anchors_only(cat)

    res = _bth("campaign", "create", "x", "--project-slug", "demo")
    assert res.exit_code == 0, res.output
    listed = _bth("campaign", "ls", "--project-slug", "demo")
    assert listed.exit_code == 0 and "x" in listed.output, listed.output
    runs = _bth("ls", "--project", "demo")
    assert "run-cool-1" in runs.output, runs.output


@pytest.mark.parametrize("command", ["add", "show", "review", "conclude"])
def test_campaign_from_before_the_tables_were_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(tmp_path)
    res = _bth("campaign", "create", "x", "--project-slug", "demo")
    assert res.exit_code == 0, res.output
    cid = next(p.stem for p in (cat / "campaigns").glob("*.json"))
    _cool_run(cat, "run-cool-1")
    _anchors_only(cat)

    args = {
        "add": ["campaign", "add", "run-cool-1", "--campaign-id", cid],
        "show": ["campaign", "show", cid],
        "review": ["campaign", "review", cid],
        "conclude": [
            "campaign", "conclude", cid, "--conclusion", "c", "--outcome-label", "inconclusive",
        ],
    }[command]  # fmt: skip
    res = _bth(*args)
    assert "does not exist" not in res.output and "CatalogException" not in res.output, res.output
    if command != "review":  # a campaign with no runs has nothing to review
        assert "not found" not in res.output.lower(), res.output


def test_register_then_campaign_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _graded_with_control(tmp_path, "arrays")
    (rec.cat / "bathos.db").unlink(missing_ok=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(rec.cat))
    reg = _register(rec)
    assert reg.exit_code == 0, reg.output
    res = rec.cli("campaign", "create", "x", "--project-slug", "demo")
    assert res.exit_code == 0, res.output
    where = rec.cli(
        "parity", "where-registered", str(rec.decl_path), "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat),
    )  # fmt: skip
    assert where.exit_code == 0 and rec.record_id in where.output, where.output


@pytest.mark.parametrize("command", ["scaffold", "validate"])
def test_claim_commands_on_a_database_without_their_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    cat = tmp_path / "catalog"
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.chdir(tmp_path)
    res = _bth("campaign", "create", "x", "--project-slug", "demo")
    assert res.exit_code == 0, res.output
    cid = next(p.stem for p in (cat / "campaigns").glob("*.json"))
    _anchors_only(cat)

    scaffolded = _bth("claim", "scaffold", cid)
    if command == "validate":
        claim = next((tmp_path / ".bth" / "claims").glob("*.toml"))
        _anchors_only(cat)
        scaffolded = _bth("claim", "validate", str(claim))
    assert "does not exist" not in scaffolded.output, scaffolded.output
    assert "not found" not in scaffolded.output.lower(), scaffolded.output


# -- register says what it registered ---------------------------------------------------------


def _register(rec: _nc.Rec, *extra: str) -> Any:
    return rec.cli(
        "parity", "register", str(rec.decl_path), "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat), *extra,
    )  # fmt: skip


NO_SUPPORT = "gives no claim support"


def test_register_of_a_full_pass_shows_its_headline(tmp_path: Path) -> None:
    rec = _graded_with_control(tmp_path, "arrays")
    res = _register(rec)
    assert res.exit_code == 0, res.output
    assert "PASSES" in res.output and NO_SUPPORT not in res.output, res.output


def test_register_of_a_result_that_did_not_pass_says_so(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=True)  # no control: INCONCLUSIVE
    rec.grade()
    res = _register(rec)
    assert res.exit_code == 0, res.output
    assert "INCONCLUSIVE" in res.output and NO_SUPPORT in res.output, res.output
    payload = json.loads(_register(rec, "--json").output)
    assert payload["headline"] == "INCONCLUSIVE" and NO_SUPPORT in payload["claim_note"]


def test_register_mcp_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.mcp import parity_register_tool

    rec = _nc.Rec(tmp_path, sealed=True)
    rec.grade()
    monkeypatch.setenv("BTH_CATALOG_DIR", str(rec.cat))
    out = parity_register_tool(
        declaration_path=str(rec.decl_path),
        parity_store=str(rec.store),
        catalog_dir=str(rec.cat),
        project_root=str(rec.repo),
    )
    assert out["headline"] == "INCONCLUSIVE" and NO_SUPPORT in out["claim_note"], out


# -- grade, supersede and verify explain themselves -------------------------------------------


def _second_run(rec: _nc.Rec, run_id: str = "run-second", value: float = 0.0) -> None:
    import tomllib

    from bathos.parity.evidence import write_cell_evidence

    _nc._run_row(rec.cat, run_id, rec.decl_path)
    decl = tomllib.loads(rec.decl_path.read_text(encoding="utf-8"))
    ours = {"scores": rec.truth + value}
    import hashlib

    from bathos.parity.npy_stdlib import encode_npz

    sha = hashlib.sha256(encode_npz({"scores": rec.truth})).hexdigest()
    write_cell_evidence(
        store=rec.store,
        record_id=rec.record_id,
        cell_id=_nc._grader._cell_id_from_decl(decl),
        run_id=run_id,
        ours_arrays=ours,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides(ours, None),
        reference_dump_sha256=sha,
    )


def test_grade_prints_why_each_cell_did_not_pass(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=True)
    result, res = rec.grade()
    cell = result["cells"][0]
    assert cell["verdict"] != "pass"
    line = next(x for x in res.output.splitlines() if x.startswith("NOT PASSED"))
    assert cell["cell_id"][:12] in line and cell["verdict"] in line, line
    for flag in cell["flags"]:
        assert flag in line


@pytest.mark.parametrize("flag", ["tier_shortfall", "own_path_not_shown"])
def test_cell_lines_explain_the_flags_without_a_reason_of_their_own(flag: str) -> None:
    from bathos.cli_cyclopts import _cells_not_passed_lines

    lines = _cells_not_passed_lines(
        {"cells": [{"cell_id": "c" * 64, "verdict": "fail", "flags": [flag]}]}
    )
    assert len(lines) == 1 and flag in lines[0] and len(lines[0]) > 60, lines


def test_verify_names_the_run_added_since_the_grade(tmp_path: Path) -> None:
    rec = _graded_with_control(tmp_path, "arrays")
    _second_run(rec)
    _, res = rec.grade("--verify")
    assert res.exit_code != 0
    assert "run-second" in res.output and "added" in res.output, res.output
    assert "grade" in res.output.lower() and "was None" not in res.output, res.output


def test_supersede_with_an_older_run_is_warned_about(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=True)
    rec.control()
    _second_run(rec, value=1.0)  # the newer run fails
    args = [
        "parity", "supersede", rec.record_id, "--decl-path", str(rec.decl_path),
        "--parity-store", str(rec.store), "--catalog-dir", str(rec.cat),
    ]  # fmt: skip
    res = rec.cli(
        *args, "--from-run", "run-second", "--to-run", "run-good", "--reason", "prefer old"
    )
    assert res.exit_code == 0, res.output
    assert "does not count" in res.output, res.output
    listed = rec.cli(*args)
    row = next(x for x in listed.output.splitlines() if x.strip().startswith("- run-second:"))
    assert "pooling=superseded" not in row, listed.output
    result, graded = rec.grade()
    assert result["cells"][0]["verdict"] == "fail"
    assert "DOES NOT COUNT" in graded.output and "run-second" in graded.output, graded.output
