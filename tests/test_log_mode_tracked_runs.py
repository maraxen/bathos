"""Runs that bathos records itself go to the run log once a home was switched to it.

`bth parity grade`, `parity audit`, `registry extract`, `drift` and `prove` and the
`@experiment` decorator wrote an old-style parquet file there: `bth verify` failed and
`bth show` could not find the run.
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.catalog import read_runs, record_run, write_run
from bathos.compact import compact
from bathos.query import get_run, list_runs
from bathos.reap import reap_runs
from bathos.runlog import emit
from bathos.schema import Run
from tests import test_claim_support_verifies_s211 as claims
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)
from tests.test_machine_sync import cluster  # noqa: F401

_cli = claims._cli


def _switch(cat: Path) -> None:
    code, out = _cli("migrate", "--to-log", "--no-scheduler")
    residual = re.search(r"--accept-residual (\w+)", out)
    if residual:
        code, out = _cli(
            "migrate", "--to-log", "--no-scheduler",
            "--accept-residual", residual.group(1),
        )  # fmt: skip
    assert code == 0, out
    assert (cat / "cutover.json").exists()


def _findings(_cat: Path) -> tuple[int, str]:
    return _cli("verify", "--tier", "runlog")


def _git(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
        ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "init"],
    ):  # fmt: skip
        subprocess.run(["git", *args], cwd=repo, check=True)
    return repo


def _run(rid: str, **kw: Any) -> Run:
    fields: dict[str, Any] = {
        "id": rid, "project_slug": "demo", "command": "bth thing", "argv": ["bth", "thing"],
        "git_hash": "0" * 40, "git_branch": "main", "git_dirty": False, "exit_code": 0,
        "status": "completed", "outcome": "pass", "tags": ["t1"], "parent_run_id": "p-1",
    }  # fmt: skip
    return Run(**{**fields, **kw})


@pytest.fixture
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    out = claims._workspace(tmp_path, monkeypatch, do_register=False)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(out["cat"]))
    monkeypatch.chdir(out["repo"])
    # A real run has an argv: without one the switch stops at a difference.
    for run in read_runs(out["cat"]):
        write_run(dataclasses.replace(run, argv=run.argv or ["ev.py"]), out["cat"])
    (out["cat"] / "bathos.db").unlink()
    compact(out["cat"])
    _switch(out["cat"])
    return out


def _grade(fx: dict[str, Any], *more: Any) -> tuple[int, str]:
    return _cli(
        "parity", "grade", fx["decl_path"], "--parity-store", fx["store"],
        "--catalog-dir", fx["cat"], *more,
    )  # fmt: skip


def _by_tag(cat: Path, tag: str) -> list[Run]:
    return [r for r in list_runs(cat, limit=1000) if tag in (r.tags or [])]


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_a_grade_is_in_the_log(fx: dict[str, Any]) -> None:
    before = {r.id for r in read_runs(fx["cat"])}
    code, out = _grade(fx)
    assert code == 0, out

    (run,) = _by_tag(fx["cat"], "parity_grade")
    assert (run.status, run.exit_code, run.project_slug) == ("completed", 0, "demo")
    assert run.git_hash == _head(fx["repo"]) and run.git_branch != "unknown"
    assert {r.id for r in read_runs(fx["cat"])} == before, "no old-style file"
    code, out = _cli("show", run.id)
    assert code == 0 and run.id in out, out
    code, out = _findings(fx["cat"])
    assert code == 0, out
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=fx["repo"], capture_output=True, text=True, check=True
    ).stdout
    assert ".bth/log" not in status, status


def test_register_names_the_grade_run(fx: dict[str, Any]) -> None:
    """Also when the result was moved since: the run is found by what it graded."""
    assert _grade(fx)[0] == 0
    (run,) = _by_tag(fx["cat"], "parity_grade")
    result = Path(fx["graded"].result_path)
    moved = result.with_name(f"{fx['record_id']}.v2.parity.result.json")
    result.rename(moved)
    code, out = _cli(
        "parity", "register", fx["decl_path"], "--result-path", moved,
        "--parity-store", fx["store"], "--catalog-dir", fx["cat"], "--json",
    )  # fmt: skip
    assert code == 0, out
    assert run.id in out, out


def test_a_claim_on_a_record_graded_in_the_log(fx: dict[str, Any]) -> None:
    assert _grade(fx)[0] == 0
    code, out = _cli(
        "parity", "register", fx["decl_path"], "--parity-store", fx["store"],
        "--catalog-dir", fx["cat"],
    )  # fmt: skip
    assert code == 0, out
    code, out = _cli(
        "parity", "history", "--parity-store", fx["store"], "--catalog-dir", fx["cat"], "--json"
    )
    assert code == 0, out
    assert claims._verify(fx)[0] == 0


def test_an_audit_is_in_the_log(fx: dict[str, Any]) -> None:
    before = {r.id for r in read_runs(fx["cat"])}
    _cli(
        "parity", "audit", fx["graded"].result_path, "--decl-path", fx["decl_path"],
        "--parity-store", fx["store"], "--catalog-dir", fx["cat"],
    )  # fmt: skip
    (run,) = _by_tag(fx["cat"], "parity_audit")
    assert run.outcome in ("pass", "fail")
    assert run.git_hash == _head(fx["repo"]) and run.git_branch != "unknown"
    assert {r.id for r in read_runs(fx["cat"])} == before
    assert _findings(fx["cat"])[0] == 0


def test_an_extract_is_in_the_log_and_not_in_the_reference(
    fx: dict[str, Any], tmp_path: Path
) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "main.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--temp', default=1.0)\n"
    )
    _git(upstream)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=upstream, capture_output=True, text=True, check=True
    ).stdout.strip()
    before = {r.id for r in read_runs(fx["cat"])}
    code, out = _cli(
        "registry", "extract", upstream, "--commit", commit, "--repo", "upstream",
        "--extract-argparse", "--out", tmp_path / "surface.json", "--catalog-dir", fx["cat"],
    )  # fmt: skip
    assert code == 0, out
    (run,) = _by_tag(fx["cat"], "registry_extract")
    assert run.project_slug == "upstream"
    assert run.git_hash == commit and run.git_branch != "unknown"
    assert {r.id for r in read_runs(fx["cat"])} == before
    assert not (upstream / ".bth").exists(), "nothing is written to the reference"
    assert _findings(fx["cat"])[0] == 0


def test_every_field_reads_back(fx: dict[str, Any]) -> None:
    record_run(_run("r-new"), fx["cat"], cwd=fx["repo"])
    got = get_run("r-new", fx["cat"])
    assert got is not None
    assert (got.status, got.outcome, got.project_slug, got.parent_run_id, list(got.tags)) == (
        "completed", "pass", "demo", "p-1", ["t1"],
    )  # fmt: skip
    code, out = _cli("sql", "SELECT id, outcome FROM runs WHERE id = 'r-new'")
    assert code == 0 and "r-new" in out and "pass" in out, out


def test_a_repository_that_is_no_project_gets_no_log(fx: dict[str, Any], tmp_path: Path) -> None:
    other = _git(tmp_path / "other")
    record_run(_run("r-other"), fx["cat"], cwd=other)
    assert not (other / ".bth").exists()
    assert get_run("r-other", fx["cat"]) is not None
    assert _findings(fx["cat"])[0] == 0


def test_a_run_that_no_log_takes_is_an_error(
    fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.runlog.writer import AppendOutcome

    monkeypatch.setattr(
        emit, "append_event",
        lambda **_kw: AppendOutcome(target="none", envelope=None, mirror_ok=False),
    )  # fmt: skip
    with pytest.raises(OSError, match="could not be recorded"):
        record_run(_run("r-lost"), fx["cat"], cwd=fx["repo"])


def test_a_crash_between_the_events_leaves_a_sound_log(
    fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = emit.append_event
    old = datetime.now(UTC) - timedelta(hours=30)  # reap leaves younger runs alone

    def crash(**kw: Any) -> Any:
        if kw["kind"] == "run.finished":
            raise KeyboardInterrupt
        return real(**kw)

    with monkeypatch.context() as m:
        m.setattr(emit, "append_event", crash)
        with pytest.raises(KeyboardInterrupt):
            record_run(_run("r-cut", timestamp=old), fx["cat"], cwd=fx["repo"])
    assert _findings(fx["cat"])[0] == 0
    got = get_run("r-cut", fx["cat"])
    assert got is not None and got.status == "running", (
        "a run that was cut off never looks finished"
    )
    reap_runs(fx["cat"], older_than_h=24, apply=True, cwd=fx["repo"])
    got = get_run("r-cut", fx["cat"])
    assert got is not None and got.status not in ("running", "completed"), "reap ends it"
    assert _findings(fx["cat"])[0] == 0


def test_concurrent_records(fx: dict[str, Any]) -> None:
    errors: list[BaseException] = []

    def one(i: int) -> None:
        try:
            record_run(_run(f"r-c{i}"), fx["cat"], cwd=fx["repo"])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert _findings(fx["cat"])[0] == 0
    assert {f"r-c{i}" for i in range(8)} <= {r.id for r in list_runs(fx["cat"], limit=1000)}


@pytest.mark.parametrize("fails", [False, True])
def test_the_decorator(fx: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    from bathos.decorators import experiment

    monkeypatch.setenv("BTH_PROJECT_SLUG", "demo")
    before = {r.id for r in read_runs(fx["cat"])}

    @experiment
    def body() -> int:
        (run,) = [r for r in list_runs(fx["cat"], limit=1000) if "body" in r.command]
        assert run.status == "running"
        if fails:
            raise ValueError("no")
        return 3

    if fails:
        with pytest.raises(ValueError):
            body()
    else:
        assert body() == 3
    (run,) = [r for r in list_runs(fx["cat"], limit=1000) if "body" in r.command]
    assert run.status == ("failed" if fails else "completed")
    assert {r.id for r in read_runs(fx["cat"])} == before
    assert _findings(fx["cat"])[0] == 0


def test_sync_and_bundles_carry_it(
    cluster: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bathos.machine_sync import sync_machine

    repo = _git(tmp_path / "there")
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_path / "there-cat"))
    monkeypatch.chdir(repo)
    with monkeypatch.context() as m:
        m.setenv("HOME", str(cluster))
        record_run(_run("7d0c6c1e-4b1f-4b56-9a61-0f3f6b1f2a10"), tmp_path / "there-cat", cwd=repo)
        code, out = _cli(
            "bundle", "export", "7d0c6c1e-4b1f-4b56-9a61-0f3f6b1f2a10", "--out", tmp_path / "b.tar"
        )
        assert code == 0, out
        (made,) = tmp_path.glob("b.tar*")
    for name in ("synced", "imported"):
        here = tmp_path / name
        here.mkdir()
        monkeypatch.setenv("BTH_CATALOG_DIR", str(here))
        if name == "synced":
            assert sync_machine("box", here)["validation_ok"]
        else:
            monkeypatch.setenv("HOME", str(tmp_path / "third-home"))
            code, out = _cli("bundle", "import", made)
            assert code == 0, out
        got = get_run("7d0c6c1e-4b1f-4b56-9a61-0f3f6b1f2a10", here)
        assert got is not None
        assert (got.status, got.outcome, got.project_slug) == ("completed", "pass", "demo")
        code, out = _findings(here)
        assert code == 0, out


def test_a_classic_home_keeps_the_old_file(tmp_path: Path) -> None:
    cat = tmp_path / "classic"
    run = _run("r-classic")
    record_run(run, cat, cwd=tmp_path)
    write_run(_run("r-same"), cat)
    assert {r.id for r in read_runs(cat)} == {"r-classic", "r-same"}
    assert not (tmp_path / ".bth" / "log").exists()


# --- a home that already holds such old-style files -------------------------------------


def test_verify_names_the_way_out_and_it_works(fx: dict[str, Any]) -> None:
    write_run(_run("r-old"), fx["cat"])
    write_run(_run("r-old-extract", project_slug="some-reference"), fx["cat"])
    files = sorted((fx["cat"] / "runs").rglob("*.parquet"))

    code, out = _findings(fx["cat"])
    assert code == 1
    assert "legacy_write_after_cutover" in out
    assert out.count("bth migrate --import-legacy") == 1, out

    code, out = _cli("migrate", "--import-legacy", "--dry-run")
    assert code == 0, out
    assert _findings(fx["cat"])[0] == 1, "a dry run changes nothing"
    code, out = _cli("migrate", "--import-legacy")
    assert code == 0, out

    code, out = _findings(fx["cat"])
    assert code == 0, out
    for rid, slug in (("r-old", "demo"), ("r-old-extract", "some-reference")):
        got = get_run(rid, fx["cat"])
        assert got is not None
        assert (got.status, got.outcome, got.project_slug) == ("completed", "pass", slug)
    assert sorted((fx["cat"] / "runs").rglob("*.parquet")) == files, "nothing is deleted"

    logs = lambda: sorted(  # noqa: E731
        (p, p.stat().st_size) for p in fx["repo"].joinpath(".bth/log").glob("*.jsonl")
    )
    before = logs()
    assert _cli("migrate", "--import-legacy")[0] == 0
    assert logs() == before, "a second import adds nothing"


def test_repair_from_warm_writes_no_old_file(fx: dict[str, Any]) -> None:
    record_run(_run("r-log"), fx["cat"], cwd=fx["repo"])
    before = {r.id for r in read_runs(fx["cat"])}
    code, out = _cli("repair", "--from-warm", "--apply")
    assert {r.id for r in read_runs(fx["cat"])} == before, out
    assert _findings(fx["cat"])[0] == 0


def test_metadata_of_a_grade_is_kept(fx: dict[str, Any]) -> None:
    from bathos.validate import read_run_result_metadata

    assert _grade(fx)[0] == 0
    (run,) = _by_tag(fx["cat"], "parity_grade")
    meta = read_run_result_metadata(run, fx["cat"])
    assert meta["record_sha256"] == fx["decl_sha"], json.dumps(meta)
