"""`assess --commit` must not call a run unaffected when it may import the changed file (debt 4437)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bathos.blast_radius import (
    BlastRadiusRecord,
    append_ledger_record,
    fold_blast_radius_state,
)
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.mcp import blast_radius_assess_tool
from bathos.parity.pins import fold_active_blast_anchors
from bathos.runlog.emit import emit_event, run_event_data, unit_of_work
from bathos.runlog.ingest import ingest_after_write
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.schema import Run
from bathos.validity import resolve_validity
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, rel: str, content: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(content)
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", f"fix {rel}")
    return _git(repo, "rev-parse", "HEAD")


def _record(cat: Path, run: Run) -> None:
    with unit_of_work(cat):
        emit_event(kind="run.finished", entity=[run.id], data=run_event_data(run))
    ingest_after_write(cat)


@pytest.fixture(params=[False, True], ids=["legacy", "log"])
def world(request, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, ".bth.toml", f'[project]\nslug = "p"\nroot = "{repo}"\n')
    _commit(repo, "scripts/exp.py", "import lib.signal\n")
    pre = _commit(repo, "lib/signal.py", "x = 1\n")
    _git(repo, "branch", "side")
    fix = _commit(repo, "lib/signal.py", "x = 2\n")
    post = _commit(repo, "notes.txt", "later\n")
    _git(repo, "checkout", "side")
    side = _commit(repo, "other.txt", "side\n")
    _git(repo, "checkout", "main")

    cat = tmp_path / "catalog"
    init_catalog(cat)
    log_mode = request.param
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    if log_mode:
        assign_project_id(repo)
        register_main_root(repo)
        cutover_marker_path(cat).write_text(
            json.dumps(
                {"at": "2020-01-01T00:00:00Z", "bathos": "t", "attempt": "t", "segments": []}
            )
        )
    runs = {}
    for name, sha, extra in (
        ("pre", pre, {}),
        ("post", post, {}),
        ("side", side, {}),
        ("dirty", post, {"git_dirty": True}),
        ("foreign", "0" * 40, {"project_slug": "elsewhere"}),
    ):
        fields = {
            "project_slug": "p",
            "command": "python scripts/exp.py",
            "argv": ["python", "scripts/exp.py"],
            "git_hash": sha,
            "git_branch": "main",
            "git_dirty": False,
            **extra,
        }
        run = Run(**fields)
        if log_mode:
            _record(cat, run)
        else:
            write_run(run, cat)
        runs[name] = run.id
    return repo, cat, fix, runs


def _assess(commit: str) -> tuple[dict, str]:
    res = runner.invoke(app, ["blast-radius", "assess", "--commit", commit])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout), res.stderr


def _status(run_id: str) -> str:
    res = runner.invoke(app, ["query", "blast-status", "run", run_id])
    return json.loads(res.stdout)["status"]


def test_an_imported_file_gives_unknown_with_a_warning(world):
    _, cat, fix, runs = world
    out, err = _assess(fix)

    unknown = {runs[n] for n in ("pre", "side", "dirty", "foreign")}
    assert set(out["unknown_run_ids"]) == unknown
    assert out["unknown_count"] == 4
    assert out["unaffected_run_ids"] == [runs["post"]]
    assert out["affected"] == []
    assert "lib/signal.py" in err and "unknown" in err

    for name in ("pre", "side", "dirty"):
        assert _status(runs[name]) == "unknown", name
    assert _status(runs["post"]) == "clean"
    # Another project's run is reported, not written into the ledger.
    assert _status(runs["foreign"]) == "clean"

    states = resolve_validity(list(runs.values()), cat)
    assert states[runs["pre"]].state == "unverifiable"
    assert not states[runs["pre"]].is_hidden
    assert states[runs["post"]].state == "current"


def test_the_mcp_tool_says_the_same(world):
    repo, cat, fix, runs = world
    res = blast_radius_assess_tool(
        catalog_dir=str(cat), project_root=str(repo), commit=fix, flag=False
    )
    assert runs["pre"] in res["unknown_run_ids"]
    assert runs["pre"] not in res["unaffected_run_ids"]
    assert any("lib/signal.py" in w for w in res["warnings"])


def test_a_documentation_change_cannot_be_imported(world):
    repo, _, _, runs = world
    doc = _commit(repo, "docs/guide.md", "words\n")
    out, _ = _assess(doc)
    assert out["unknown_run_ids"] == []
    assert set(out["unaffected_run_ids"]) == set(runs.values())


def test_unknown_never_replaces_a_stronger_flag(world):
    _, cat, fix, runs = world
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id=runs["pre"],
            to_state="affected",
            anchor_kind="file",
            anchor_value="scripts/exp.py",
        ),
        cat,
    )
    _assess(fix)
    assert fold_blast_radius_state(cat, "run", runs["pre"]) == "affected"
    assert resolve_validity([runs["pre"]], cat)[runs["pre"]].state == "affected"


def test_a_dependency_exemption_does_not_clear_unknown(world):
    """A `dependency_range` clearance exempts one defect revision, nothing else."""
    _, cat, fix, runs = world
    _assess(fix)
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id=runs["pre"],
            to_state="cleared",
            anchor_kind="dependency_range",
            anchor_value="D-1@r1",
        ),
        cat,
    )
    assert resolve_validity([runs["pre"]], cat)[runs["pre"]].state == "unverifiable"


def test_assessing_twice_records_unknown_once(world):
    _, cat, fix, runs = world
    first, _ = _assess(fix)
    second, _ = _assess(fix)
    assert first["flagged_count"] == 3
    assert second["flagged_count"] == 0
    assert _status(runs["pre"]) == "unknown"


def test_unknown_counts_for_parity_cells():
    rec = BlastRadiusRecord(
        entity_type="run", entity_id="r", to_state="unknown", anchor_kind="commit", anchor_value="a"
    )
    assert fold_active_blast_anchors([rec]) == [rec]
