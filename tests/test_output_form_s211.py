"""Another shape than the reference's fails a cell; another number type passes and is named."""

from __future__ import annotations

import hashlib
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.parity.amendments_g26 import _extract_use_diff_entries
from bathos.parity.compared_call import _array_digest
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import apply_holm_multiplicity_to_cells
from bathos.parity.headline import cell_problem_text
from bathos.parity.npy_stdlib import BF16_DTYPE
from bathos.parity.output_form import compare_output_form, output_form_lines
from bathos.parity.report import build_parity_report, render_report_html, render_report_markdown
from bathos.parity.schema import ParityValidationError
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests import test_parity_grader as pg
from tests import test_parity_stored_mask_4482 as masks

REF = np.linspace(0.6, 0.6000004, 8).reshape(1, 8)
ALLOW = 'shape_exceptions = [{ output = "scores", reason = "the port returns a flat vector" }]\n'
METRIC = """import numpy as np
def broad(ours, ref, **_kw):
    return {"value": max(float(np.max(np.abs(ours[k].ravel()[:1] - ref[k]))) for k in ref)}
"""


def _grade(tmp_path: Path, *ours: np.ndarray, use_toml: str = "") -> tuple[Any, Path]:
    """Grade one custom-metric cell; one run for each array of the port."""
    repo = tmp_path / "repo"
    (repo / "metrics").mkdir(parents=True)
    pg._init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "metrics" / "m.py").write_text(METRIC, encoding="utf-8")
    sha = hashlib.sha256(METRIC.encode()).hexdigest()
    cat = tmp_path / "catalog"
    init_catalog(cat)
    raw = pg.render_test_declaration("form-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw = pg._rewrite_decl_for_pooling(
        raw,
        record_id="form-v1",
        kind="approximate",
        custom_metric_impl=f"file:metrics/m.py:broad@{sha}",
    ).replace('quality_metric = "max_abs_diff"\n', f'quality_metric = "max_abs_diff"\n{use_toml}')
    decl_path = repo / "form.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    store = ParityStore(tmp_path / "store")
    declare_parity_record(decl_path, parity_store=store.root, repo_root=repo)
    decl = tomllib.loads(raw)
    for idx, arr in enumerate(ours):
        run_id = f"r-form-{idx}"
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=pg._sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id=run_id,
                timestamp=pg._after_declare(datetime(2026, 11, 24, 10, idx, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        write_cell_evidence(
            store=store,
            record_id="form-v1",
            cell_id=pg._cell_id_from_decl(decl),
            run_id=run_id,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=pg.matching_both_sides({"scores": arr}, {"scores": REF}),
            ours_arrays={"scores": arr},
            reference_arrays={"scores": REF},
        )
    pg.seed_passing_nc(
        store, cat, "form-v1", decl["use"][0]["id"], decl_sha=pg._sha_file(decl_path)
    )
    graded = grade_parity_record(
        decl_path, parity_store=store.root, catalog_dir=cat, track_run=False
    )
    return graded, decl_path


def _metric_passed(cell: dict[str, Any]) -> None:
    """The fixture's record lacks judgements and a registry, which holds its cells at inconclusive."""
    assert cell["achieved_kinds"] == ["approximate"], cell
    assert cell["verdict"] != "fail" and "degenerate_capture" not in cell["flags"], cell


def _lines(graded: Any) -> list[str]:
    block = graded.result.get("what_this_run_can_and_cannot_establish") or {}
    return [ln for ln in block.get("cannot_establish") or () if "that output `" in ln]


@pytest.mark.parametrize("ours", [REF[:, :1], REF[0], REF.T], ids=["1x1", "flat", "transposed"])
def test_a_wrong_shape_fails_whatever_the_metric_says(tmp_path: Path, ours: np.ndarray) -> None:
    graded, _ = _grade(tmp_path, ours)
    cell = graded.result["cells"][0]
    assert cell["verdict"] == "fail" and "shape_mismatch" in cell["flags"]
    assert cell["achieved_kinds"] == []
    text = cell_problem_text(cell)
    assert f"has shape {ours.shape} in the port and (1, 8) in the reference" in text
    assert "shape_exceptions" in text


def test_a_wrong_shape_in_one_of_two_runs_fails(tmp_path: Path) -> None:
    graded, _ = _grade(tmp_path, REF.copy(), REF[:, :1])
    cell = graded.result["cells"][0]
    assert cell["verdict"] == "fail" and "shape_mismatch" in cell["flags"]


def test_the_right_shape_and_type_pass_without_a_line(tmp_path: Path) -> None:
    graded, _ = _grade(tmp_path, REF.copy())
    cell = graded.result["cells"][0]
    _metric_passed(cell)
    assert "output_form" not in cell and _lines(graded) == []


def test_a_declared_shape_passes_and_the_result_says_so(tmp_path: Path) -> None:
    graded, _ = _grade(tmp_path, REF[0], use_toml=ALLOW)
    _metric_passed(graded.result["cells"][0])
    (line,) = _lines(graded)
    assert "(8,) in the port and (1, 8) in the reference" in line
    assert '"the port returns a flat vector"' in line


@pytest.mark.parametrize("runs", [1, 2])
def test_another_number_type_passes_and_the_result_says_so(tmp_path: Path, runs: int) -> None:
    graded, decl_path = _grade(tmp_path, *[REF.astype(np.float32)] * runs)
    cell = graded.result["cells"][0]
    _metric_passed(cell)
    (line,) = _lines(graded)
    assert "float32 in the port and float64 in the reference" in line
    _, report = build_parity_report(
        graded.result_path,
        decl_path=decl_path,
        parity_store=tmp_path / "store",
        catalog_dir=tmp_path / "catalog",
        write=False,
    )
    assert line in render_report_markdown(report)
    assert "Copied code" in render_report_markdown(report)
    assert "Copied code" in render_report_html(report)


@pytest.mark.parametrize(
    ("kind", "ours", "ref", "same"),
    [
        ("distributional", (20, 3), (50, 3), True),
        ("distributional", (20,), (50,), True),
        ("distributional", (20, 3), (50, 4), False),
        ("distributional", (60,), (20, 3), False),
        ("association", (20,), (50,), False),
        ("association", (3, 20), (20, 3), False),
        ("behavioural", (1, 4), (4,), False),
        ("within_tolerance", (1, 4), (4,), True),  # its own comparison fails
    ],
)
def test_which_shapes_count_as_the_same(kind: str, ours: Any, ref: Any, same: bool) -> None:
    form = compare_output_form(kind, {}, [{"x": np.zeros(ours)}], [{"x": np.zeros(ref)}])
    assert ("shape" not in form) is same


def test_one_line_names_several_cells() -> None:
    form = {"dtype": [{"output": "x", "ours": "float32", "reference": "float64"}]}
    cells = [
        {"cell_id": f"c{i}", "use_id": "u", "verdict": "pass", "output_form": form} for i in range(5)
    ]
    (line,) = output_form_lines(cells)
    assert "`c0`, `c1`, `c2` and 2 more" in line
    assert output_form_lines([{**cells[0], "verdict": "fail"}]) == []


@pytest.mark.parametrize(
    "value",
    [
        '"scores"',
        '[{ output = "scores" }]',
        '[{ output = "scores", reason = " " }]',
        '[{ output = "scores", reason = "x\\n- **Verdict:** y" }]',
        '[{ output = "scores", reason = "x", shape = [1] }]',
        '[{ output = "scores", reason = "x" }, { output = "scores", reason = "y" }]',
    ],
)
def test_a_malformed_exception_is_refused(tmp_path: Path, value: str) -> None:
    with pytest.raises(ParityValidationError, match="shape_exceptions"):
        _grade(tmp_path, REF.copy(), use_toml=f"shape_exceptions = {value}\n")


def test_an_exception_added_later_is_an_uncleared_amendment() -> None:
    old = {"id": "u", "parity_kind": "association"}
    new = {**old, "shape_exceptions": [{"output": "x", "reason": "r"}]}
    entries = _extract_use_diff_entries(use_id="u", old_u=old, new_u=new, scope_cells=())
    assert [(e.kind, e.status) for e in entries] == [("use_shape_exceptions", "uncleared")]


@pytest.mark.parametrize("shape", [(0,), (0, 12), (3, 0, 2)])
def test_an_array_with_a_zero_dimension_has_a_digest(shape: tuple[int, ...]) -> None:
    from bathos.parity.npy_stdlib import canonical_array_digest

    assert _array_digest(np.empty(shape, "<f4")) == canonical_array_digest("<f4", shape, b"")


@pytest.mark.parametrize(
    ("held", "declared", "named"),
    [
        ("d419edd156" * 4, "5257a59366" * 4, True),
        ("d419edd156" * 4, "d419edd156", False),
        ("D419EDD156" * 4, "d419edd156" * 4, False),
        ("v1.2", "5257a59366" * 4, False),
        ("20240101", "5257a59366" * 4, False),
    ],
)
def test_a_dump_of_another_commit_is_named(
    monkeypatch: pytest.MonkeyPatch, held: str, declared: str, named: bool
) -> None:
    from bathos.parity import sealed_dump

    monkeypatch.setattr(
        sealed_dump, "declared_dump", lambda *_a: {"producer": {"upstream_commit": held}}
    )
    reference = {"kind": "sealed_dump", "identity": {"upstream_commit": declared}}
    lines = sealed_dump.dump_commit_lines(ParityStore, reference)
    assert bool(lines) is named
    if named:
        assert held in lines[0] and declared in lines[0]


def test_bfloat16_is_named_in_each_batch() -> None:
    x = {"x": np.zeros(3, "f4")}
    form = compare_output_form(
        "behavioural", {}, [x, x], [x, x],
        ours_dtypes=[{"x": "<f4"}, {"x": BF16_DTYPE}], ref_dtypes=[{"x": "<f4"}, {"x": "<f4"}],
    )  # fmt: skip
    assert form == {"dtype": [{"output": "x", "ours": "bfloat16", "reference": "float32"}]}


_TWO_CELLS = "".join(
    '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "model"\n'
    f'knob_setting = {{ case = "{case}" }}\naxis_value = "{case}"\n'
    'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
    for case in ("a", "b")
)


def test_a_wrong_shape_does_not_loosen_the_level_of_another_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    masks.freeze_ledger_clock(monkeypatch)
    masks.install_declare_seed(monkeypatch, masks)  # a cell without a judgement is not tested
    good = ({"samples": masks._values()}, {"samples": masks._values()})
    wrong = ({"samples": masks._values()}, {"samples": masks._values().reshape(8, 5)})
    graded, *_ = masks._grade(
        tmp_path, [good], multiplicity="holm", cells=_TWO_CELLS, second=wrong
    )
    cells = {c["axis_value"]: c for c in graded.result["cells"]}
    assert cells["b"]["verdict"] == "fail" and "shape_mismatch" in cells["b"]["flags"]
    assert cells["a"]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)


@pytest.mark.parametrize("more", [(), ("kind_shortfall",), ("kind_shortfall", "pooled_run_failure")])
def test_a_held_cell_counts_whatever_its_harmless_flags(more: tuple[str, ...]) -> None:
    use = {"id": "u", "parity_kind": "behavioural", "multiplicity": "holm", "threshold": 0.5}
    counts = {"total": 30, "agreeing": 30, "missing": 0, "crashed": 0}
    base = {"use_id": "u", "declared_kind": "behavioural", "input_counts": counts}
    cells = [
        {**base, "cell_id": "a", "verdict": "pass", "flags": [], "metric_values": {}},
        {
            **base,
            "cell_id": "b",
            "verdict": "fail",
            "flags": ["shape_mismatch", *more],
            "metric_values": {},
        },
    ]
    apply_holm_multiplicity_to_cells(cells, {"u": use}, {})
    assert cells[0]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)
    assert cells[1]["verdict"] == "fail"


