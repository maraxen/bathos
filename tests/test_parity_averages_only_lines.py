"""A distributional result says that it compares averages, and what it took to be independent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bathos.cli_cyclopts import app
from bathos.parity.grader import grade_parity_record
from bathos.parity.report import build_parity_report, render_report_markdown
from tests import test_parity_stored_mask_4482 as masks
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed

LINE = (
    "`u1`: this result compares averages only. It does not show that the port and the reference "
    "have the same spread, shape or extremes. It treated all 40 and 40 stored values as "
    'independent. The declared unit, "sample", was not used. If one unit supplied several '
    "values, the interval is probably too narrow, and a pass or a fail may be wrong."
)


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, masks)
    install_code_key_seed(monkeypatch)


def _cannot(result: dict[str, Any]) -> list[str]:
    """The lines, without those on which code ran (test_parity_own_path_s211.py)."""
    block = result.get("what_this_run_can_and_cannot_establish") or {}
    return [x for x in block.get("cannot_establish", ()) if "ran its own code" not in x]


def test_line_in_result_report_and_cli_output(tmp_path: Path) -> None:
    values = {"samples": masks._values()}
    graded, decl_path, store, cat = masks._grade(tmp_path, [(values, values)])
    assert _cannot(graded.result) == [LINE]
    assert graded.result["cells"][0]["verdict"] == "pass"

    verified = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    )
    assert verified.verified

    _path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    assert f"- Cannot establish: {LINE}" in render_report_markdown(report)

    args = ["parity", "grade", str(decl_path), "--parity-store", str(store)]
    args += ["--catalog-dir", str(cat), "--no-track"]
    out = CyclopticRunner().invoke(app, args)
    assert out.exit_code == 0, out.output
    assert LINE in out.output


def test_no_compared_values(tmp_path: Path) -> None:
    mask = masks._mask()
    graded, *_ = masks._grade(tmp_path, [(masks._masked(0.0, mask), masks._masked(0.0, mask))])
    (line,) = _cannot(graded.result)
    assert "No values were compared" in line
    assert "stored values as independent" not in line


@pytest.mark.parametrize("unit", ["sample", ""])
def test_line_wording_across_cells(unit: str) -> None:
    from bathos.parity.grader import _distributional_scope_lines

    use = {"id": "u1", "independent_unit": unit, "parity_kind": "distributional"}
    cells = [
        {"cell_id": c, "use_id": "u1", "declared_kind": "distributional", "metric_values": mv}
        for c, mv in (
            ("a", {"n_ours": 40, "n_ref": 40, "value": 0.0}),
            ("b", {"n_ours": 20, "n_ref": 30, "value": 0.0}),
            ("c", {}),
        )
    ]
    (line,) = _distributional_scope_lines(cells, {"u1": use}, {}, {})
    assert "(n_ours and n_ref by cell: 20 and 30, 40 and 40)" in line
    if unit:
        assert 'The declared unit, "sample", was not used.' in line
    else:
        assert "No independent unit was declared." in line
        assert '""' not in line

    custom = use | {"metric": {"id": "mine", "impl": "m.py::m"}}
    (own,) = _distributional_scope_lines(cells[:1], {"u1": custom}, {}, {})
    assert "project's own metric, `mine`" in own
    assert "averages only" not in own


def test_other_kinds_get_no_line(tmp_path: Path) -> None:
    values = {"samples": masks._values()}
    graded, *_ = masks._grade(tmp_path, [(values, values)], kind="association")
    assert _cannot(graded.result) == []


def test_a_side_with_one_value_was_not_compared() -> None:
    from bathos.parity.grader import _distributional_scope_lines

    use = {"id": "u1", "independent_unit": "sample", "parity_kind": "distributional"}
    values = {"n_ours": 1, "n_ref": 1, "reason": "TOST requires at least 2 observations per side"}
    cells = [{"cell_id": "a", "use_id": "u1", "declared_kind": "distributional", "metric_values": values}]
    (line,) = _distributional_scope_lines(cells, {"u1": use}, {}, {})
    assert "No values were compared" in line
