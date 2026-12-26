"""A recorded call that raised never disappears from a cell's verdict.

A port that raised where the reference returned fails the cell, whatever else it returned, and the
result names the exception and the input. A pre-registered ``policy_difference`` discrepancy is the
way to disclose a deliberate refusal.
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

from bathos.catalog import init_catalog, write_run
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import register_discrepancies
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import (
    _holm_could_pass,
    _rule_changes_since,
    compute_cell_id,
    grade_parity_record,
)
from bathos.parity.report import build_parity_report, render_report_markdown
from tests import test_parity_nc_controls as _nc
from tests import test_parity_wp44 as _wp44
from tests import test_parity_wp59 as _wp59
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
)
from tests._parity_judgements import install_declare_seed
from tests.test_parity_nc_controls import (
    REJECTS,
    SEALED,
    Rec,
    _assert_html_and_show_say,
    _cell,
    _raised_call,
    _report_markdown,
)


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_nc_controls"])
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


@SEALED
@pytest.mark.parametrize("use_extra", ["", REJECTS], ids=["no-list", "listed"])
def test_a_port_raise_beside_a_returned_call_fails_the_cell(
    tmp_path: Path, sealed: bool, use_extra: str
) -> None:
    rec = Rec(tmp_path, sealed=sealed, use_extra=use_extra, extra_calls=[_raised_call("ours")])
    rec.control()
    result, res = rec.grade()
    assert res.exit_code == 0, res.output
    assert _cell(result)["verdict"] == "fail", _cell(result)
    assert "crashed" in _cell(result)["flags"]
    [item] = result["raised_calls"]
    assert "the port raised ValueError on input " in item["detail"], item
    assert item["cell_id"] == _cell(result)["cell_id"]
    assert "the port raised ValueError" in res.output
    assert "the port raised ValueError" in _report_markdown(rec)
    _assert_html_and_show_say(rec, "the port raised ValueError")
    res = rec.cli(
        "parity", "grade", str(rec.decl_path), "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat), "--verify",
    )  # fmt: skip
    assert res.exit_code == 0, res.output


def test_a_reference_raise_where_the_port_returned_fails_the_cell(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=False, extra_calls=[_raised_call("reference")])
    rec.control()
    result, _ = rec.grade()
    assert _cell(result)["verdict"] == "fail", _cell(result)
    assert "the reference raised ValueError" in result["raised_calls"][0]["detail"]


def test_both_sides_raising_a_listed_rejection_on_one_input_is_agreement(tmp_path: Path) -> None:
    rec = Rec(
        tmp_path,
        sealed=False,
        use_extra=REJECTS,
        extra_calls=[_raised_call("ours"), _raised_call("reference")],
    )
    rec.control()
    result, _ = rec.grade()
    assert _cell(result)["verdict"] == "pass", (_cell(result), result.get("raised_calls"))
    assert "raised_calls" not in result


def _ahead() -> str:
    """An hour ahead: a wall clock that steps back leaves the registry "after as_of", and the
    cell reads inconclusive."""
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


def _refusal_record(tmp_path: Path, *, register: str) -> dict[str, Any]:
    """Integer labels under exact_match_rate: cell 0 answered, cell 1 refused by the port.

    *register* is "before" or "after" (the policy_difference, relative to the results) or "never".
    """
    ws = _wp44._setup_two_cell_workspace(tmp_path, record_id="refusal-v1")
    decl_path, store, cat = ws["decl_path"], ws["store"], ws["cat"]
    _wp44._record_deviation_judgements(store, _wp44._JDG_AUTH_SET, _wp44._JDG_RESOLVE_POL)
    text = decl_path.read_text(encoding="utf-8")
    text = text.replace(
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
        'parity_kind = "approximate"\n'
        'metric = { id = "exact_match_rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'quality_metric = "exact_match_rate"\nquality_budget = 0.9\n'
        'gained_quantity = "latency"\ngained_measurement = "ms"',
    ).replace('tolerance_id = "f32-owner"\n', "")
    text = text.replace("axis_value = 2\n", 'axis_value = 2\ndiscrepancy_id = "D-POL"\n', 1)
    decl_path.write_text(text, encoding="utf-8")
    decl = tomllib.loads(text)
    cids = [_wp44._cell_id(decl, 0), _wp44._cell_id(decl, 1)]
    declare_parity_record(decl_path, parity_store=store)

    run_at = LEDGER_CLOCK + timedelta(minutes=5)

    def policy() -> None:
        disc = decl_path.with_name("refusal-v1.discrepancies.bth.toml")
        disc.write_text(
            '[[discrepancy]]\nid = "D-POL"\ntopic = "inputs outside the alphabet"\n'
            'kind = "policy_difference"\nwe_follow = "neither"\n'
            'reason = "The port refuses an input it cannot label; the original guesses."\n'
            'reproduction_run_id = "r-repro"\nour_test_run_id = "r-test"\n'
            f'normal_cell_ids = ["{cids[0]}"]\njudgement_id = "{_wp44._JDG_RESOLVE_POL}"\n'
            '[discrepancy.format_citation]\nnone_found = true\nsearched = ["the paper"]\n'
            "[discrepancy.effect]\nmeasured = false\n",
            encoding="utf-8",
        )
        register_discrepancies(
            disc, record_id="refusal-v1", parity_store=store, decl_path=decl_path
        )

    if register == "before":
        policy()
    write_run(_wp44._make_run(decl_path, "r-repro", timestamp=run_at), cat)
    write_run(
        _wp44._make_run(
            decl_path, "r-test", timestamp=run_at, metadata={"actor": _wp44._TEST_RUN_ACTOR_ID}
        ),
        cat,
    )

    labels = np.arange(100, dtype=np.int32) % 3
    near = labels.copy()
    near[:2] += 1
    refused_reference = np.array([0, 1, 2, 1], dtype=np.int32)
    env_sha = complete_reference_env_blob(store)
    for i, (cid, ours, ref) in enumerate(
        [(cids[0], near, labels), (cids[1], np.full(4, -1, dtype=np.int32), refused_reference)]
    ):
        run_id = f"r-cell-{i}"
        write_run(
            _wp44._make_run(decl_path, run_id, timestamp=run_at, env_blob_sha256=env_sha), cat
        )
        calls = keyed_both_sides(
            store, run_id, ours_arrays={"labels": ours}, ref_arrays={"labels": ref}
        )
        input_sha = str(i + 1) * 64
        calls = [{**c, "input_sha256": input_sha} for c in calls]
        if i == 1:
            # The port raised its own class on the input the reference answered. The stored port
            # array is a marker that nothing compares.
            calls = [
                {**c, "outcome": "raised", "output_sha256": None, "exception": "PortRefusal"}
                if c["side"] == "ours"
                else c
                for c in calls
            ]
            for call in calls:
                if call["side"] == "ours":
                    call.pop("output_shape", None)
                    call.pop("output_dtype", None)
        write_cell_evidence(
            store=store,
            record_id="refusal-v1",
            cell_id=cid,
            run_id=run_id,
            ours_arrays={"labels": ours},
            reference_arrays={"labels": ref},
            input_sha256={"ours": [input_sha], "reference": [input_sha]},
            compared_calls=calls,
            witnesses={
                "reference_checkout": {"commit": _wp44._REF_COMMIT, "dirty": False, "status": "ok"}
            },
            ref_env_blob_sha256=env_sha,
        )
    seed_passing_nc(store, cat, "refusal-v1", "score-main", nc_run_id="nc-refusal")
    if register == "after":
        set_ledger_clock(run_at + timedelta(minutes=5))
        policy()
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False, as_of=_ahead()
    )
    return {**ws, "graded": graded, "cids": cids}


def _clause_value(result: dict[str, Any]) -> str:
    return result["clauses"][0]["axes"]["result"]["value"]


def test_a_refused_input_with_a_pre_registered_policy_difference_is_a_declared_deviation(
    tmp_path: Path,
) -> None:
    ws = _refusal_record(tmp_path, register="before")
    result = ws["graded"].result
    cells = {c["cell_id"]: c for c in result["cells"]}
    assert cells[ws["cids"][0]]["verdict"] == "pass", cells[ws["cids"][0]]
    assert cells[ws["cids"][1]]["verdict"] == "declared_deviation", cells[ws["cids"][1]]
    assert _clause_value(result).startswith("PASSES EXCEPT DECLARED DEVIATIONS (1)")
    [item] = result["raised_calls"]
    assert (
        "the port raised PortRefusal on input 222222222222; the reference returned"
        in (item["detail"])
    )
    _, report = build_parity_report(
        ws["graded"].result_path,
        decl_path=ws["decl_path"],
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
    )
    assert "deviations: policy 1 (1 of 2 inputs)" in report["badge"]["t0"]
    jsonschema.validate(instance=result, schema=load_schema("parity_result.v1.json"))
    jsonschema.validate(instance=report, schema=load_schema("parity_report.v1.json"))
    assert "the port raised PortRefusal" in render_report_markdown(report)
    verified = grade_parity_record(
        ws["decl_path"],
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
        output_path=ws["graded"].result_path,
        verify=True,
        track_run=False,
    )
    assert verified.verified is True


@pytest.mark.parametrize("register", ["never", "after"])
def test_a_refused_input_without_a_pre_registered_policy_difference_fails(
    tmp_path: Path, register: str
) -> None:
    ws = _refusal_record(tmp_path, register=register)
    result = ws["graded"].result
    cells = {c["cell_id"]: c for c in result["cells"]}
    assert cells[ws["cids"][1]]["verdict"] == "fail", cells[ws["cids"][1]]
    assert _clause_value(result).startswith("FAILS")


CORPUS = sorted(hashlib.sha256(f"input-{i}".encode()).hexdigest() for i in range(40))


def _per_input_grade(
    tmp_path: Path,
    *,
    refused: int = 2,
    exc: str = "ValueError",
    extra_raise_on: str | None = None,
    omit: int = 0,
) -> dict[str, Any]:
    """A behavioural per-input record (threshold 0.8): the port refuses the first *refused* inputs."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _wp59._init_git_repo(repo)
    store, cat = tmp_path / "store", tmp_path / "cat"
    init_catalog(cat)
    csha = store_corpus_list(_wp59.ParityStore(store), CORPUS)
    decl_path = repo / "pi.parity.bth.toml"
    decl_path.write_text(
        _wp59._base_decl_toml(
            record_id="pi-refusal-v1",
            parity_kind="behavioural",
            pooling_rule="per_input",
            corpus_sha256=csha,
            rejects_with=["ValueError"],
        ).replace("threshold = 1.0", 'threshold = 0.8\nmin_n = 40\nmultiplicity = "none"'),
        encoding="utf-8",
    )
    declared = declare_parity_record(decl_path, parity_store=store)
    per_input, calls = {}, []
    for i, sha in enumerate(CORPUS):
        labels = np.array([i, i + 1], dtype=np.int64)
        ok = {"accepted": True, "arrays": {"y": labels}}
        ours, ref = matching_both_sides({"y": labels}, {"y": labels})
        ours, ref = {**ours, "input_sha256": sha}, {**ref, "input_sha256": sha}
        entry = {"ours": ok, "reference": ok}
        if i < refused:
            entry["ours"] = {"accepted": False, "crashed": False, "reason": exc}
            ours = {**_raised_call("ours"), "input_sha256": sha, "exception": exc}
        if i >= len(CORPUS) - omit:
            continue  # the harness wrote nothing for this input
        per_input[sha] = entry
        calls += [ours, ref]
    if extra_raise_on is not None:
        calls.append({**_raised_call("ours"), "input_sha256": extra_raise_on})
    write_run(
        _wp44._make_run(
            decl_path, "r-pi", project_slug="repo", timestamp=LEDGER_CLOCK + timedelta(minutes=5)
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id="pi-refusal-v1",
        cell_id=compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "live"),
        run_id="r-pi",
        per_input=per_input,
        corpus_sha256=csha,
        input_sha256={"ours": CORPUS, "reference": CORPUS},
        compared_calls=calls,
    )
    assert declared.declaration_sha256
    seed_passing_nc(store, cat, "pi-refusal-v1", "u1", project_slug="repo")
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False, as_of=_ahead()
    )
    return graded.result


