"""Tests for proving-test runner (real pytest execution & JSONL ingestion, WP10b)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.parity.store import ParityStore
from bathos.registry.models import AliasEntry
from bathos.registry.proving import load_outcomes_jsonl, run_proving_tests
from bathos.registry.store import list_proving_records, load_proving_record


def _write_test_repo(root: Path) -> Path:
    repo = root / "target_repo"
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_knobs.py").write_text(
        """import pytest

def test_knob_inert_ok():
    assert True

def test_knob_inert_skipped():
    pytest.skip("must not pass")

@pytest.mark.xfail(reason="must not pass")
def test_knob_inert_xfail():
    assert False

def test_knob_inert_fails():
    assert False

def test_refused_raises_value_error():
    with pytest.raises(ValueError, match="unsupported"):
        raise ValueError("unsupported knob")

def test_refused_fails():
    assert False
""",
        encoding="utf-8",
    )
    return repo


def test_proving_runner_real_pytest_pass_waiver_and_not_covered(tmp_path: Path) -> None:
    repo = _write_test_repo(tmp_path)
    store = ParityStore(tmp_path / "parity_store")
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)

    entries = (
        AliasEntry(
            ref="demo__inert_a",
            targets=("inert_a",),
            equivalence="identical",
            kind="inert",
            parity_test_ids=("tests/test_knobs.py::test_knob_inert_ok",),
            note="proven inert",
        ),
        AliasEntry(
            ref="demo__refused_proved",
            targets=("refused_a",),
            equivalence="divergence",
            kind="refused",
            parity_test_ids=("tests/test_knobs.py::test_refused_raises_value_error",),
            note="raises ValueError on non-default",
        ),
        AliasEntry(
            ref="demo__refused_untested",
            targets=(),
            equivalence="divergence",
            kind="refused",
            parity_test_ids=(),
            note="no proving test yet",
        ),
    )

    res = run_proving_tests(
        entries,
        repo_root=repo,
        not_plumbed={"inert_a"},
        python_executable=sys.executable,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert res.exit_code == 0
    assert res.record.status == "pass"
    assert res.record.not_covered == ("demo__refused_untested",)
    assert len(res.record.waivers) == 1
    waiver = res.record.waivers[0]
    assert waiver.ref == "demo__refused_proved"
    assert waiver.cell_selector == "refused_a"
    assert waiver.reason_code == "refused_by_design"
    assert waiver.label == "refused by design"

    assert res.record_path is not None and res.record_path.is_file()
    reloaded = load_proving_record(store, res.record.proving_run_id)
    assert reloaded["status"] == "pass"
    assert len(list_proving_records(store)) == 1

    runs = read_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].id == res.bth_run_id
    assert runs[0].exit_code == 0
    assert "registry_proving" in runs[0].tags


@pytest.mark.parametrize(
    ("nodeid", "expected_reason"),
    [
        ("tests/test_knobs.py::test_knob_inert_skipped", "proving_test_not_passed"),
        ("tests/test_knobs.py::test_knob_inert_xfail", "proving_test_not_passed"),
        ("tests/test_knobs.py::test_knob_inert_fails", "proving_test_not_passed"),
        ("tests/test_knobs.py::test_does_not_exist", "proving_test_not_passed"),
    ],
)
def test_nc3_inert_skip_xfail_fail_missing_rejected(
    tmp_path: Path,
    nodeid: str,
    expected_reason: str,
) -> None:
    repo = _write_test_repo(tmp_path)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    entries = (
        AliasEntry(
            ref="demo__inert",
            targets=("inert_a",),
            equivalence="identical",
            kind="inert",
            parity_test_ids=(nodeid,),
            note="inert",
        ),
    )
    res = run_proving_tests(
        entries,
        repo_root=repo,
        not_plumbed={"inert_a"},
        python_executable=sys.executable,
        catalog_dir=cat_dir,
    )
    assert res.exit_code == 1
    assert res.record.status == "fail"
    assert res.record.rows[0].status == "inert_rejected"
    assert res.record.rows[0].reason == expected_reason


def test_nc1_nc2_nc6_inert_and_refused_failure_modes(tmp_path: Path) -> None:
    repo = _write_test_repo(tmp_path)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)

    # Inert without proving test -> rejected
    res_no_test = run_proving_tests(
        (
            AliasEntry(
                ref="demo__i1",
                targets=("a",),
                equivalence="identical",
                kind="inert",
                note="no test",
            ),
        ),
        repo_root=repo,
        not_plumbed={"a"},
        catalog_dir=cat_dir,
    )
    assert res_no_test.exit_code == 1
    assert res_no_test.record.rows[0].reason == "missing_proving_test"

    # Inert not in not_plumbed -> rejected
    res_no_allow = run_proving_tests(
        (
            AliasEntry(
                ref="demo__i2",
                targets=("a",),
                equivalence="identical",
                kind="inert",
                parity_test_ids=("tests/test_knobs.py::test_knob_inert_ok",),
                note="not allowlisted",
            ),
        ),
        repo_root=repo,
        not_plumbed=set(),
        catalog_dir=cat_dir,
    )
    assert res_no_allow.exit_code == 1
    assert res_no_allow.record.rows[0].reason == "not_in_not_plumbed_allowlist"

    # Refused whose declared proving test fails -> not_covered, no waiver, exit_code=1
    res_ref_fail = run_proving_tests(
        (
            AliasEntry(
                ref="demo__r1",
                targets=("r1",),
                equivalence="divergence",
                kind="refused",
                parity_test_ids=("tests/test_knobs.py::test_refused_fails",),
                note="failing refused test",
            ),
        ),
        repo_root=repo,
        python_executable=sys.executable,
        catalog_dir=cat_dir,
    )
    assert res_ref_fail.exit_code == 1
    assert res_ref_fail.record.waivers == ()
    assert res_ref_fail.record.not_covered == ("demo__r1",)


def test_load_outcomes_jsonl_semantics(tmp_path: Path) -> None:
    outcomes = tmp_path / "outcomes.jsonl"
    lines = [
        json.dumps({"nodeid": "t::p", "when": "call", "outcome": "passed", "mutant": None}),
        json.dumps({"nodeid": "t::s", "when": "call", "outcome": "skipped", "mutant": None}),
        json.dumps(
            {
                "nodeid": "t::x",
                "when": "call",
                "outcome": "skipped",
                "wasxfail": True,
                "mutant": None,
            }
        ),
        json.dumps({"nodeid": "t::p", "when": "call", "outcome": "failed", "mutant": "m1"}),
    ]
    outcomes.write_text("\n".join(lines) + "\n", encoding="utf-8")
    states = load_outcomes_jsonl(outcomes)
    assert states == {"t::p": "passed", "t::s": "skipped", "t::x": "xfail"}
