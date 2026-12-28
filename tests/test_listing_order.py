"""Listings are newest first, by instant, with ties broken by run id (0.24.1rc1 trial, finding 4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from bathos.catalog import write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.mcp import find_runs_tool, list_runs_tool
from bathos.query import find_runs, list_runs
from bathos.runlog.emit import emit_event, run_event_data
from bathos.runlog.ingest import run_ingest
from bathos.schema import Run

_TOKYO = timezone(timedelta(hours=9))
_DENVER = timezone(timedelta(hours=-7))
_BASE = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)

# id -> (hours after _BASE, offset written). Stored oldest first; as text the order differs.
_RUNS = {
    "old-run": (1, _TOKYO),
    "mid-run": (2, UTC),
    "tie-b": (3, _DENVER),
    "tie-a": (3, UTC),
    "new-run": (4, _DENVER),
}
_NEWEST_FIRST = ["new-run", "tie-a", "tie-b", "mid-run", "old-run"]


def _run(run_id: str, hours: int, zone: timezone) -> Run:
    return Run(
        id=run_id,
        project_slug="p",
        command="x",
        argv=["x"],
        git_hash="0",
        git_branch="m",
        git_dirty=False,
        status="completed",
        timestamp=(_BASE + timedelta(hours=hours)).astimezone(zone),
    )


@pytest.fixture(params=["cool", "warm", "log"])
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request) -> Path:
    path = tmp_path / "catalog"
    path.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(path))
    monkeypatch.delenv("BTH_LOG_MODE", raising=False)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    if request.param == "log":
        monkeypatch.setenv("BTH_LOG_MODE", "1")
    for run_id, (hours, zone) in _RUNS.items():
        run = _run(run_id, hours, zone)
        if request.param == "log":
            data = {**run_event_data(run), "project_slug": "p"}
            data["timestamp"] = run.timestamp.isoformat()
            emit_event(kind="run.started", entity=[run.id], data=data)
            emit_event(kind="run.finished", entity=[run.id], data={"status": "completed"})
        else:
            write_run(run, path)
        if request.param == "warm":
            compact(path)  # once per run, so the table holds them oldest first
    if request.param == "log":
        run_ingest(path)
    return path


def test_list_runs_is_newest_first(catalog: Path) -> None:
    assert [r.id for r in list_runs(catalog)] == _NEWEST_FIRST
    assert [r.id for r in list_runs(catalog, limit=2)] == _NEWEST_FIRST[:2]
    assert [r.id for r in list_runs(catalog, status="completed", limit=2)] == _NEWEST_FIRST[:2]


def test_find_runs_is_newest_first(catalog: Path) -> None:
    assert [r.id for r in find_runs(catalog, project="p")] == _NEWEST_FIRST
    assert [r["id"] for r in find_runs_tool(project="p")["runs"]] == _NEWEST_FIRST


@pytest.mark.parametrize("filters", [{}, {"project": "p"}, {"status": "completed"}])
@pytest.mark.usefixtures("catalog")
def test_ls_limit_keeps_the_newest(filters: dict) -> None:
    result = list_runs_tool(limit=2, **filters)
    assert [r["id"] for r in result["runs"]] == _NEWEST_FIRST[:2]
    assert result["truncated"]


@pytest.mark.usefixtures("catalog")
def test_ls_command_keeps_the_newest(capsys: pytest.CaptureFixture[str]) -> None:
    try:
        app(["ls", "--limit", "1"], exit_on_error=False)
    except SystemExit as exc:
        assert not exc.code
    out = capsys.readouterr().out
    assert "new-run" in out and "old-run" not in out


def test_campaign_premises_are_not_lost_behind_newer_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The approval packet filtered the listing by campaign after cutting it at 200."""
    from bathos import premises
    from bathos.approval import _collect_effective_premises_for_campaign

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    member = _run("member", 0, UTC)
    member.campaign_id = "c1"
    write_run(member, tmp_path)
    for i in range(200):
        write_run(_run(f"newer-{i:03}", 1 + i, UTC), tmp_path)
    monkeypatch.setattr(premises, "effective_premises", lambda run_id, **_: [{"id": run_id}])

    found = _collect_effective_premises_for_campaign("c1", catalog_dir=tmp_path)

    assert [p["id"] for p in found] == ["member"]