def _details(result: dict[str, Any]) -> str:
    return " | ".join(item["detail"] for item in result.get("raised_calls", ()))


def test_per_input_listed_refusals_are_reported_as_refusals(tmp_path: Path) -> None:
    result = _per_input_grade(tmp_path)
    assert _cell(result)["verdict"] == "pass", (_cell(result), _details(result))
    assert _details(result) == (
        "the port refused 2 of 40 inputs that the reference answered: ValueError"
    )


@pytest.mark.parametrize(
    ("kwargs", "text"),
    [
        ({"exc": "RuntimeError"}, "the port raised RuntimeError"),
        ({"refused": 0, "extra_raise_on": CORPUS[5]}, "the reference returned a result"),
        ({"refused": 0, "extra_raise_on": "9" * 64}, "the port raised ValueError on input 9999"),
    ],
    ids=["unlisted", "accepted-input", "input-not-listed"],
)
def test_per_input_raises_that_no_rejection_accounts_for_fail(
    tmp_path: Path, kwargs: dict[str, Any], text: str
) -> None:
    result = _per_input_grade(tmp_path, **kwargs)
    assert _cell(result)["verdict"] == "fail", (_cell(result), _details(result))
    assert "crashed" in _cell(result)["flags"] or "kind_shortfall" in _cell(result)["flags"]
    assert text in _details(result)


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        ([], ["crashed"], "a call that raised now fails its cell"),
        (["use_not_discriminated"], [], "the rules for a negative control changed"),
        ([], [], ""),
    ],
    ids=["raise", "control", "other"],
)
def test_an_old_result_that_no_longer_verifies_names_the_rule(
    before: list[str], after: list[str], said: str
) -> None:
    def result(flags: list[str]) -> dict[str, Any]:
        return {"cells": [{"cell_id": "c", "flags": flags}]}

    why = _rule_changes_since(result(before), result(after))
    assert said in why if said else why == ""


