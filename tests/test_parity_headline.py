"""A record never reads as a bare PASSES while something required is missing.

The stored clause value stays as graded; every place that shows it adds what is missing.
"""

from __future__ import annotations

import hashlib
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.catalog import write_run
from bathos.claim import _evaluate_parity_record_for_claim, _resolve_parity_record_bundle
from bathos.cli_cyclopts import app
from bathos.parity.axes import compute_axes_and_clauses, extract_chained_base_axes
from bathos.parity.badge import display_badge, format_reference_qualifier
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.headline import headline_qualifier, is_partial, record_headline
from bathos.parity.history import query_parity_history
from bathos.parity.readiness import evaluate_readiness
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
    show_parity_report,
    verify_parity_report,
)
from bathos.parity.schema import validate_declaration
from tests import test_parity_raised_calls as _calls
from tests import test_parity_wp44 as _wp44
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
)
from tests._parity_judgements import install_declare_seed


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_nc_controls"])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_raised_calls"])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _two_cell_record(
    tmp_path: Path,
    *,
    run_cells: tuple[int, ...] = (0,),
    silent_run: bool = False,
    instrumentation: str = "instrumented",
    not_exposed: bool = False,
) -> dict[str, Any]:
    """Two required cells; only those in *run_cells* have a run and evidence."""
    ws = _wp44._setup_two_cell_workspace(
        tmp_path, record_id="headline-v1", instrumentation=instrumentation
    )
    if not_exposed:  # the second cell, the file's last [[cell_plan]]
        raw = ws["decl_path"].read_text(encoding="utf-8") + "not_exposed = true\n"
        ws["decl_path"].write_text(raw, encoding="utf-8")
        ws["decl"] = tomllib.loads(raw)
    decl_path, store, cat = ws["decl_path"], ws["store"], ws["cat"]
    _wp44._record_deviation_judgements(store, _wp44._JDG_AUTH_SET, _wp44._JDG_RESOLVE_POL)
    cids = [_wp44._cell_id(ws["decl"], 0), _wp44._cell_id(ws["decl"], 1)]
    declare_parity_record(decl_path, parity_store=store)
    run_at = LEDGER_CLOCK + timedelta(minutes=5)
    env_sha = complete_reference_env_blob(store)
    for i in run_cells:
        run_id = f"r-cell-{i}"
        write_run(
            _wp44._make_run(decl_path, run_id, timestamp=run_at, env_blob_sha256=env_sha), cat
        )
        arrays = {"labels": np.arange(8, dtype=np.float32) + i}
        input_sha = str(i + 1) * 64
        calls = keyed_both_sides(store, run_id, ours_arrays=arrays, ref_arrays=arrays)
        calls = [{**c, "input_sha256": input_sha} for c in calls]
        write_cell_evidence(
            store=store,
            record_id="headline-v1",
            cell_id=cids[i],
            run_id=run_id,
            ours_arrays=arrays,
            reference_arrays=arrays,
            input_sha256={"ours": [input_sha], "reference": [input_sha]},
            compared_calls=calls,
            witnesses={
                "reference_checkout": {"commit": _wp44._REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )
    if silent_run:
        # A harness that caught an exception: its run finished, and it wrote no result for the cell.
        write_run(_wp44._make_run(decl_path, "r-silent", timestamp=run_at), cat)
    seed_passing_nc(store, cat, "headline-v1", "score-main", nc_run_id="nc-headline")
    # An hour ahead: this machine's wall clock jumps, and a registry record "after as_of" is refused.
    as_of = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False, as_of=as_of
    )
    return {**ws, "graded": graded, "cids": cids}



HEAD = "PASSES (PARTIAL: 1 not run)"


def _value(record: dict[str, Any]) -> str:
    return record["clauses"][0]["axes"]["result"]["value"]


def _build(ws: dict[str, Any], **kwargs: Any) -> tuple[Path, dict[str, Any]]:
    return build_parity_report(
        ws["graded"].result_path, parity_store=ws["store"], catalog_dir=ws["cat"], **kwargs
    )


def _verify(path: Path, ws: dict[str, Any]) -> None:
    info = verify_parity_report(path, parity_store=ws["store"], catalog_dir=ws["cat"])
    assert info["verified"] and info["result_verified"], info


def _shown_texts(report: dict[str, Any], path: Path, ws: dict[str, Any]) -> list[str]:
    shown = show_parity_report(path, parity_store=ws["store"], catalog_dir=ws["cat"], layer="all",
        project_root=ws["repo"].parent)
    return [
        *display_badge(report),
        render_report_markdown(report),
        render_report_html(report),
        shown["l0"]["overall_verdict"],
        shown["hashes"]["t0"],
        shown["hashes"]["t1"],
        shown["markdown"],
    ]


def _assert_no_bare_pass(text: str, head: str) -> None:
    assert head in text, text
    assert "PASSES WITHIN-TOLERANCE" not in text, text


@pytest.mark.parametrize("silent_run", [False, True], ids=["never-run", "harness-wrote-nothing"])
def test_a_required_cell_that_never_ran_is_named_everywhere(
    tmp_path: Path, silent_run: bool
) -> None:
    ws = _two_cell_record(tmp_path, silent_run=silent_run)
    result = ws["graded"].result
    assert [c["verdict"] for c in result["cells"]].count("not_run") == 1
    assert _value(result) == "PASSES", "the stored value is unchanged"
    assert record_headline(result) == HEAD
    path, report = _build(ws)
    assert report["headline"] == HEAD
    jsonschema.validate(instance=result, schema=load_schema("parity_result.v1.json"))
    jsonschema.validate(instance=report, schema=load_schema("parity_report.v1.json"))
    for text in (report["badge"]["t0"], report["badge"]["t1"]):
        _assert_no_bare_pass(text, HEAD)
    for text in _shown_texts(report, path, ws):
        _assert_no_bare_pass(text, HEAD)
    _verify(path, ws)


def test_a_report_made_before_the_rule_verifies_and_shows_the_new_headline(
    tmp_path: Path,
) -> None:
    ws = _two_cell_record(tmp_path)
    path, report = _build(ws, pinned_headline=False)
    assert "headline" not in report
    assert "PASSES WITHIN-TOLERANCE 1/2" in report["badge"]["t0"], "the old bytes"
    stored = path.read_bytes()
    _verify(path, ws)
    # History reads the results and reports kept in the store.
    for kind, source in (("results", ws["graded"].result_path), ("reports", path)):
        (ws["store"] / kind).mkdir(exist_ok=True)
        (ws["store"] / kind / source.name).write_bytes(source.read_bytes())
    for text in _shown_texts(report, path, ws):
        # The verified stored badge is never printed back as it is.
        _assert_no_bare_pass(text, HEAD)
    records = query_parity_history(parity_store=ws["store"], start_dir=ws["repo"])["records"]
    assert [r["headline"] for r in records] == [HEAD]
    assert HEAD in records[0]["badge"]["t0"]
    assert path.read_bytes() == stored


def test_a_full_pass_keeps_its_bytes_and_its_bare_word(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path, run_cells=(0, 1))
    assert record_headline(ws["graded"].result) == "PASSES"
    path, report = _build(ws)
    assert "headline" not in report
    assert display_badge(report) == (report["badge"]["t0"], report["badge"]["t1"])
    assert "PARTIAL" not in render_report_markdown(report)
    _verify(path, ws)


def test_a_claim_and_readiness_need_every_required_cell(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path)
    _build(ws)
    readiness = evaluate_readiness(
        ws["graded"].result_path,
        bar="preprint",
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
    )
    assert HEAD in str(readiness), readiness


def test_the_grade_command_prints_the_headline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _two_cell_record(tmp_path)
    for flags in ([], ["--json"]):
        try:
            app(
                [
                    "parity",
                    "grade",
                    str(ws["decl_path"]),
                    "--parity-store",
                    str(ws["store"]),
                    "--catalog-dir",
                    str(ws["cat"]),
                    "--no-track",
                    "--as-of",
                    (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    *flags,
                ]
            )
        except SystemExit as done:
            assert done.code == 0, capsys.readouterr()
        assert HEAD in capsys.readouterr().out


@pytest.mark.parametrize("refused", [1, 2])
def test_refusals_a_passing_per_input_use_tolerated_are_named(
    tmp_path: Path, refused: int
) -> None:
    result = _calls._per_input_grade(tmp_path, refused=refused)
    noun = "input" if refused == 1 else "inputs"
    assert _value(result) == "PASSES"
    assert record_headline(result) == f"PASSES ({refused} {noun} refused by the port)"
    assert len(result["cells"][0]["port_refused_inputs"]) == refused
    jsonschema.validate(instance=result, schema=load_schema("parity_result.v1.json"))
    # A cell of 0.24.0 does not say which side refused.
    result["grader_version"] = "0.24.0"
    del result["headline_counts"]
    for cell in result["cells"]:
        del cell["port_refused_inputs"]
    assert record_headline(result) == f"PASSES ({refused} {noun} refused by one side)"


def _record(value: str, *, not_run: int = 0, not_covered: int = 0, **extra: Any) -> dict[str, Any]:
    axes = {
        "result": {"value": value},
        "coverage": {"not_run": not_run, "not_covered": not_covered},
    }
    # A grader older than every key that these fragments lack.
    return {"grader_version": "0.23.0", "clauses": [{"axes": axes}], **extra}


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (
            _record("PASSES EXCEPT DECLARED DEVIATIONS (2)", not_run=1),
            "PASSES EXCEPT DECLARED DEVIATIONS (2) (PARTIAL: 1 not run)",
        ),
        (_record("VALID", not_run=3), "VALID (PARTIAL: 3 not run)"),
        (_record("PASSES", not_covered=2), "PASSES"),
        (_record("PASSES", cells=[{"verdict": "waived"}]), "PASSES"),
        (_record("FAILS", not_run=1), "FAILS"),
        (_record("INCONCLUSIVE", not_run=1), "INCONCLUSIVE"),
        (
            _record("PASSES", not_run=2, grade_inputs={"chained_base": {"not_run": 1}}),
            "PASSES (PARTIAL: 2 not run, 1 not run in base)",
        ),
        (
            _record("PASSES", grade_inputs={"chained_base": {"coverage": "partial"}}),
            "PASSES (base coverage unknown: regrade)",
        ),
        (
            _record("PASSES", grade_inputs={"chained_base": {"coverage": "partial", "not_run": 0}}),
            "PASSES",
        ),
    ],
)
def test_record_headline(record: dict[str, Any], expected: str) -> None:
    assert record_headline(record) == expected


