"""Debt 4325: a result, report and badge name the commit the evidence ran on, not the declared one."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import tests.test_parity_report as rpt
from bathos.errors import ParityVerifyError
from bathos.parity import amendments_g26
from bathos.parity import grader as grader_mod
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import (
    ParityGradeError,
    grade_parity_record,
    serialize_result,
)
from bathos.parity.report import build_parity_report, verify_parity_report
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_wp04 import _append_amend_judgement

FIXTURE_0240 = Path(__file__).parent / "fixtures" / "parity_result_0240"
OTHER = "a" * 40


@pytest.fixture
def seeds(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    install_declare_seed(monkeypatch, sys.modules[rpt.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    return monkeypatch


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _graded(
    tmp_path: Path, mp: pytest.MonkeyPatch, **run_fields: Any
) -> tuple[str, dict[str, Any], dict[str, Any], tuple[Path, Path, Path, Path]]:
    """Grade one evidence run with *run_fields*; ``git_hash="HEAD"`` means the declared commit."""

    def _run(**kw: Any) -> Run:
        fields = {**kw, **run_fields}
        if fields["git_hash"] == "HEAD":
            fields["git_hash"] = _head(tmp_path / "repo")
        return Run(**fields)

    mp.setattr(rpt, "Run", _run)
    decl, res, store, cat = rpt._build_graded_fixture(tmp_path)
    result = json.loads(res.read_text(encoding="utf-8"))
    _, report = build_parity_report(res, decl_path=decl, parity_store=store, catalog_dir=cat)
    return _head(tmp_path / "repo"), result, report, (decl, res, store, cat)


def _verify_both(paths: tuple[Path, Path, Path, Path]) -> None:
    decl, res, store, cat = paths
    grade_parity_record(decl, parity_store=store, catalog_dir=cat, verify=True, track_run=False)
    report_path = decl.parent / "demo-report-v1.parity.report.json"
    verify_parity_report(
        report_path, result_path=res, decl_path=decl, parity_store=store, catalog_dir=cat
    )


def test_one_clean_commit_that_differs_from_declared_is_named(tmp_path, seeds) -> None:
    declared, result, report, paths = _graded(tmp_path, seeds, git_hash=OTHER)
    block = result["grade_inputs"].get("implementation_revision")
    assert block == {
        "status": "observed",
        "commit": OTHER,
        "commit_source": "run_script_checkout",
        "declared_commit": declared,
        "evidence_commits": [OTHER],
    }
    assert report["tool"]["revision"] == OTHER
    assert f"aminx@{OTHER[:12]} vs " in report["badge"]["t0"]
    # B1: the commit is the run script's checkout, which need not be the code under test.
    assert f"run-script checkout, declared at {declared[:12]}" in report["badge"]["t1"]
    _verify_both(paths)


def test_clean_commit_equal_to_declared_is_still_unconfirmed(tmp_path, seeds) -> None:
    """Pinned "no token" until 0.24.1; a run-script commit is now said to be one, even here."""
    declared, result, report, _ = _graded(tmp_path, seeds, git_hash="HEAD")
    assert result["grade_inputs"]["implementation_revision"]["status"] == "observed"
    assert report["tool"]["revision"] == declared
    assert "declared at " not in report["badge"]["t1"]
    assert "implementation commit not confirmed: run-script checkout" in report["badge"]["t1"]


@pytest.mark.parametrize(
    ("run_fields", "status", "token", "sentence"),
    [
        (
            {"git_hash": "failed:not_a_repo"},
            "undetermined",
            "undetermined",
            "implementation commit not determined",
        ),
    ],
    ids=["not-a-repo"],
)
def test_unknown_code_never_shows_declared_as_measured(
    tmp_path, seeds, run_fields, status, token, sentence
) -> None:
    declared, result, report, paths = _graded(tmp_path, seeds, **run_fields)
    block = result["grade_inputs"].get("implementation_revision")
    assert block is not None and block["status"] == status and block["commit"] is None
    assert report["tool"]["revision"] == token
    for level in ("t0", "t1"):
        assert f"aminx@{token} vs " in report["badge"][level]
        assert f"aminx@{declared[:12]}" not in report["badge"][level]
    assert sentence in report["badge"]["t1"]
    assert f"declared at {declared[:12]}" in report["badge"]["t1"]
    _verify_both(paths)


@pytest.mark.parametrize("git_hash", [OTHER, "HEAD"], ids=["other-commit", "declared-commit"])
def test_dirty_tree_is_said_in_plain_words(tmp_path, seeds, git_hash) -> None:
    """The base commit is named (spec 3.11.2: no suffix), never silently."""
    declared, result, report, paths = _graded(tmp_path, seeds, git_hash=git_hash, git_dirty=True)
    block = result["grade_inputs"]["implementation_revision"]
    base = declared if git_hash == "HEAD" else OTHER
    assert (block["status"], block["commit"]) == ("dirty", base)
    assert report["tool"]["revision"] == base
    assert "implementation code had uncommitted changes" in report["badge"]["t1"]
    if base != declared:
        assert f"aminx@{declared[:12]}" not in report["badge"]["t0"]
        assert f"declared at {declared[:12]}" in report["badge"]["t1"]


def test_adapter_stated_commit_is_named_and_marked(tmp_path, seeds) -> None:
    """``parity-run`` copies the commit from the adapter manifest; no tree was read."""
    _, result, report, _ = _graded(
        tmp_path,
        seeds,
        git_hash=OTHER,
        git_provenance_source="standalone",
        env_blob_sha256="c" * 64,
    )
    assert result["grade_inputs"]["implementation_revision"]["status"] == "stated"
    assert report["tool"]["revision"] == OTHER
    assert "implementation commit stated by adapter, tree not checked" in report["badge"]["t1"]


@pytest.mark.usefixtures("seeds")
def test_a_cited_run_without_cell_evidence_does_not_decide_the_commit(tmp_path) -> None:
    """A run named for a cell that stored nothing from our side, such as a reference-only run."""
    decl, res, store, cat = rpt._build_graded_fixture(tmp_path)
    cell_id = json.loads(res.read_text(encoding="utf-8"))["cells"][0]["cell_id"]
    before = json.loads(res.read_text(encoding="utf-8"))["grade_inputs"]["implementation_revision"]
    rpt.write_run(
        Run(
            project_slug="demo",
            command="bth run ref.py",
            argv=[],
            git_hash="f" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=rpt._sha_file(decl),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="ref-only",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    out = grade_parity_record(
        decl, parity_store=store, catalog_dir=cat, track_run=False, cell_runs={cell_id: ["ref-only"]}
    )
    result = json.loads(out.result_path.read_text(encoding="utf-8"))
    assert "ref-only" in result["cells"][0]["evidence_run_ids"]
    assert result["grade_inputs"]["implementation_revision"] == before
    grade_parity_record(decl, parity_store=store, catalog_dir=cat, verify=True)


def _entry(commit: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "run_id": extra.pop("run_id", "r"),
        "git_hash": commit,
        "git_dirty": False,
        "git_provenance_source": "git",
        "git_group_status": None,
        "cited_by_counted_cell": True,
        "is_hidden": False,
        **extra,
    }


def test_commits_that_differ_across_cells_are_not_named() -> None:
    from bathos.parity.schema import implementation_revision_record

    block = implementation_revision_record([_entry("b" * 40), _entry(OTHER)], "d" * 40)
    assert block["status"] == "mixed" and block["commit"] is None
    assert block["evidence_commits"] == [OTHER, "b" * 40]


def test_only_counted_visible_runs_decide_and_zero_declared_is_unrecorded() -> None:
    from bathos.parity.schema import implementation_revision_record

    runs = [
        _entry(OTHER),
        _entry("b" * 40, cited_by_counted_cell=False),
        _entry(None, is_hidden=True),
    ]
    block = implementation_revision_record(runs, "0" * 40)
    assert (block["status"], block["commit"], block["declared_commit"]) == ("observed", OTHER, None)
    assert implementation_revision_record([], "d" * 40)["status"] == "undetermined"
    one_missing = implementation_revision_record([_entry(OTHER), _entry(None)], "d" * 40)
    assert one_missing["status"] == "undetermined"


def test_chained_lineage_does_not_agree_two_undetermined_revisions() -> None:
    from bathos.parity.report import _impl_rev_from_result

    res = {
        "grade_inputs": {
            "target_revisions": {"implementation": "d" * 40},
            "implementation_revision": {"status": "undetermined", "commit": None},
        }
    }
    assert _impl_rev_from_result(res) is None


def test_result_without_the_measured_commit_fails_verify(tmp_path, monkeypatch) -> None:
    """Fixture written by main at ff9482f1 (0.24.0), replayed under its own grader version.

    This pinned the opposite until 0.24.1: a result without the field verified, so deleting the
    field from a new result also verified and the badge named the declared commit again.
    """
    work = tmp_path / "old"
    shutil.copytree(FIXTURE_0240, work)
    decl = work / "repo" / "demo.parity.bth.toml"
    res = work / "repo" / "demo.parity.result.json"
    old = json.loads(res.read_text(encoding="utf-8"))
    assert "implementation_revision" not in old["grade_inputs"]
    monkeypatch.setattr(grader_mod, "_package_version", lambda: old["grader_version"])

    with pytest.raises(ParityVerifyError, match="has no .*grade_inputs.implementation_revision"):
        grade_parity_record(
            decl,
            parity_store=work / "store",
            catalog_dir=work / "catalog",
            verify=True,
            track_run=False,
        )


def test_deleting_the_measured_commit_from_a_new_result_fails_verify(tmp_path, seeds) -> None:
    _, _, _, (decl, res, store, cat) = _graded(tmp_path, seeds, git_hash=OTHER)
    edited = json.loads(res.read_text(encoding="utf-8"))
    del edited["grade_inputs"]["implementation_revision"]
    res.write_bytes(serialize_result(edited))
    cli = rpt._run_bth_cli(
        "parity", "grade", str(decl), "--parity-store", str(store),
        "--catalog-dir", str(cat), "--verify",
    )  # fmt: skip
    assert cli.returncode != 0
    assert "no grade_inputs.implementation_revision" in " ".join((cli.stdout + cli.stderr).split())


@pytest.mark.parametrize("fault", ["missing-field", "other-grader"])
def test_the_commands_in_a_refused_verify_run(tmp_path, seeds, fault) -> None:
    """The message used to say "regrade it" and that regenerated bytes differ, with no command."""
    _, _, _, (decl, res, store, cat) = _graded(tmp_path, seeds, git_hash=OTHER)
    edited = json.loads(res.read_text(encoding="utf-8"))
    if fault == "missing-field":
        del edited["grade_inputs"]["implementation_revision"]
    else:
        edited["grader_version"] = "0.0.1"
    res.write_bytes(serialize_result(edited))
    verify = (
        "parity", "grade", str(decl), "--parity-store", str(store),
        "--catalog-dir", str(cat), "--out", str(res), "--verify",
    )  # fmt: skip
    refused = rpt._run_bth_cli(*verify)
    assert refused.returncode != 0
    message = " ".join((refused.stdout + refused.stderr).split())
    assert "regenerated bytes differ" not in message
    commands = [shlex.split(text)[1:] for text in re.findall(r"`(bth parity [^`]+)`", message)]
    assert [command[1] for command in commands] == ["grade", "report", "register"], message
    for command in commands:
        done = rpt._run_bth_cli(*command)
        assert done.returncode == 0, f"{command}: {done.stdout}{done.stderr}"
    assert rpt._run_bth_cli(*verify).returncode == 0


def test_a_slow_git_command_is_named_not_swallowed(tmp_path, monkeypatch) -> None:
    def _slow(command: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(amendments_g26.subprocess, "run", _slow)
    with pytest.raises(ParityGradeError, match=r"git -C .* rev-parse .* did not finish within"):
        amendments_g26._collect_impl_file_hashes(
            declaration={},
            decl_path=tmp_path / "d.parity.bth.toml",
            impl_rev="",
            store=None,  # type: ignore[arg-type]
            runs_by_id={},
            manifests_by_cell={},
        )


def _skill_amend_command() -> list[str]:
    """The ``bth parity amend`` line a reader would paste from the parity-report skill."""
    skill = Path(__file__).parents[1] / "agent_assets" / "skills" / "parity-report" / "SKILL.md"
    (line,) = [
        ln
        for ln in skill.read_text(encoding="utf-8").splitlines()
        if ln.startswith("bth parity amend ")
    ]
    return shlex.split(line)[1:]


@pytest.mark.usefixtures("seeds")
@pytest.mark.parametrize("results_seen", [False, True], ids=["pre-results", "after-results"])
def test_the_pasted_amend_command_runs(tmp_path, results_seen) -> None:
    decl, _res, store, cat = rpt._build_graded_fixture(tmp_path, run_evidence=results_seen)
    repo = decl.parent
    subprocess.run(
        ["git", "commit", "--allow-empty", "--no-verify", "-m", "later"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    fill = {"decl.parity.bth.toml": str(decl), "<store_dir>": str(store), "<why>": "new commit"}
    command = [fill.get(tok, tok) for tok in _skill_amend_command()]
    command += ["--catalog-dir", str(cat)]
    if results_seen:
        assert 'mode = "confirmatory"' in decl.read_text(encoding="utf-8")
        refused = rpt._run_bth_cli(*command)
        assert refused.returncode != 0
        assert "--judgement-id" in refused.stdout + refused.stderr
        _append_amend_judgement(store, judgement_id="jdg_abcdef0000000001")
        command += ["--judgement-id", "jdg_abcdef0000000001"]
    cli = rpt._run_bth_cli(*command)
    assert cli.returncode == 0, cli.stdout + cli.stderr


@pytest.mark.usefixtures("seeds")
def test_redeclare_unchanged_file_reports_the_stored_commit(tmp_path) -> None:
    decl, _res, store, _cat = rpt._build_graded_fixture(tmp_path, run_evidence=False)
    repo = decl.parent
    stored = _head(repo)
    subprocess.run(
        ["git", "commit", "--allow-empty", "--no-verify", "-m", "later"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    again = declare_parity_record(decl, parity_store=store)
    assert again.head_commit == stored
    assert again.current_head_commit == _head(repo)
    assert again.head_commit_recorded is False

    cli = rpt._run_bth_cli("parity", "declare", str(decl), "--parity-store", str(store))
    assert cli.returncode == 0, cli.stderr
    assert f"head={stored[:12]}" in cli.stdout
    assert f"current commit {_head(repo)[:12]} was not recorded" in cli.stdout
    # The note used to recommend `bth parity amend` without the --reason it requires.
    assert "Nothing needs to change" in cli.stdout
    assert "bth parity amend" not in cli.stdout


@pytest.mark.usefixtures("seeds")
def test_amend_records_the_current_commit_for_an_unchanged_file(tmp_path) -> None:
    """The route the declare message names must really move the commit."""
    from bathos.parity.amend import amend_parity_record

    decl, _res, store, cat = rpt._build_graded_fixture(tmp_path, run_evidence=False)
    repo = decl.parent
    subprocess.run(
        ["git", "commit", "--allow-empty", "--no-verify", "-m", "later"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    out = amend_parity_record(
        decl, reason="move to current commit", parity_store=store, catalog_dir=cat
    )
    assert out.head_commit == _head(repo)
    meta = store / "declarations" / "demo-report-v1" / f"{out.declaration_sha256}.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["head_commit"] == _head(repo)


def test_black_box_under_bth_run_is_undetermined(tmp_path, seeds) -> None:
    """``bth run`` records the run script's checkout; a black-box tool need not live in it."""
    real = rpt.render_test_declaration
    seeds.setattr(
        rpt,
        "render_test_declaration",
        lambda *a, **kw: real(*a, **kw).replace(
            'instrumentation = "instrumented"', 'instrumentation = "black_box"'
        ),
    )
    declared, result, report, paths = _graded(tmp_path, seeds, git_hash=OTHER)
    block = result["grade_inputs"]["implementation_revision"]
    assert (block["status"], block["commit"]) == ("undetermined", None)
    assert f"aminx@{OTHER[:12]}" not in report["badge"]["t0"]
    assert "implementation commit not determined" in report["badge"]["t1"]
    _verify_both(paths)