def test_two_listed_rejections_alone_do_not_pass_and_are_named(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=False, use_extra=REJECTS)
    decl = tomllib.loads(rec.decl_path.read_text(encoding="utf-8"))
    cid = _nc._grader._cell_id_from_decl(decl)
    write_run(_wp44._make_run(rec.decl_path, "run-refused", timestamp=LEDGER_CLOCK), rec.cat)
    calls = [_raised_call("ours"), _raised_call("reference")]
    cells = rec.store / "cell_evidence"
    for old in cells.rglob("*.json"):
        old.unlink()
    write_cell_evidence(
        store=rec.store,
        record_id=rec.record_id,
        cell_id=cid,
        run_id="run-refused",
        ours_arrays={"scores": rec.zeros},
        reference_arrays={"scores": rec.truth},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=calls,
    )
    rec.control()
    result, _ = rec.grade()
    assert _cell(result)["verdict"] != "pass", _cell(result)
    assert "both sides refused input" in _details(result), (_cell(result), _details(result))
    assert "with ValueError; no output was compared" in _details(result)


def test_98_of_100_labels_and_a_raise_on_a_second_input_fails(tmp_path: Path) -> None:
    repo = tmp_path / "ws"
    repo.mkdir()
    ws = _wp44._setup_two_cell_workspace(repo, record_id="labels-v1")
    decl_path, store, cat = ws["decl_path"], ws["store"], ws["cat"]
    text = (
        decl_path.read_text(encoding="utf-8")
        .replace(
            'parity_kind = "within_tolerance"\n'
            'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
            'parity_kind = "approximate"\n'
            'metric = { id = "exact_match_rate", impl = "bathos.parity.metrics:compare_bitwise" }\n'
            'quality_metric = "exact_match_rate"\nquality_budget = 0.9\n'
            'gained_quantity = "latency"\ngained_measurement = "ms"',
        )
        .replace('tolerance_id = "f32-owner"\n', "")
    )
    text = text[: text.rindex("\n[[cell_plan]]")]
    decl_path.write_text(text, encoding="utf-8")
    cid = _wp44._cell_id(tomllib.loads(text), 0)
    declare_parity_record(decl_path, parity_store=store)
    labels = np.arange(100, dtype=np.int32) % 3
    near = labels.copy()
    near[:2] += 1
    write_run(_wp44._make_run(decl_path, "r", timestamp=LEDGER_CLOCK + timedelta(minutes=5)), cat)
    write_cell_evidence(
        store=store,
        record_id="labels-v1",
        cell_id=cid,
        run_id="r",
        ours_arrays={"labels": near},
        reference_arrays={"labels": labels},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=[
            *matching_both_sides({"labels": near}, {"labels": labels}),
            _raised_call("ours", ValueError, "a second input"),
        ],
    )
    seed_passing_nc(store, cat, "labels-v1", "score-main", nc_run_id="nc-labels")
    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False, as_of=_ahead()
    )
    [cell] = graded.result["cells"]
    assert cell["verdict"] == "fail", cell
    assert "crashed" in cell["flags"]
    assert "the port raised ValueError on input" in _details(graded.result)