@pytest.mark.parametrize("flag", ["shape_mismatch", "stored_mask_not_applied"])
def test_a_held_cell_counts_when_precision_sets_the_levels_again(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    import inspect

    from bathos.parity import grader

    use = {"id": "u", "parity_kind": "behavioural", "multiplicity": "holm", "threshold": 0.5}
    counts = {"total": 30, "agreeing": 30, "missing": 0, "crashed": 0}
    base = {"use_id": "u", "declared_kind": "behavioural", "input_counts": counts}
    held = "fail" if flag == "shape_mismatch" else "inconclusive"
    cells = [
        {**base, "cell_id": c, "verdict": v, "flags": f, "achieved_kinds": [], "metric_values": {}}
        for c, v, f in (("a", "pass", []), ("b", held, [flag]), ("c", "pass", []))
    ]
    snap = grader._snapshot_holm_cells(cells, {"u": use}, {})
    cells[1]["flags"].append("added_later")

    def qualify(**_kw: Any) -> None:
        cells[2]["verdict"] = "fail"
        cells[2]["flags"].append("precision_qualification_failed")

    monkeypatch.setattr(grader, "_apply_precision_qualification", qualify)
    fn = grader._apply_precision_qualification_and_reconcile_holm
    kwargs: dict[str, Any] = dict.fromkeys(inspect.signature(fn).parameters, ())
    kwargs |= {
        "evaluated_cells": cells, "pre_holm_snapshot": snap, "uses_by_id": {"u": use},
        "raw_pairs_by_cell_id": {}, "p_values_by_cell_id": {}, "effective_uses_by_cell_id": {},
        "record_root": None, "store": None, "prefer_cas_metrics": False, "record_id": "r",
        "parity_mode": "confirmatory",
    }  # fmt: skip
    fn(**kwargs)
    # Both the held cell and the one that failed its qualification count.
    assert cells[0]["metric_values"]["alpha_adjusted"] == pytest.approx(0.05 / 3)
    assert cells[1]["verdict"] == held and "added_later" in cells[1]["flags"]


def _holm_cells(*rest: tuple[str, list[str], dict[str, int]]) -> list[dict[str, Any]]:
    """Cell a, 30 of 30, and one cell per (verdict, flags, counts)."""
    counts = {"total": 30, "agreeing": 30, "missing": 0, "crashed": 0}
    base = {"use_id": "u", "declared_kind": "behavioural", "metric_values": {}}
    return [
        {**base, "cell_id": f"c{i}", "verdict": v, "flags": f, "input_counts": {**counts, **n}}
        for i, (v, f, n) in enumerate([("pass", [], {}), *rest])
    ]


_HOLM_USE = {"id": "u", "parity_kind": "behavioural", "multiplicity": "holm", "threshold": 0.5}


@pytest.mark.parametrize(
    ("other", "level"),
    [
        (("pass", ["ordering_other_version"], {}), 0.025),
        (("inconclusive", ["statistic_undefined"], {}), 0.025),
        (("fail", ["kind_shortfall", "pooled_run_failure"], {"agreeing": 2}), 0.025),
        (("inconclusive", ["judgement_missing"], {}), 0.025),
        (("inconclusive", [], {"crashed": 1}), 0.025),
        (("contested", [], {}), 0.025),
        (("inconclusive", ["run_failed"], {"total": 0, "agreeing": 0}), 0.025),
        (("not_run", [], {"total": 0, "agreeing": 0}), None),
        (("waived", [], {}), None),
    ],
)
def test_every_graded_cell_counts_in_the_holm_family(other: Any, level: float | None) -> None:
    cells = _holm_cells(other)
    apply_holm_multiplicity_to_cells(cells, {"u": _HOLM_USE}, {})
    assert cells[0]["metric_values"].get("alpha_adjusted") == (level and pytest.approx(level))
    assert cells[1]["verdict"] == other[0] and set(other[1]) <= {*cells[1]["flags"], "kind_shortfall"}


def test_flags_of_an_amended_record_do_not_switch_holm_off() -> None:
    # 17 of 20 agree: enough against 0.6 at level 0.05, not at 0.025.
    use = {**_HOLM_USE, "threshold": 0.62}
    near = ("pass", ["ordering_other_version"], {"total": 20, "agreeing": 17})
    cells = _holm_cells(near, near)[1:]
    apply_holm_multiplicity_to_cells(cells, {"u": use}, {})
    assert [c["verdict"] for c in cells] == ["inconclusive"] * 2
    assert all(c["flags"] == ["ordering_other_version"] for c in cells)


def test_a_kept_cell_keeps_its_row_and_the_others_their_level() -> None:
    use = {**_HOLM_USE, "threshold": 0.62}
    near = ("pass", [], {"total": 20, "agreeing": 17})
    first = _holm_cells(("pass", [], {}), near)
    apply_holm_multiplicity_to_cells(first, {"u": use}, {})
    levels = {c["cell_id"]: c["metric_values"]["alpha_adjusted"] for c in first}
    for kept in range(3):
        again = _holm_cells(("pass", [], {}), near)
        # A later rule changed the stored row. That says nothing about its place.
        again[kept] = {**first[kept], "verdict": "inconclusive"}
        before = dict(again[kept])
        apply_holm_multiplicity_to_cells(
            again, {"u": use}, {}, stored_levels=levels, kept_cell_ids={before["cell_id"]}
        )
        assert again[kept] == before
        assert [c for i, c in enumerate(again) if i != kept] == [
            c for i, c in enumerate(first) if i != kept
        ]


@pytest.mark.parametrize("claimed", [{"c0": 0.05, "c1": 0.05}, {"c1": 0.9}, {"c1": True}, {}])
def test_stored_levels_that_holm_cannot_give_are_not_used(claimed: dict[str, Any]) -> None:
    cells = _holm_cells(("pass", [], {}))
    apply_holm_multiplicity_to_cells(
        cells, {"u": _HOLM_USE}, {}, stored_levels=claimed, kept_cell_ids={"c0"}
    )
    assert cells[1]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)