def test_black_box_bundle_commit_stays_stated() -> None:
    from bathos.parity.schema import implementation_revision_record

    run = _entry(OTHER, git_provenance_source="standalone")
    block = implementation_revision_record([run], "d" * 40, "black_box")
    assert (block["status"], block["commit"]) == ("stated", OTHER)


@pytest.mark.parametrize(
    ("run_fields", "shown"),
    [({"git_hash": OTHER}, OTHER), ({"git_hash": "failed:not_a_repo"}, "undetermined")],
    ids=["measured", "undetermined"],
)
def test_history_shows_the_measured_revision(tmp_path, seeds, run_fields, shown) -> None:
    from bathos.parity.history import _synthesize_report_from_result, query_parity_history

    declared, result, _report, (decl, res, store, _cat) = _graded(tmp_path, seeds, **run_fields)
    body = _synthesize_report_from_result(
        result_obj=result,
        declaration=tomllib.loads(decl.read_text(encoding="utf-8")),
        result_sha256=hashlib.sha256(res.read_bytes()).hexdigest(),
    )
    assert body["tool"]["revision"] == shown
    assert f"aminx@{shown[:12]} vs " in body["badge"]["t0"]
    (store / "results").mkdir(exist_ok=True)
    shutil.copy(res, store / "results" / "demo-report-v1.json")
    records = query_parity_history(parity_store=store)["records"]
    assert [r["implementation_revision"] for r in records] == [shown]