def test_a_clause_that_never_ran_marks_the_other_clauses_too() -> None:
    record = {
        "clauses": [
            *_record("NO RESULT", not_run=1)["clauses"],
            *_record("PASSES")["clauses"],
        ]
    }
    assert headline_qualifier(record) == " (PARTIAL: 1 not run)"


def test_a_claim_binding_is_flagged_as_partial(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path)
    decl_sha = hashlib.sha256(ws["decl_path"].read_bytes()).hexdigest()
    (ws["store"] / "results").mkdir(exist_ok=True)
    (ws["store"] / "results" / ws["graded"].result_path.name).write_bytes(
        ws["graded"].result_path.read_bytes()
    )
    bundle = _resolve_parity_record_bundle(
        f"headline-v1@{decl_sha[:12]}",
        parity_store=ws["store"],
        workspace_root=ws["repo"],
        catalog_dir=ws["cat"],
    )
    outcome = _evaluate_parity_record_for_claim(bundle, catalog_dir=ws["cat"])
    assert any(HEAD in reason for reason in outcome["flag_reasons"]), outcome
    assert outcome["clause_results"] == [HEAD], outcome


@pytest.mark.parametrize("strictness", ["inconclusive_blocks", "inconclusive_allowed"])
def test_an_inconclusive_cell_never_reads_as_a_pass(strictness: str) -> None:
    """``inconclusive_blocks`` is what grading does; the other value changes nothing, and warns."""
    declaration = {"parity": {"strictness": strictness, "badge_min_tier": "toy"}}
    cells = [
        {"cell_id": str(i), "declared_kind": "bitwise", "data_tier": "toy", "verdict": verdict}
        for i, verdict in enumerate(["pass", "inconclusive"])
    ]
    clauses, _gates, _counts = compute_axes_and_clauses(
        declaration=declaration, cells=cells, knobs_uncovered=0
    )
    assert record_headline({"clauses": clauses}) == "INCONCLUSIVE"