def test_no_stored_level_gets_looser_after_a_cell_that_does_not_pass() -> None:
    use = {**_HOLM_USE, "threshold": 0.62}
    near = ("pass", [], {"total": 20, "agreeing": 17})
    cells = _holm_cells(near, near)
    claimed = {"c0": 0.05 / 3, "c1": 0.025, "c2": 0.05}
    apply_holm_multiplicity_to_cells(
        cells, {"u": use}, {}, stored_levels=claimed, kept_cell_ids={"c0"}
    )
    assert [c["verdict"] for c in cells[1:]] == ["inconclusive"] * 2
    assert cells[2]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025)


def test_a_cell_that_only_holm_holds_back_says_so() -> None:
    from bathos.parity.headline import cell_problem_text

    near = ("pass", [], {"total": 20, "agreeing": 17})
    cells = _holm_cells(near, near)[1:]
    apply_holm_multiplicity_to_cells(cells, {"u": {**_HOLM_USE, "threshold": 0.62}}, {})
    for cell in cells:
        assert "alone, but not at 0.025" in cell["metric_values"]["reason"]
        assert "holm" in cell_problem_text(cell)


def test_planned_cells_that_do_not_count_and_failed_are_named() -> None:
    from bathos.parity.grader import _uncounted_cell_lines

    row = {"cell_id": "a" * 16, "data_tier": "toy", "verdict": "fail", "counted": False}
    decl = {"parity": {"badge_min_tier": "production_shape"}}
    (line,) = _uncounted_cell_lines([row, {**row, "verdict": "pass"}], decl)
    assert "1 failed (`aaaaaaaaaaaa`)" in line and "below `badge_min_tier`" in line
    (line,) = _uncounted_cell_lines([{**row, "data_tier": "production_shape"}] * 2, decl)
    assert "are not counted" in line and "registered as exploratory" in line
    assert not _uncounted_cell_lines([{**row, "counted": True}, {**row, "verdict": "pass"}], decl)
    (line,) = _uncounted_cell_lines([{**row, "verdict": "not_run"}], decl)
    assert "1 not run" in line