@pytest.mark.parametrize(
    ("flags", "counts", "flagged"),
    [
        (["kind_shortfall"], None, True),
        (["kind_shortfall"], {"crashed": 1}, False),
        (["kind_shortfall", "digest_mismatch"], None, False),
    ],
    ids=["shortfall-alone", "crash-already-counted", "other-failure"],
)
def test_only_a_failure_holm_could_pass_takes_the_crashed_flag(
    flags: list[str], counts: dict[str, int] | None, flagged: bool
) -> None:
    assert _holm_could_pass({"flags": flags, "input_counts": counts}) is flagged


@pytest.mark.parametrize(
    ("sha", "sealed", "reason"),
    [
        ("b" * 64, True, "a sealed reference cannot show a refusal"),
        ("failed:TypeError", False, "its input has no digest"),
        ("failed:TypeError", True, "its input has no digest"),
    ],
)
def test_a_listed_raise_on_both_sides_that_cannot_be_agreed_says_why(
    sha: str, sealed: bool, reason: str
) -> None:
    from bathos.parity.raised_calls import raise_details, unagreed_raises

    calls = [
        {"side": side, "input_sha256": sha, "outcome": "raised", "exception_type": "ValueError"}
        for side in ("ours", "reference")
    ]
    items = unagreed_raises(
        {"compared_calls": calls}, {"rejects_with": ["ValueError"]}, sealed=sealed
    )
    text = " ".join(raise_details(items))
    assert text.count(reason) == 2
    assert "holds a result" not in text
    assert "not a listed rejection" not in text
