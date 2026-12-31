"""What a grade, and the other commands that track themselves, record about their own run."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bathos.catalog import read_runs, write_run
from bathos.schema import Run
from tests import test_claim_support_verifies_s211 as claims
from tests import test_control_pins_s211 as pins
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)
from tests.test_log_mode_tracked_runs import _git
from tests.test_log_mode_tracked_runs import fx as log_fx  # noqa: F401

_cli = claims._cli


def _by_tag(cat: Path, tag: str) -> list[Run]:
    return [r for r in read_runs(cat) if tag in (r.tags or [])]


def _commit(repo: Path) -> str:
    for args in (["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "all"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    assert _status(repo) == ""
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    out = claims._workspace(tmp_path, monkeypatch, do_register=False)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(out["cat"]))
    _git(out["repo"])
    return out


def _grade(fx: dict[str, Any], decl: Path | None = None, *more: Any) -> str:
    """Grade, and the id of its run."""
    before = {r.id for r in _by_tag(fx["cat"], "parity_grade")}
    code, out = _cli("parity", "grade", decl or fx["decl_path"], *pins._args(fx), *more)
    assert code == 0, out
    (run,) = [r for r in _by_tag(fx["cat"], "parity_grade") if r.id not in before]
    return run.id


def _registered(fx: dict[str, Any], decl: Path, result: Path) -> str | None:
    code, out = _cli("parity", "register", decl, "--result-path", result, *pins._args(fx), "--json")
    assert code == 0, out
    return json.loads(out)["grade_run_id"]


# --- the state of the repository ----------------------------------------------------------


@pytest.mark.parametrize("dirty", [False, True])
def test_a_grade_records_the_state_before_it_wrote(fx, dirty) -> None:
    head = _commit(fx["repo"])
    if dirty:
        (fx["repo"] / "new.txt").write_text("x", encoding="utf-8")
    run_id = _grade(fx)
    assert _status(fx["repo"]), "the grade itself changed the repository"
    (run,) = [r for r in read_runs(fx["cat"]) if r.id == run_id]
    assert (run.git_hash, run.git_dirty) == (head, dirty)


def test_an_audit_with_its_store_in_the_repository(fx, monkeypatch) -> None:
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    store = fx["repo"] / "parity_store"
    shutil.copytree(fx["store"], store)
    pins._build(fx)
    head = _commit(fx["repo"])
    _code, out = _cli(
        "parity", "audit", pins._result_path(fx), "--decl-path", fx["decl_path"],
        "--parity-store", store, "--catalog-dir", fx["cat"],
    )  # fmt: skip
    assert _status(fx["repo"]), out
    (run,) = _by_tag(fx["cat"], "parity_audit")
    assert (run.git_hash, run.git_dirty) == (head, False)


def test_a_regrade_records_it_for_its_grade_and_its_audit(fx) -> None:
    from bathos.parity.record_audit import record_dispatch_actor

    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    record_dispatch_actor(fx["store"], "dsp_0000000000000099", agent_name="nc-runner-independent")
    pins._build(fx)
    head = _commit(fx["repo"])
    code, out = pins._regrade(fx)
    assert code == 0, out
    for tag in ("parity_grade", "parity_audit"):
        (run,) = _by_tag(fx["cat"], tag)
        assert (run.git_hash, run.git_dirty) == (head, False), tag


@pytest.mark.parametrize("plugin", [False, True])
def test_an_extract_into_the_checkout(fx, tmp_path, plugin) -> None:
    from bathos.registry.cli import _extract_with_plugin

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "main.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--temp', default=1.0)\n"
    )
    head = _commit(_git(upstream))
    out_file = upstream / "surface.json"
    if plugin:
        _extract_with_plugin(
            "python_ast", str(upstream), commit=head, repo="upstream", config="", checkout_env="",
            out=str(out_file), catalog_dir=str(fx["cat"]), project_slug="",
        )  # fmt: skip
    else:
        code, out = _cli(
            "registry", "extract", upstream, "--commit", head, "--repo", "upstream",
            "--extract-argparse", "--out", out_file, "--catalog-dir", fx["cat"],
        )  # fmt: skip
        assert code == 0, out
    assert _status(upstream)
    (run,) = _by_tag(fx["cat"], "registry_extract")
    assert (run.git_hash, run.git_dirty) == (head, False)


def test_a_drift_check_with_its_store_in_the_checkout(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    from tests import test_registry_drift as drift

    repo, pin = drift._init_upstream(tmp_path)
    _store, cat, snap, _cfg = drift._setup_registry(tmp_path, repo, pin)
    shutil.copytree(_store.root, repo / "store")
    head = _commit(repo)
    drift.run_registry_drift(
        snap.registry_id, checkout=repo, parity_store=repo / "store", catalog_dir=cat
    )
    assert _status(repo)
    (run,) = read_runs(cat)
    assert (run.git_hash, run.git_dirty) == (head, False)


def test_proving_with_its_store_in_the_repository(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    from tests import test_registry_proving as proving

    repo, cat = proving._write_test_repo(tmp_path), tmp_path / "catalog"
    proving.init_catalog(cat)
    head = _commit(_git(repo))
    entry = proving.AliasEntry(
        ref="demo__inert_a", targets=("inert_a",), equivalence="identical", kind="inert",
        parity_test_ids=("tests/test_knobs.py::test_knob_inert_ok",), note="proven inert",
    )  # fmt: skip
    res = proving.run_proving_tests(
        (entry,), repo_root=repo, not_plumbed={"inert_a"}, python_executable=sys.executable,
        parity_store=repo / "store", catalog_dir=cat,
    )  # fmt: skip
    assert res.exit_code == 0 and _status(repo)
    (run,) = read_runs(cat)
    assert (run.git_hash, run.git_dirty) == (head, False)


# --- which run wrote a result -------------------------------------------------------------


def test_another_worktree_that_graded_later(fx, tmp_path) -> None:
    mine = _grade(fx)
    other = tmp_path / "other"
    shutil.copytree(fx["repo"], other)
    decl = other / Path(fx["decl_path"]).name
    theirs = _grade(fx, decl)
    result = pins._result_path(fx)
    assert mine != theirs
    assert _registered(fx, fx["decl_path"], result) == mine
    assert _registered(fx, decl, other / result.name) == theirs


def test_a_moved_folder(fx, tmp_path) -> None:
    mine = _grade(fx)
    _grade(fx, None, "--out", tmp_path / "later.parity.result.json")
    moved = tmp_path / "moved"
    fx["repo"].rename(moved)
    result = moved / pins._result_path(fx).name
    assert _registered(fx, moved / Path(fx["decl_path"]).name, result) == mine


def test_the_run_of_a_regrade(fx) -> None:
    from bathos.parity.record_audit import record_dispatch_actor

    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    record_dispatch_actor(fx["store"], "dsp_0000000000000099", agent_name="nc-runner-independent")
    pins._build(fx)
    code, out = pins._regrade(fx)
    assert code == 0, out
    (run,) = _by_tag(fx["cat"], "parity_grade")
    _grade(fx)
    (result,) = fx["repo"].glob("*.v2.parity.result.json")
    assert _registered(fx, fx["decl_path"], result) == run.id
    _forget_hash(fx, run.id)  # as 0.24.1rc2 recorded it
    assert _registered(fx, fx["decl_path"], result) == run.id


def _forget_hash(fx: dict[str, Any], run_id: str) -> None:
    (run,) = [r for r in read_runs(fx["cat"]) if r.id == run_id]
    meta = json.loads(run.metadata)
    meta.pop("result_sha256", None)
    write_run(dataclasses.replace(run, metadata=json.dumps(meta)), fx["cat"])


def test_runs_of_an_older_bathos(fx, tmp_path) -> None:
    """They recorded no sha256: the path decides, and without it no run is named."""
    mine = _grade(fx)
    theirs = _grade(fx, None, "--out", tmp_path / "theirs.parity.result.json")
    for run_id in (mine, theirs):
        _forget_hash(fx, run_id)
    result = pins._result_path(fx)
    assert _registered(fx, fx["decl_path"], result) == mine
    copy = tmp_path / "copy.parity.result.json"
    shutil.copy(result, copy)
    assert _registered(fx, fx["decl_path"], copy) is None


def test_a_file_that_another_run_wrote_over(fx) -> None:
    """The path is the same, the recorded sha256 is not."""
    result = pins._result_path(fx)
    graded = result.read_bytes()
    _grade(fx)
    result.write_bytes(graded)
    assert _registered(fx, fx["decl_path"], result) is None


# --- no log takes the run -----------------------------------------------------------------


@pytest.fixture
def no_log(monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.runlog import emit
    from bathos.runlog.writer import AppendOutcome

    monkeypatch.setattr(
        emit, "append_event",
        lambda **_kw: AppendOutcome(target="none", envelope=None, mirror_ok=False),
    )  # fmt: skip


@pytest.mark.usefixtures("no_log")
def test_a_grade_that_no_log_takes(log_fx) -> None:  # noqa: F811
    path = pins._result_path(log_fx)
    path.unlink()
    code, out = _cli("parity", "grade", log_fx["decl_path"], *pins._args(log_fx))
    flat = " ".join(out.split())
    assert code != 0 and "could not be recorded" in flat, out
    assert f"The result file was already written: {path}" in flat, out
    assert "run the same command again" in flat, out
    assert path.is_file()


@pytest.mark.usefixtures("no_log")
def test_a_regrade_that_no_log_takes(log_fx) -> None:  # noqa: F811
    pins._build(log_fx)
    code, out = pins._regrade(log_fx)
    flat = " ".join(out.split())
    assert code != 0 and "could not be recorded" in flat, out
    assert "No new version was written" in flat and ".regrade." not in flat, out
    assert not list(log_fx["repo"].glob("*.v2.*"))
