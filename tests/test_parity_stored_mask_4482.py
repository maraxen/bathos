"""Built-in distributional and association metrics do not count a stored mask as data (debt 4482)."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog
from bathos.cli_cyclopts import app
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.report import build_parity_report, render_report_html, render_report_markdown
from tests import test_parity_wp05c as wp05c
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import complete_reference_env_blob
from tests._parity_judgements import SCAFFOLD_USE_JUDGEMENT, install_declare_seed
from tests._parity_registry_seed import seed_default_test_registry

FLAG = "stored_mask_not_applied"
RECORD = "mask-4482-v1"


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _use(kind: str, *, mask_key: str = "", multiplicity: str = "none") -> str:
    kwargs = f', kwargs = {{ mask_key = "{mask_key}" }}' if mask_key else ""
    specific = (
        'delta = 0.2\nindependent_unit = "sample"\nprocedure = "ci_within_margin"\n'
        if kind == "distributional"
        else 'threshold = 0.5\nindependent_unit = "sample"\npairing_unit = "sample"\n'
        'min_n = 4\ninterval = "fisher_z"\n'
    )
    fn = "compare_ci_within_margin" if kind == "distributional" else "compare_pearson"
    mid = "ci_within_margin" if kind == "distributional" else "pearson"
    return (
        "[[use]]\n"
        'id = "u1"\npurpose = "p"\noutput_type = "samples"\nquantity = "samples"\n'
        f'parity_kind = "{kind}"\n{specific}alpha = 0.05\n'
        f'multiplicity = "{multiplicity}"\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        f'metric = {{ id = "{mid}", impl = "bathos.parity.metrics:{fn}"{kwargs} }}\n'
        'negative_control = { kind = "mutant", impl = "m.py::m@abc", expect = "fail" }\n'
        'precedent = { followed = [], departure_reason = "first" }\n'
    )


def _grade(
    tmp_path: Path,
    runs: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    kind: str = "distributional",
    nc: tuple[dict[str, Any], dict[str, Any]] | None = None,
    cells: str = "",
    second: tuple[dict[str, Any], dict[str, Any]] | None = None,
    **use_kw: str,
) -> tuple[Any, Path, Path, Path]:
    repo = tmp_path / "repo"
    wp05c._init_repo(repo)
    store = tmp_path / "store"
    cat = tmp_path / "cat"
    init_catalog(cat)
    decl_path = wp05c._make_base_upstream_decl(
        repo,
        store,
        record_id=RECORD,
        use_override=_use(kind, **use_kw),
        tol_override="",
        cell_override=cells or (
            '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "model"\n'
            'knob_setting = { case = "a" }\naxis_value = "a"\n'
            'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
        ),
    )
    declare_parity_record(decl_path, parity_store=store)
    seed_default_test_registry(store)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    env_sha = complete_reference_env_blob(store)
    units = [(f"run-{idx}", 0, pair) for idx, pair in enumerate(runs)]
    if second is not None:
        units.append(("run-second", 1, second))
    for rid, cell_index, (ours, ref) in units:
        wp05c._write_terminal_run(cat, decl_path, rid)
        write_cell_evidence(
            store=store,
            record_id=RECORD,
            cell_id=wp05c._cell_id(decl, cell_index),
            run_id=rid,
            ours_arrays=ours,
            reference_arrays=ref,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=wp05c._matching_calls(ours, ref, store=store, run_id=rid),
            witnesses={
                "reference_checkout": {"commit": wp05c._REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )
    if nc is None:
        far = np.linspace(0.0, 1.0, 40, dtype=np.float32)
        nc = ({"scores": far + 9.0}, {"scores": far})
        if kind == "association":
            nc = ({"scores": far[::-1].copy()}, {"scores": far})
    _seed_nc(store, cat, decl_path, *nc)
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    return graded, decl_path, store, cat


def _seed_nc(store: Path, cat: Path, decl_path: Path, ours: dict, ref: dict) -> None:
    from bathos.parity.grader_kinds import write_negative_control_evidence

    wp05c._write_terminal_run(cat, decl_path, "run-nc")
    write_negative_control_evidence(
        store=store,
        record_id=RECORD,
        use_id="u1",
        run_id="run-nc",
        actor=wp05c._ACTOR_NC,
        ours_arrays=ours,
        reference_arrays=ref,
        compared_calls=wp05c._matching_calls(ours, ref, store=store, run_id="run-nc"),
        n_crashed=0,
        defect_location="implementation",
    )


def _values(shift: float = 0.0) -> np.ndarray:
    return (np.random.default_rng(3).normal(0.0, 0.1, 40) + shift).astype(np.float32)


def _masked(shift: float, mask: np.ndarray, name: str = "samples_mask") -> dict[str, Any]:
    return {"samples": _values(shift), name: mask}


BIG = 4000  # enough mask entries to swamp a shift of 1.0 in the 40 real values


def _mask(dtype: type = np.float32) -> np.ndarray:
    """A mask with both values: a constant one would be caught as a degenerate capture."""
    return (np.arange(BIG) % 2).astype(dtype)


def _cell(graded: Any) -> dict[str, Any]:
    (cell,) = graded.result["cells"]
    return cell


def _assert_mask_refused(graded: Any, key: str = "samples_mask") -> None:
    cell = _cell(graded)
    assert cell["verdict"] == "inconclusive", cell
    assert FLAG in cell["flags"]
    assert cell["achieved_kinds"] == []
    reason = cell["metric_values"]["reason"]
    assert reason == (
        f"`{cell['cell_id']}` stores a mask (`{key}`). Built-in metrics do not apply masks and "
        "would count it as data. Remove masked values before storing, or use a declared metric "
        "with `mask_key`. If it is not a mask, rename the array."
    )
    assert not {"value", "ci_low", "ci_high", "mde", "n_ours", "n_ref"} & set(cell["metric_values"])
    assert [c["axes"]["result"]["value"] for c in graded.result["clauses"]] == ["INCONCLUSIVE"]


@pytest.mark.parametrize("dtype", [np.bool_, np.float32])
def test_mask_that_turned_a_fail_into_a_pass(tmp_path: Path, dtype: type) -> None:
    mask = _mask(dtype)
    graded, decl_path, store, cat = _grade(tmp_path, [(_masked(1.0, mask), _masked(0.0, mask))])
    _assert_mask_refused(graded)
    assert [r["verdict"] for r in _cell(graded)["run_verdicts"]] == ["inconclusive"]

    _report_path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    md = render_report_markdown(report)
    assert "Stored mask" in render_report_html(report)
    assert "## Stored masks" in md
    assert "stores a mask (`samples_mask`)" in md

    args = ["parity", "grade", str(decl_path), "--parity-store", str(store)]
    args += ["--catalog-dir", str(cat), "--no-track"]
    out = CyclopticRunner().invoke(app, args)
    assert out.exit_code == 0, out.output
    assert "stores a mask (`samples_mask`)" in out.output
    assert "INCONCLUSIVE" in out.output
    as_json = CyclopticRunner().invoke(app, [*args, "--json"])
    assert "stores a mask (`samples_mask`)" in as_json.output


def test_mask_on_one_side_only(tmp_path: Path) -> None:
    graded, *_ = _grade(
        tmp_path, [(_masked(1.0, _mask()), {"samples": _values()})]
    )
    _assert_mask_refused(graded)


def test_mask_in_one_of_two_pooled_runs(tmp_path: Path) -> None:
    mask = _mask()
    graded, *_ = _grade(
        tmp_path,
        [
            (_masked(1.0, mask), _masked(0.0, mask)),
            ({"samples": _values(1.0)}, {"samples": _values()}),
        ],
    )
    _assert_mask_refused(graded)


def test_association_and_holm(tmp_path: Path) -> None:
    mask = np.arange(BIG, dtype=np.float32)
    ours = {"samples": _values()[::-1].copy(), "mask": mask}
    ref = {"samples": _values(), "mask": mask}
    graded, *_ = _grade(tmp_path, [(ours, ref)], kind="association", multiplicity="holm")
    _assert_mask_refused(graded, "mask")


def test_mask_key_on_a_built_in_metric(tmp_path: Path) -> None:
    mask = _mask()
    graded, *_ = _grade(
        tmp_path,
        [(_masked(1.0, mask, "valid"), _masked(0.0, mask, "valid"))],
        mask_key="valid",
    )
    _assert_mask_refused(graded, "valid")


def test_masked_negative_control_is_named(tmp_path: Path) -> None:
    mask = _mask()
    far = _values(1.0)
    graded, *_ = _grade(
        tmp_path,
        [({"samples": _values()}, {"samples": _values()})],
        nc=(
            {"scores": far + 8.0, "scores_mask": mask},
            {"scores": far, "scores_mask": mask},
        ),
    )
    assert _cell(graded)["verdict"] != "pass"
    (problem,) = graded.result["negative_control_problems"]
    assert "scores_mask" in problem["detail"]
    assert "do not apply masks" in problem["detail"]


def test_no_mask_is_unchanged(tmp_path: Path) -> None:
    graded, decl_path, store, cat = _grade(
        tmp_path, [({"samples": _values()}, {"samples": _values()})]
    )
    assert _cell(graded)["verdict"] == "pass", _cell(graded)["flags"]
    assert FLAG not in json.dumps(graded.result)


def test_record_verdict_and_cli_output(tmp_path: Path) -> None:
    mask = _mask()
    graded, decl_path, store, cat = _grade(
        tmp_path, [(_masked(1.0, mask), _masked(0.0, mask))]
    )
    values = [c["axes"]["result"]["value"] for c in graded.result["clauses"]]
    assert values == ["INCONCLUSIVE"]

    args = ["parity", "grade", str(decl_path), "--parity-store", str(store)]
    args += ["--catalog-dir", str(cat), "--no-track"]
    out = CyclopticRunner().invoke(app, args)
    assert "STORED MASK [" in out.output
    assert "INCONCLUSIVE" in out.output
    as_json = CyclopticRunner().invoke(app, [*args, "--json"])
    assert FLAG in as_json.output
    assert "Built-in metrics do not apply masks" in as_json.output


@pytest.mark.parametrize("constant", [np.ones(40, dtype=bool), np.zeros(40, dtype=np.float32)])
@pytest.mark.parametrize("shift", [0.0, 1.0])
def test_constant_mask(tmp_path: Path, constant: np.ndarray, shift: float) -> None:
    graded, *_ = _grade(tmp_path, [(_masked(shift, constant), _masked(0.0, constant))])
    cell = _cell(graded)
    assert cell["verdict"] == "inconclusive"
    assert FLAG in cell["flags"]
    assert "stores a mask" in cell["metric_values"]["reason"]


def test_holm_keeps_the_family_size(tmp_path: Path) -> None:
    cells = "".join(
        '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "model"\n'
        f'knob_setting = {{ case = "{case}" }}\naxis_value = "{case}"\n'
        'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
        for case in ("a", "b")
    )
    clean = ({"samples": _values()}, {"samples": _values()})
    mask = _mask()
    masked = (_masked(0.0, mask), _masked(0.0, mask))
    graded, *_ = _grade(tmp_path, [clean], multiplicity="holm", cells=cells, second=masked)
    by_axis = {c["axis_value"]: c for c in graded.result["cells"]}
    assert by_axis["b"]["verdict"] == "inconclusive"
    assert by_axis["a"]["metric_values"]["alpha_adjusted"] == pytest.approx(0.025), by_axis["a"]["flags"]


def test_verify_of_a_result_that_counted_the_mask_asks_for_a_regrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.grader as grader
    import bathos.parity.grader_kinds as grader_kinds

    mask = _mask()
    with monkeypatch.context() as old:
        for module in (grader, grader_kinds):
            old.setattr(module, "stored_mask_keys", lambda *_args: [])
        graded, decl_path, store, cat = _grade(tmp_path, [(_masked(1.0, mask), _masked(0.0, mask))])
    assert _cell(graded)["verdict"] == "pass", _cell(graded)["flags"]

    with pytest.raises(grader.ParityVerifyError, match="graded under an older rule.*Regrade"):
        grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
        )

    with monkeypatch.context() as later:
        later.setattr(grader, "_package_version", lambda: "0.0.0-later")
        with pytest.raises(grader.ParityVerifyError, match="recorded under grader.*Grade it again") as e:
            grade_parity_record(
                decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
            )
        assert Path(graded.result_path).name in str(e.value)


def test_result_from_before_the_scope_lines_still_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos
    import bathos.parity.grader as grader

    # Only grader 0.24.0 and earlier wrote such a result.
    monkeypatch.setattr(bathos, "__version__", "0.24.0")
    build = grader._build_result_payload

    def before_the_rule(*args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["scope_notes"] = False
        payload = build(*args, **kwargs)
        payload["grade_inputs"].pop("same_agent_rule", None)
        for added in ("negative_control_problems", "negative_controls_untied", "raised_calls"):
            payload.pop(added, None)
        return payload

    values = {"samples": _values()}
    with monkeypatch.context() as old:
        old.setattr(grader, "_build_result_payload", before_the_rule)
        graded, decl_path, store, cat = _grade(tmp_path, [(values, values)])
    # Only the line on which code ran, which has its own switch, is left.
    block = graded.result["what_this_run_can_and_cannot_establish"]
    assert all("ran its own code" in line for line in block["cannot_establish"])
    assert "same_agent_rule" not in graded.result["grade_inputs"]

    verified = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    )
    assert verified.verified


@pytest.mark.parametrize("masked_first", [True, False])
def test_one_sided_mask_in_one_run_and_another_mismatch_in_the_other(
    tmp_path: Path, masked_first: bool
) -> None:
    one_sided = ({"samples": _values(), "samples_mask": _mask()}, {"samples": _values()})
    mismatch = ({"samples": _values(), "extra": _values()}, {"samples": _values()})
    runs = [one_sided, mismatch] if masked_first else [mismatch, one_sided]
    graded, decl_path, store, cat = _grade(tmp_path, runs)

    args = ["parity", "grade", str(decl_path), "--parity-store", str(store)]
    args += ["--catalog-dir", str(cat), "--no-track"]
    out = CyclopticRunner().invoke(app, args)
    assert out.exit_code == 0, (out.output, out.exception)
    cell = _cell(graded)
    assert cell["verdict"] == "fail"
    reason = cell["metric_values"]["reason"]
    assert reason.startswith(f"`{cell['cell_id']}` stores a mask (`samples_mask`)")
    assert f"STORED MASK [{cell['cell_id'][:12]}]: {reason}" in out.output
    _path, report = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat
    )
    section = render_report_markdown(report).split("## Stored masks")[1].split("\n## ")[0]
    assert "stores a mask" in section


def test_mask_on_both_sides_and_a_mismatched_run_names_the_cell(tmp_path: Path) -> None:
    mask = _mask()
    both = (_masked(0.0, mask), _masked(0.0, mask))
    mismatch = ({"samples": _values(), "extra": _values()}, {"samples": _values()})
    graded, *_ = _grade(tmp_path, [both, mismatch])
    cell = _cell(graded)
    assert cell["metric_values"]["reason"].startswith(f"`{cell['cell_id']}` stores a mask")


@pytest.mark.parametrize("name", ["masks", "mask_1", "MASK", "pad.mask"])
def test_other_mask_names(tmp_path: Path, name: str) -> None:
    mask = _mask().astype(np.float32)
    graded, *_ = _grade(tmp_path, [(_masked(1.0, mask, name), _masked(0.0, mask, name))])
    _assert_mask_refused(graded, name)
    assert "If it is not a mask, rename the array." in _cell(graded)["metric_values"]["reason"]


def test_names_that_only_contain_the_word_are_not_masks() -> None:
    from bathos.parity.grader_kinds import stored_mask_keys

    names = ["masked_scores", "mask_ratio", "unmask", "samples"]
    assert stored_mask_keys("distributional", {}, [dict.fromkeys(names)]) == []