def test_declaring_inconclusive_allowed_warns() -> None:
    raw = _wp44._base_upstream_decl("strict-v1").replace(
        'strictness = "inconclusive_blocks"', 'strictness = "inconclusive_allowed"'
    )
    assert "inconclusive_allowed" in raw
    with pytest.warns(UserWarning, match="has no effect"):
        validate_declaration(tomllib.loads(raw))


def test_a_chained_record_says_what_its_base_never_ran(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path)
    base = extract_chained_base_axes(ws["graded"].result)
    assert base["not_run"] == 1
    child = _record("PASSES", grade_inputs={"chained_base": base})
    assert record_headline(child) == "PASSES (PARTIAL: 1 not run in base headline-v1)"
    reference = {"kind": "chained_record", "id": "b", "identity": {"base_record": "b@0"}}
    assert "(PASSES (PARTIAL: 1 not run in base headline-v1) (partial))" in format_reference_qualifier([reference], chained_base=base, headline=True)


def test_inputs_no_run_wrote_a_result_for_are_named(tmp_path: Path) -> None:
    """A threshold can pass a cell without them; the headline still says they never ran."""
    result = _calls._per_input_grade(tmp_path, refused=0, omit=2)
    cell = result["cells"][0]
    assert (cell["verdict"], cell["input_counts"]["missing"]) == ("pass", 2), cell
    assert record_headline(result) == "PASSES (PARTIAL: 2 inputs not run)"
    assert is_partial(result)