@pytest.mark.parametrize(
    ("run_fields", "status"),
    [({"git_hash": OTHER}, "observed"), ({"git_hash": "failed:not_a_repo"}, "undetermined")],
    ids=["measured", "undetermined"],
)
def test_readiness_c8_checks_measured_and_labels_declared(
    tmp_path, seeds, run_fields, status
) -> None:
    from bathos.parity.readiness import _evaluate_c8
    from bathos.parity.store import require_parity_store

    declared, result, report, (decl, _res, store, _cat) = _graded(tmp_path, seeds, **run_fields)
    criterion = _evaluate_c8(
        store=require_parity_store(explicit=store, start_dir=decl.parent)[0],
        record_id="demo-report-v1",
        declaration=tomllib.loads(decl.read_text(encoding="utf-8")),
        result_obj=result,
        report_obj=report,
        ci_status="green",
    )
    fields = criterion if isinstance(criterion, dict) else criterion.to_dict()
    # CI cannot be green for a commit nobody can name (it used to be met with a note).
    assert fields["met"] is (status == "observed")
    text = json.dumps(fields)
    assert f'"implementation_revision_status": "{status}"' in text
    if status == "observed":
        assert f"at {OTHER[:12]}" in text and declared[:12] not in text
    else:
        assert "no single implementation commit (undetermined)" in text
        assert declared[:12] not in fields["summary"]


def test_stated_and_unknown_commits_name_their_source() -> None:
    from bathos.parity.schema import implementation_revision_record

    stated = implementation_revision_record(
        [_entry(OTHER, git_provenance_source="standalone")], "d" * 40
    )
    assert stated["commit_source"] == "adapter_manifest"
    dirty = implementation_revision_record([_entry(OTHER, git_dirty=True)], "d" * 40)
    assert (dirty["status"], dirty["commit_source"]) == ("dirty", "run_script_checkout")
    for runs in ([], [_entry(OTHER), _entry("b" * 40)], [_entry(None)]):
        block = implementation_revision_record(runs, "d" * 40)
        assert block["commit"] is None and block["commit_source"] is None


def test_foreign_checkout_commit_is_qualified_and_adapter_commit_is_not(tmp_path, seeds) -> None:
    """B1: a ``bth run`` commit is flagged as the script's checkout; a stated one is not."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    declared, _res, report, _ = _graded(tmp_path / "a", seeds, git_hash=OTHER)
    t1 = report["badge"]["t1"].split(" · ")
    assert f"run-script checkout, declared at {declared[:12]}" in t1
    # T0 says it too and counts a risk flag (until 0.24.1 it was T1 only and informational).
    assert "run-script checkout" in report["badge"]["t0"].split(" · ")
    assert "risk flags (" in report["badge"]["t0"]
    declared2, _r, rep2, _ = _graded(
        tmp_path / "b",
        seeds,
        git_hash=OTHER,
        git_provenance_source="standalone",
        env_blob_sha256="c" * 64,
    )
    assert "run-script checkout" not in rep2["badge"]["t1"]
    assert f"declared at {declared2[:12]}" in rep2["badge"]["t1"]


def test_commits_that_differ_stay_mixed_even_if_one_tree_is_dirty() -> None:
    from bathos.parity.schema import implementation_revision_record

    block = implementation_revision_record(
        [_entry("b" * 40, git_dirty=True), _entry(OTHER)], "d" * 40
    )
    assert block["status"] == "mixed" and block["commit"] is None


def test_lineage_revision_prefers_the_measured_commit() -> None:
    from bathos.parity.report import _impl_rev_from_result, _lineage_revision

    res = {
        "grade_inputs": {
            "target_revisions": {"implementation": "d" * 40},
            "implementation_revision": {"status": "observed", "commit": OTHER},
        }
    }
    assert _lineage_revision({"revision": "e" * 40}, res) == OTHER
    assert _impl_rev_from_result(res) == OTHER
    old = {"grade_inputs": {"target_revisions": {"implementation": "d" * 40}}}
    assert _lineage_revision({"revision": "e" * 40}, old) == "e" * 40
    assert _lineage_revision({}, old) == "d" * 40


def test_dirty_tree_commit_takes_part_in_no_lineage_comparison() -> None:
    from bathos.parity.report import _impl_rev_from_result

    res = {
        "grade_inputs": {
            "target_revisions": {"implementation": "d" * 40},
            "implementation_revision": {"status": "dirty", "commit": OTHER},
        }
    }
    assert _impl_rev_from_result(res) is None


def test_validate_badge_requires_the_measured_commit_tokens(tmp_path, seeds) -> None:
    from bathos.parity.badge import validate_badge

    declared, _res, report, _ = _graded(tmp_path, seeds, git_hash=OTHER)
    t0, t1 = report["badge"]["t0"], report["badge"]["t1"]
    assert validate_badge(t0, t1, report) == []
    token = f"run-script checkout, declared at {declared[:12]}"
    stripped = " · ".join(t for t in t1.split(" · ") if t != token)
    assert stripped != t1
    assert any(token in e for e in validate_badge(t0, stripped, report))
